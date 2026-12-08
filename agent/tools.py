from contextlib import contextmanager
from itertools import islice
import os
from pathlib import Path, PurePosixPath
import secrets
import signal
import stat
import subprocess
import tempfile

from .runtime_bridge import RuntimeBridge, command_environment


_IGNORED = {".git", "target", "__pycache__", ".venv"}
_TEST_COMMANDS = {
    "python_unittest": ("python3", "-m", "unittest", "discover", "-s", "tests", "-v"),
    "cargo_test": ("cargo", "test"),
    "slow_check": ("python3", "-c", "import time; time.sleep(60)"),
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
    _schema("write_file", "Replace a repository file within the allowed write paths.", {
        "path": _PATH, "content": {"type": "string"},
    }, ("path", "content")),
    _schema("run_tests", "Run an allowlisted test command in the repository.", {
        "command": {"type": "string", "enum": list(_TEST_COMMANDS), "default": "python_unittest"},
    }),
    _schema("git_status", "Read the Git working tree status."),
    _schema("check_scope", "Check changed paths against the run's write scope.", {
        "base_sha": {"type": "string"},
    }, ("base_sha",)),
]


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


def _output_summary(file) -> str:
    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(max(0, size - _OUTPUT_LIMIT))
    text = file.read(_OUTPUT_LIMIT).decode("utf-8", errors="replace").strip()
    return ("[output truncated]\n" if size > _OUTPUT_LIMIT else "") + text


@contextmanager
def _parent_directory(root: Path, directories):
    # Anchor directory traversal at the repository and refuse symlink swaps during writes.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for name in directories:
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


class AgentTools:
    def __init__(
        self, repo_dir, allowed_prefixes=(), *, guarded=True, command_timeout_s=15.0,
        bridge: RuntimeBridge | None = None,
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

    def write_file(self, path, content):
        file, requested, relative = self._resolve(path)
        if self.guarded and any(
            not any(_allowed(name, prefix) for prefix in self.prefixes)
            for name in (requested, relative)
        ):
            raise ScopeViolation(f"write outside allowed prefixes: {path!r}")
        if not isinstance(content, str) or file == self.repo:
            raise ValueError("write_file requires a file path and string content")
        with _parent_directory(self.repo, Path(relative).parent.parts) as directory:
            try:
                existing = os.stat(file.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                mode = 0o644
            else:
                if not stat.S_ISREG(existing.st_mode):
                    raise ValueError("path is not a regular file")
                mode = stat.S_IMODE(existing.st_mode) & 0o777
            temporary_name = ".agent-write-" + secrets.token_hex(8)
            descriptor = os.open(
                temporary_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode, dir_fd=directory,
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as temp:
                    temp.write(content)
                os.replace(temporary_name, file.name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(temporary_name, dir_fd=directory)
                raise
        return {"ok": True, "path": relative}

    def run_tests(self, command="python_unittest"):
        if command not in _TEST_COMMANDS:
            raise ValueError("test command is not allowlisted")
        args = _TEST_COMMANDS[command]
        if command == "cargo_test" and not (self.repo / "Cargo.toml").is_file():
            return {
                "ok": False, "exit_code": 2, "timed_out": False, "stdout_summary": "",
                "stderr_summary": "Cargo.toml is missing from the repository root.",
            }
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            try:
                with subprocess.Popen(
                    args, cwd=self.repo, start_new_session=True, stdin=subprocess.DEVNULL,
                    stdout=stdout, stderr=stderr,
                    env={**command_environment(), "PYTHONDONTWRITEBYTECODE": "1"},
                ) as process:
                    try:
                        exit_code = process.wait(timeout=self.timeout)
                        timed_out = False
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        exit_code = process.wait()
                        timed_out = True
            except OSError as error:
                return {
                    "ok": False, "exit_code": 127, "timed_out": False, "stdout_summary": "",
                    "stderr_summary": str(error),
                }
            return {
                "ok": exit_code == 0 and not timed_out, "exit_code": exit_code, "timed_out": timed_out,
                "stdout_summary": _output_summary(stdout), "stderr_summary": _output_summary(stderr),
            }

    def git_status(self):
        if self.guarded and self.bridge:
            return self.bridge.controlled_status(self.repo)
        result = subprocess.run(
            ["git", "status", "--short"], cwd=self.repo, capture_output=True,
            text=True, errors="replace", timeout=self.timeout, env=command_environment(),
        )
        return {"ok": result.returncode == 0, "exit_code": result.returncode, "stdout_summary": result.stdout.strip()}

    def check_scope(self, base_sha):
        if self.guarded and self.bridge:
            return self.bridge.check_scope(self.repo, base_sha, self.prefixes)
        return {"ok": True, "enforced": False}

    def dispatch(self, name: str, arguments: dict) -> dict:
        commands = {
            "list_files": self.list_files, "read_file": self.read_file, "write_file": self.write_file,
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
