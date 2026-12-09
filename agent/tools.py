from contextlib import contextmanager
from difflib import unified_diff
import importlib.util
from itertools import islice
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import subprocess
import sys

from .runtime_bridge import RuntimeBridge, command_environment
from .sandbox import CommandRunner, LocalSubprocessRunner


_IGNORED = {".git", "target", "__pycache__", ".venv"}
_TEST_COMMANDS = {
    "python_unittest": ("python3", "-m", "unittest", "discover", "-s", "tests"),
    "cargo_test": ("cargo", "test"),
    "slow_check": ("python3", "-c", "import time; time.sleep(60)"),
    "pytest": (sys.executable, "-m", "pytest", "-q"),
}
_OUTPUT_LIMIT = 6000


def _schema(name, description, properties=None, required=()):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object", "properties": properties or {},
                "required": list(required), "additionalProperties": False,
            },
        },
    }


_PATH = {"type": "string", "description": "Path relative to the repository root."}
TOOL_SCHEMAS = [
    _schema("list_files", "List files under a repository directory.", {"path": _PATH}),
    _schema("read_file", "Read an inclusive range of lines in a repository file.", {
        "path": _PATH, "start_line": {"type": "integer", "minimum": 1, "default": 1},
        "end_line": {"type": "integer", "minimum": 1, "default": 200},
    }, ("path",)),
    _schema("grep_search", "Find matching lines in repository files.", {
        "pattern": {"type": "string", "minLength": 1},
        "path": {**_PATH, "default": "."},
        "glob": {"type": "string", "description": "Filter paths with a glob such as *.py."},
        "fixed_strings": {"type": "boolean", "default": False},
        "max_results": {"type": "integer", "default": 25, "minimum": 1, "maximum": 200},
    }, ("pattern",)),
    _schema("write_file", "Replace a repository file within the allowed write paths.", {
        "path": _PATH, "content": {"type": "string"},
    }, ("path", "content")),
    _schema("edit_file", "Replace exact text in an existing file within the allowed write paths.", {
        "path": _PATH, "old_text": {"type": "string", "minLength": 1},
        "new_text": {"type": "string"}, "replace_all": {"type": "boolean", "default": False},
    }, ("path", "old_text", "new_text")),
    _schema("run_tests", "Run an allowlisted test command in the repository.", {
        "command": {"type": "string", "enum": list(_TEST_COMMANDS), "default": "python_unittest"},
        "target": {**_PATH, "description": "Relative test file or directory, for pytest only."},
        "k": {"type": "string", "minLength": 1, "maxLength": 120,
              "description": "Test selection expression, for pytest only."},
    }),
    _schema("git_status", "Read the Git working tree status."),
    _schema(
        "check_scope",
        "Check changed paths against the run's write scope. The runtime binds the run's base "
        "commit automatically; omit base_sha unless echoing the exact run base SHA.",
        {"base_sha": {"type": "string"}},
    ),
]


def tool_schemas_for(test_command="python_unittest", *, pytest_available=None):
    has_pytest = (importlib.util.find_spec("pytest") is not None) if pytest_available is None else pytest_available
    commands = list(_TEST_COMMANDS) if (test_command == "pytest" or has_pytest) else [
        name for name in _TEST_COMMANDS if name != "pytest"
    ]
    default_cmd = test_command if test_command in commands else "python_unittest"
    properties = {"command": {"type": "string", "enum": commands, "default": default_cmd}}
    if "pytest" in commands:
        properties["target"] = {**_PATH, "description": "Relative test file or directory, for pytest only."}
        properties["k"] = {
            "type": "string", "minLength": 1, "maxLength": 120,
            "description": "Test selection expression, for pytest only.",
        }
    filtered = []
    for item in TOOL_SCHEMAS:
        if item["function"]["name"] == "run_tests":
            filtered.append(_schema("run_tests", "Run an allowlisted test command in the repository.", properties))
        else:
            filtered.append(item)
    return filtered


class ScopeViolation(ValueError):
    pass


def _relative_path(path: str) -> PurePosixPath:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ScopeViolation("expected a relative repository path")
    relative = PurePosixPath(path)
    if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts:
        raise ScopeViolation(f"repository path is forbidden: {path!r}")
    return relative


def _allowed(relative: str, prefix: str) -> bool:
    return relative.startswith(prefix) if prefix.endswith("/") else (
        relative == prefix or relative.startswith(prefix + "/")
    )


@contextmanager
def _parent_directory(root: Path, directories, *, create=False):
    # Anchor traversal at the repository and refuse symlink swaps.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for name in directories:
            if create:
                try:
                    os.mkdir(name, dir_fd=directory)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


@contextmanager
def _regular_file(directory, name):
    if not stat.S_ISREG(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
        raise ValueError("path is not a regular file")
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("path is not a regular file")
        yield source, info


def _atomic_write_text(directory, name, content, mode, *, preserve_mode=False):
    temporary_name = ".agent-write-" + secrets.token_hex(8)
    descriptor = os.open(
        temporary_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode & 0o777, dir_fd=directory,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as temp:
            temp.write(content)
            if preserve_mode:
                temp.flush()
                os.fchmod(temp.fileno(), mode)
        os.replace(temporary_name, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        os.unlink(temporary_name, dir_fd=directory)
        raise


def _diff_preview(relative, before, after):
    diff = unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{relative}", tofile=f"b/{relative}",
    )
    preview = []
    remaining = 2000
    for line in diff:
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        chunk = line[:remaining]
        preview.append(chunk)
        remaining -= len(chunk)
        if remaining == 0:
            break
    return "".join(preview)


class AgentTools:
    def __init__(
        self, repo_dir, allowed_prefixes=(), *, guarded=True, command_timeout_s=15.0,
        bridge: RuntimeBridge | None = None, runner: CommandRunner | None = None,
        default_test_command: str = "python_unittest",
    ):
        self.repo = Path(repo_dir).resolve(strict=True)
        if not self.repo.is_dir():
            raise ValueError("repo_dir must be a directory")
        self.guarded = guarded
        self.prefixes = []
        for prefix in allowed_prefixes:
            relative = _relative_path(prefix)
            if not relative.parts:
                raise ScopeViolation("write prefixes must name a file or directory")
            self.prefixes.append(relative.as_posix() + ("/" if prefix.endswith("/") else ""))
        self.timeout = command_timeout_s
        self.bridge = bridge
        self.runner = LocalSubprocessRunner() if runner is None else runner
        self.default_test_command = default_test_command

    def _resolve(self, path: str) -> tuple[Path, str, str]:
        requested = _relative_path(path)
        destination = (self.repo / requested).resolve()
        try:
            relative = destination.relative_to(self.repo).as_posix()
        except ValueError:
            raise ScopeViolation(f"path escapes the repository: {path!r}") from None
        _relative_path(relative)
        return destination, requested.as_posix(), relative

    def list_files(self, path="."):
        directory, _, _ = self._resolve(path)
        if not directory.is_dir():
            raise ValueError("path is not a directory")
        paths = []
        for root, dirs, files in os.walk(directory, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _IGNORED)
            for name in sorted(files):
                file = Path(root, name)
                if name not in _IGNORED and not file.is_symlink():
                    paths.append(file.relative_to(self.repo).as_posix())
        return {"ok": True, "files": paths}

    def read_file(self, path, start_line=1, end_line=200):
        file, _, relative = self._resolve(path)
        if type(start_line) is not int or type(end_line) is not int or not 1 <= start_line <= end_line:
            raise ValueError("expected 1 <= start_line <= end_line")
        if not file.is_file():
            raise ValueError("path is not a regular file")
        with file.open(encoding="utf-8") as source:
            content = "".join(islice(source, start_line - 1, end_line))
        return {"ok": True, "path": relative, "start_line": start_line, "content": content}

    def grep_search(self, pattern, path=".", glob=None, fixed_strings=False, max_results=25):
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("pattern must be a nonempty string")
        if type(max_results) is not int or not 1 <= max_results <= 200:
            raise ValueError("max_results must be an integer between 1 and 200")
        if not isinstance(fixed_strings, bool):
            raise ValueError("fixed_strings must be a boolean")
        if glob is not None and not isinstance(glob, str):
            raise ValueError("glob must be a string")
        file, requested, relative = self._resolve(path)
        try:
            expression = re.compile(re.escape(pattern) if fixed_strings else pattern)
        except re.error as error:
            raise ValueError(f"invalid search pattern: {error}") from error

        matches = []
        result = {"ok": True, "matches": matches, "count": 0, "truncated": False}
        if requested != relative or _IGNORED.intersection(PurePosixPath(relative).parts):
            return result
        if not (file.is_file() or file.is_dir()):
            raise ValueError("path is not a regular file or directory")
        remaining = _OUTPUT_LIMIT
        for directory, name, relative_file in self._search_files(file, relative):
            if glob and not PurePosixPath(relative_file).match(glob):
                continue
            try:
                with _regular_file(directory, name) as (source, _):
                    content = source.read()
            except (OSError, ValueError):
                continue
            if b"\x00" in content:
                continue
            for lineno, line in enumerate(content.decode("utf-8", errors="replace").splitlines(), 1):
                if not expression.search(line):
                    continue
                if len(matches) == max_results or remaining == 0:
                    return {**result, "count": len(matches), "truncated": True}
                text = line[:300]
                matches.append({"path": relative_file, "line": lineno, "text": text[:remaining]})
                if len(text) > remaining:
                    return {**result, "count": len(matches), "truncated": True}
                remaining -= len(text)
        return {**result, "count": len(matches)}

    def _search_files(self, file, relative):
        path = PurePosixPath(relative)
        if not file.is_dir():
            with _parent_directory(self.repo, path.parent.parts) as directory:
                yield directory, path.name, relative
            return
        with _parent_directory(self.repo, path.parts) as root:
            for folder, dirs, files, directory in os.fwalk(".", dir_fd=root, follow_symlinks=False):
                dirs[:] = sorted(name for name in dirs if name not in _IGNORED)
                for name in sorted(files):
                    if name not in _IGNORED:
                        yield directory, name, (path / folder / name).as_posix()

    def _write_destination(self, path):
        file, requested, relative = self._resolve(path)
        if self.guarded and any(
            not any(_allowed(name, prefix) for prefix in self.prefixes)
            for name in (requested, relative)
        ):
            raise ScopeViolation(f"write outside allowed prefixes: {path!r}")
        return file, requested, relative

    def write_file(self, path, content):
        file, _, relative = self._write_destination(path)
        if not isinstance(content, str) or file == self.repo:
            raise ValueError("write_file requires a file path and string content")
        with _parent_directory(self.repo, Path(relative).parent.parts, create=True) as directory:
            try:
                existing = os.stat(file.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                mode = 0o644
            else:
                if not stat.S_ISREG(existing.st_mode):
                    raise ValueError("path is not a regular file")
                mode = stat.S_IMODE(existing.st_mode)
            _atomic_write_text(directory, file.name, content, mode)
        return {"ok": True, "path": relative}

    def edit_file(self, path, old_text, new_text, replace_all=False):
        if not isinstance(old_text, str) or not old_text:
            raise ValueError("old_text must be a nonempty string")
        if not isinstance(new_text, str) or not isinstance(replace_all, bool):
            raise ValueError("new_text must be a string and replace_all must be a boolean")
        file, requested, relative = self._write_destination(path)
        if requested != relative or file == self.repo:
            raise ValueError("path is not a regular file")
        try:
            with _parent_directory(self.repo, Path(relative).parent.parts) as directory:
                with _regular_file(directory, file.name) as (source, info):
                    content = source.read().decode("utf-8")
                count = content.count(old_text)
                if count == 0:
                    raise ValueError("old_text not found in target file; read_file to inspect exact lines")
                if count > 1 and not replace_all:
                    raise ValueError(
                        f"old_text matched {count} locations; provide more surrounding context or set replace_all=true"
                    )
                if old_text == new_text:
                    raise ValueError("new_text must differ from old_text")
                updated = content.replace(old_text, new_text, count)
                preview = _diff_preview(relative, content, updated)
                _atomic_write_text(directory, file.name, updated, stat.S_IMODE(info.st_mode), preserve_mode=True)
        except FileNotFoundError:
            raise ValueError("target file does not exist") from None
        return {"ok": True, "path": relative, "replacements": count, "diff_preview": preview}

    def run_tests(self, command=None, target=None, k=None):
        if command is None:
            command = self.default_test_command
        if command not in _TEST_COMMANDS:
            raise ValueError("test command is not allowlisted")
        args = _TEST_COMMANDS[command]
        if command != "pytest" and (target is not None or k is not None):
            raise ValueError("target and k are only supported for pytest")
        if k is not None:
            if (not isinstance(k, str) or not k.strip() or len(k) > 120
                    or k.lstrip().startswith("-") or not re.fullmatch(r"[A-Za-z0-9_ .:()-]+", k)):
                raise ValueError("k must be a safe pytest expression of 1 to 120 characters")
            args += ("-k", k)
        if target is not None:
            if not isinstance(target, str) or target.startswith("-"):
                raise ValueError("target must be a relative path and cannot start with '-'")
            file, _, relative = self._resolve(target)
            if not (file.is_file() or file.is_dir()):
                raise ValueError("pytest target must be an existing file or directory")
            args += ("--", relative)
        if command == "cargo_test" and not (self.repo / "Cargo.toml").is_file():
            return {
                "ok": False, "exit_code": 2, "timed_out": False, "stdout_summary": "",
                "stderr_summary": "Cargo.toml is missing from the repository root.",
            }
        return self.runner.run(
            args, self.repo, timeout_s=self.timeout,
            env={**command_environment(), "PYTHONDONTWRITEBYTECODE": "1"}, output_limit=_OUTPUT_LIMIT,
        )

    def git_status(self):
        if self.guarded and self.bridge:
            return self.bridge.controlled_status(self.repo)
        result = subprocess.run(
            ["git", "status", "--short"], cwd=self.repo, capture_output=True,
            text=True, errors="replace", timeout=self.timeout, env=command_environment(),
        )
        return {"ok": result.returncode == 0, "exit_code": result.returncode, "stdout_summary": result.stdout.strip()}

    def check_scope(self, base_sha=None):
        if self.guarded and self.bridge:
            return self.bridge.check_scope(self.repo, base_sha, self.prefixes)
        return {"ok": True, "enforced": False}

    def dispatch(self, name: str, arguments: dict) -> dict:
        commands = {
            "list_files": self.list_files, "read_file": self.read_file, "write_file": self.write_file,
            "grep_search": self.grep_search, "edit_file": self.edit_file,
            "run_tests": self.run_tests, "git_status": self.git_status, "check_scope": self.check_scope,
        }
        try:
            if name not in commands:
                raise ValueError(f"unknown tool: {name}")
            return commands[name](**arguments)
        except ScopeViolation as error:
            return {"ok": False, "blocked": True, "error": f"SCOPE_VIOLATION: {error}"}
        except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError) as error:
            return {"ok": False, "error": str(error)}
