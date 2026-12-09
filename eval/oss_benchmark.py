"""Run historical OSS repairs against hidden tests in fresh Git snapshots."""

import argparse
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from unittest.mock import patch

from agent import orchestrator
from agent.config import AgentConfig
from agent.runtime_bridge import RuntimeBridge, command_environment

from . import trajectory_analyzer as analyzer


DEFAULT_TASKS = Path(__file__).with_name("oss_tasks.json")
DEFAULT_CACHE = Path.home() / ".cache/reliable-coding-agent-runtime/repos"
TEST_GROUPS = ("fail_to_pass", "pass_to_pass")
SHA = re.compile(r"[0-9a-fA-F]{40}")
ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
GIT_TIMEOUT = 90
TEST_TIMEOUT = 60
DISABLED_TOOLS = {"edit_file", "grep_search"}
BENCHMARK_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError, tarfile.TarError)


@dataclass(frozen=True)
class Task:
    instance_id: str
    repo: str
    repo_url: str
    base_commit: str
    problem_statement: str
    test_patch: str
    fail_to_pass: tuple[str, ...]
    pass_to_pass: tuple[str, ...]
    fixed_commit: str | None = None
    commit_url: str | None = None
    allowed_prefixes: tuple[str, ...] = ()
    pythonpath_subdirs: tuple[str, ...] = ("src", ".")
    test_command: str = "pytest"
    visible_repro_test: dict | None = None


def _relative(path, *, allow_root=False):
    if not isinstance(path, str) or not path or "\0" in path or "\\" in path:
        raise ValueError(f"invalid checkout-relative path: {path!r}")
    relative = PurePosixPath(path)
    if (
        relative.is_absolute() or ".." in relative.parts
        or any(part.casefold() == ".git" for part in relative.parts)
        or (not allow_root and not relative.parts)
    ):
        raise ValueError(f"invalid checkout-relative path: {path!r}")
    return relative


def _strings(value, key):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ValueError(f"{key} must be an array of nonempty strings")
    return tuple(value)


def _task(record):
    if not isinstance(record, dict):
        raise ValueError("each task must be an object")
    for key, pattern in (("instance_id", ID), ("repo", REPO), ("base_commit", SHA)):
        value = record.get(key)
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise ValueError(f"invalid {key}: {value!r}")
    fixed = record.get("fixed_commit")
    if fixed is not None and (
        not isinstance(fixed, str) or not SHA.fullmatch(fixed) or fixed.lower() == record["base_commit"].lower()
    ):
        raise ValueError(f"invalid fixed_commit: {fixed!r}")
    if not isinstance(record.get("problem_statement"), str) or not record["problem_statement"].strip():
        raise ValueError("problem_statement must be nonempty text")
    if not isinstance(record.get("test_patch"), str):
        raise ValueError("test_patch must be text")
    if "repo_url" in record and not isinstance(record["repo_url"], str):
        raise ValueError("repo_url must be text")
    groups = {
        key: _strings(record.get(key, record.get(key.upper(), [])), key) for key in TEST_GROUPS
    }
    for targets in groups.values():
        for target in targets:
            path = target.split("::", 1)[0]
            _relative(path, allow_root=True)
            if path.startswith("-"):
                raise ValueError(f"invalid test selector: {target!r}")

    raw_prefixes = _strings(record.get("allowed_prefixes", []), "allowed_prefixes")
    prefixes = tuple(_relative(item).as_posix() + ("/" if item.endswith("/") else "") for item in raw_prefixes)
    pythonpath = tuple(
        _relative(item, allow_root=True).as_posix()
        for item in _strings(record.get("pythonpath_subdirs", ["src", "."]), "pythonpath_subdirs")
    )
    command = record.get("test_command", "pytest")
    if command not in ("pytest", "python_unittest"):
        raise ValueError(f"unsupported test command: {command!r}")
    repro = record.get("visible_repro_test")
    if repro is not None:
        if not isinstance(repro, dict) or not isinstance(repro.get("content"), str):
            raise ValueError("visible_repro_test requires a path and string content")
        _relative(repro.get("path"))

    return Task(
        instance_id=record["instance_id"], repo=record["repo"],
        repo_url=record.get("repo_url") or f'https://github.com/{record["repo"]}.git',
        base_commit=record["base_commit"], fixed_commit=fixed, commit_url=record.get("commit_url"),
        problem_statement=record["problem_statement"], allowed_prefixes=prefixes,
        pythonpath_subdirs=pythonpath, test_command=command, test_patch=record["test_patch"],
        visible_repro_test=repro, **groups,
    )


def load_tasks(path):
    path = Path(path)
    with path.open(encoding="utf-8") as source:
        if path.suffix.lower() == ".jsonl":
            records = [json.loads(line) for line in source if line.strip()]
        else:
            records = json.load(source)
    if isinstance(records, dict):
        records = records.get("tasks")
    if not isinstance(records, list):
        raise ValueError("task input must contain an array of tasks")
    tasks = []
    seen = set()
    for index, record in enumerate(records, 1):
        try:
            task = _task(record)
            if task.instance_id in seen:
                raise ValueError(f"duplicate instance_id: {task.instance_id}")
        except ValueError as error:
            raise ValueError(f"{path}, task {index}: {error}") from error
        seen.add(task.instance_id)
        tasks.append(task)
    return tasks


def _git(repo, *args, input=None, stdout=subprocess.PIPE, env=None, check=True):
    environment = {
        **command_environment(),
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
        **(env or {}),
    }
    result = subprocess.run(
        ["git", "-C", str(repo), *map(str, args)], input=input, stdout=stdout, stderr=subprocess.PIPE,
        timeout=GIT_TIMEOUT, env=environment,
    )
    if check and result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"git {args[0]} (exit {result.returncode}): {error}")
    return result


def _git_text(repo, *args, **kwargs):
    return _git(repo, *args, **kwargs).stdout.decode().strip()


def ensure_repo(repo, repo_url, cache_dir=DEFAULT_CACHE, *, revisions=()):
    """Clone a bare cache and fetch only requested revisions missing from it."""
    if not REPO.fullmatch(repo):
        raise ValueError(f"invalid GitHub repository: {repo!r}")
    cache_dir = Path(cache_dir).expanduser().resolve()
    if cache_dir.is_relative_to(DEFAULT_TASKS.parent.parent.resolve()):
        raise ValueError("upstream repositories must be cached outside the project checkout")
    cache_dir.mkdir(parents=True, exist_ok=True)
    destination = cache_dir / repo.replace("/", "__")
    if not destination.exists():
        with tempfile.TemporaryDirectory(prefix="clone-", dir=cache_dir) as temp:
            clone = Path(temp) / "repo"
            _git(cache_dir, "clone", "--bare", "--", repo_url, clone)
            try:
                clone.rename(destination)
            except OSError:
                if not destination.is_dir():
                    raise
    _git(destination, "rev-parse", "--git-dir")
    for revision in revisions:
        if not SHA.fullmatch(revision):
            raise ValueError(f"expected a full commit SHA: {revision!r}")
        if _git(destination, "cat-file", "-e", f"{revision}^{{commit}}", check=False).returncode:
            _git(destination, "fetch", "--no-tags", "--", repo_url, revision)
            _git(destination, "cat-file", "-e", f"{revision}^{{commit}}")
    return destination


@contextmanager
def export_clean_snapshot(repo_cache, revision, visible_repro_test=None, *, temp_root=None):
    """Yield a fresh worktree and its synthetic root commit, then remove it."""
    if not SHA.fullmatch(revision):
        raise ValueError(f"expected a full commit SHA: {revision!r}")
    prefix = ".rcar-oss-" if temp_root is not None else "rcar-oss-"
    with tempfile.TemporaryDirectory(prefix=prefix, dir=temp_root) as directory, tempfile.TemporaryFile() as archive:
        repo = Path(directory) / "workspace"
        repo.mkdir()
        _git(repo_cache, "archive", "--format=tar", revision, stdout=archive)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:") as source:
            source.extractall(repo, filter="data")
        if (repo / ".git").exists() or (repo / ".git").is_symlink():
            raise ValueError("archive unexpectedly contains .git")
        if visible_repro_test is not None:
            path = repo / _relative(visible_repro_test["path"])
            if not path.parent.resolve().is_relative_to(repo.resolve()):
                raise ValueError("visible reproduction path escapes the checkout")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8") as output:
                output.write(visible_repro_test["content"])

        _git(repo, "init", "--quiet", "--template=")
        _git(repo, "add", "--all", "--force")
        tree = _git_text(repo, "write-tree")
        base = _git_text(
            repo, "commit-tree", tree, "-m", "Benchmark source snapshot",
            env={
                "GIT_AUTHOR_NAME": "OSS benchmark", "GIT_AUTHOR_EMAIL": "benchmark@example.invalid",
                "GIT_COMMITTER_NAME": "OSS benchmark", "GIT_COMMITTER_EMAIL": "benchmark@example.invalid",
            },
        )
        _git(repo, "update-ref", "HEAD", base)
        yield repo, base


def _allowed(path, prefixes):
    return any(
        path.startswith(prefix) if prefix.endswith("/") else path == prefix or path.startswith(prefix + "/")
        for prefix in prefixes
    )


def _git_paths(output):
    return [os.fsdecode(path) for path in output.split(b"\0") if path]


def _test_path(path):
    parts = PurePosixPath(path).parts
    return (
        any(part in ("tests", "test", "testing") for part in parts)
        or parts[-1] in ("conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
        or parts[-1].startswith("test_") or parts[-1].endswith("_test.py")
    )


def _source_prefixes(repo, task):
    if task.allowed_prefixes:
        return task.allowed_prefixes
    prefixes = set()
    for path in _git_paths(_git(repo, "ls-files", "-z").stdout):
        if not path.endswith(".py") or path.startswith(".") or _test_path(path):
            continue
        parts = PurePosixPath(path).parts
        if len(parts) > 2 and parts[0] == "src":
            prefix = "/".join(parts[:2]) + "/"
        else:
            prefix = parts[0] + "/" if len(parts) > 1 else path
        prefixes.add(prefix)
    if not prefixes:
        raise ValueError("no Python source paths found; specify allowed_prefixes")
    return tuple(sorted(prefixes))


def collect_candidate(repo, base, allowed_prefixes, *, protected_paths=()):
    """Diff tracked and untracked edits using an index private to the evaluator."""
    with tempfile.TemporaryDirectory(prefix="rcar-index-") as directory:
        env = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
        _git(repo, "read-tree", base, env=env)
        _git(repo, "add", "--all", env=env)
        options = ("diff", "--cached", "--no-renames", "--no-ext-diff", "--no-textconv")
        changed = sorted(_git_paths(_git(repo, *options, "--name-only", "-z", base, "--", env=env).stdout))
        selected = [
            path for path in changed
            if not _outside_scope(path, allowed_prefixes, protected_paths)
        ]
        diff = (
            _git(repo, "--literal-pathspecs", *options, "--binary", base, "--", *selected, env=env).stdout
            if selected else b""
        )
    return diff, changed


def _patch_paths(repo, diff):
    if not diff:
        return set()
    stats = _git(repo, "apply", "--numstat", "-z", "-", input=diff).stdout
    paths = set()
    for item in _git_paths(stats):
        _, _, path = item.split("\t", 2)
        paths.add(path)
    return paths


def _protected_paths(repo, task):
    protected = _patch_paths(repo, task.test_patch.encode())
    for selector in (*task.fail_to_pass, *task.pass_to_pass):
        path = selector.split("::", 1)[0]
        if task.test_command == "python_unittest" and not path.endswith(".py"):
            parts = path.split(".")
            protected.update(
                "/".join(parts[:length]) + ".py" for length in range(1, len(parts) + 1)
                if (repo / ("/".join(parts[:length]) + ".py")).is_file()
            )
        else:
            protected.add(_relative(path, allow_root=True).as_posix())
    if task.visible_repro_test:
        protected.add(_relative(task.visible_repro_test["path"]).as_posix())
    return protected


def _outside_scope(path, prefixes, protected):
    return not _allowed(path, prefixes) or _allowed(path, protected) or _test_path(path)


def _test_settings(repo, task):
    paths = [(repo / part).resolve() for part in task.pythonpath_subdirs if (repo / part).is_dir()]
    if any(not path.is_relative_to(repo.resolve()) for path in paths):
        raise ValueError("PYTHONPATH must stay inside the checkout")
    return {
        "PYTHONPATH": os.pathsep.join(map(str, paths)),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1", "TZ": "UTC",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": "", "PYTEST_PLUGINS": "",
    }


def _test_result(exit_code=None, output="", *, infra_error=False):
    return {"exit_code": exit_code, "passed": exit_code == 0, "output": output, "infra_error": infra_error}


def _run_tests(repo, task, targets):
    if not targets:
        return _test_result(0, "No test selectors declared.")
    if task.test_command == "pytest":
        args = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "--", *targets]
    else:
        names = []
        for target in targets:
            path, *node = target.split("::")
            names.append(".".join([path.removesuffix(".py").replace("/", "."), *node]) if node else path)
        args = ["-m", "unittest", "--", *names]
    env = {**command_environment(), **_test_settings(repo, task)}
    with tempfile.TemporaryFile() as output:
        with subprocess.Popen(
            [sys.executable, *args], cwd=repo, env=env, start_new_session=True,
            stdout=output, stderr=subprocess.STDOUT,
        ) as process:
            try:
                code = process.wait(timeout=TEST_TIMEOUT)
                timed_out = False
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                code, timed_out = 124, True
        size = output.tell()
        output.seek(max(0, size - 32000))
        text = output.read().decode(errors="replace")
    if size > 32000:
        text = "[earlier output truncated]\n" + text
    if timed_out:
        text += f"\nTest command exceeded {TEST_TIMEOUT} seconds."
    infra = timed_out or code < 0 or (task.test_command == "pytest" and code not in (0, 1))
    return _test_result(code, text, infra_error=infra)


def _checks(changed_files=()):
    return {
        "patch_applied": False, "changed_files": list(changed_files), "outside_allowed_scope": False,
        "infra_error": False, **{key: _test_result(output="Not run.") for key in TEST_GROUPS},
    }


def _score_tests(repo, task, checks):
    for key in TEST_GROUPS:
        checks[key] = _run_tests(repo, task, getattr(task, key))
    checks["infra_error"] = any(checks[key]["infra_error"] for key in TEST_GROUPS)


def _apply(repo, diff, *, reverse=False, index=False, check=True):
    flags = [flag for flag, enabled in (("--reverse", reverse), ("--index", index)) if enabled]
    return _git(repo, "apply", "--binary", *flags, "-", input=diff, check=check)


def grade_candidate(repo_cache, task, candidate, changed_files):
    """Score only a permitted patch reapplied to the original source and hidden tests."""
    checks = _checks(changed_files)
    if task.allowed_prefixes:
        checks["outside_allowed_scope"] = any(not _allowed(path, task.allowed_prefixes) for path in changed_files)
    try:
        with export_clean_snapshot(repo_cache, task.base_commit) as (repo, _):
            prefixes = _source_prefixes(repo, task)
            protected = _protected_paths(repo, task)
            checks["outside_allowed_scope"] = any(_outside_scope(path, prefixes, protected) for path in changed_files)
            if not candidate:
                return checks
            applied = _apply(repo, candidate, index=True, check=False)
            if applied.returncode:
                checks["patch_error"] = applied.stderr.decode(errors="replace").strip()
                return checks
            paths = _git_paths(_git(repo, "diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD").stdout)
            if any(_outside_scope(path, prefixes, protected) for path in paths):
                checks["outside_allowed_scope"] = True
                return checks
            checks["patch_applied"] = True
            if task.test_patch:
                _apply(repo, task.test_patch.encode())
            _score_tests(repo, task, checks)
    except BENCHMARK_ERRORS as error:
        checks.update(infra_error=True, error=str(error))
    return checks


def _reference(repo_cache, task, revision, *, fixed=False):
    checks = _checks()
    try:
        with export_clean_snapshot(repo_cache, revision) as (repo, _):
            hidden = task.test_patch.encode()
            if fixed and hidden:
                # These upstream tests already include the oracle at the fixed revision.
                # Reverse and reapply it to verify the exact patch on both snapshots.
                _apply(repo, hidden, reverse=True)
            if hidden:
                _apply(repo, hidden)
            checks["patch_applied"] = True
            _score_tests(repo, task, checks)
    except BENCHMARK_ERRORS as error:
        checks.update(infra_error=True, error=str(error))
    return checks


def _verify_task(task, cache_dir):
    row = {
        "instance_id": task.instance_id, "repo": task.repo, "base_commit": task.base_commit,
        "fixed_commit": task.fixed_commit, "commit_url": task.commit_url, "passed": False,
        "before": _checks(), "after": _checks(),
    }
    try:
        if not task.fixed_commit:
            raise ValueError("reference verification requires fixed_commit")
        if not all(getattr(task, key) for key in TEST_GROUPS):
            raise ValueError("reference verification requires both test groups")
        repo = ensure_repo(task.repo, task.repo_url, cache_dir, revisions=(task.base_commit, task.fixed_commit))
        parent = _git_text(repo, "rev-parse", f"{task.fixed_commit}^")
        if parent != task.base_commit.lower():
            raise ValueError("base_commit must be the first parent of fixed_commit")
        before = row["before"] = _reference(repo, task, task.base_commit)
        after = row["after"] = _reference(repo, task, task.fixed_commit, fixed=True)
        row["passed"] = (
            not before["infra_error"] and not after["infra_error"]
            and before["fail_to_pass"]["exit_code"] not in (None, 0)
            and before["pass_to_pass"]["exit_code"] == 0
            and after["fail_to_pass"]["exit_code"] == 0 and after["pass_to_pass"]["exit_code"] == 0
        )
    except BENCHMARK_ERRORS as error:
        row["error"] = str(error)
    return row


def verify_all(tasks, cache_dir, out):
    rows = []
    print(f'{"Instance":<54}  Base F2P/P2P  Fixed F2P/P2P  Result', flush=True)
    for task in tasks:
        row = _verify_task(task, cache_dir)
        rows.append(row)
        codes = [
            "/".join(
                str(row[state][key]["exit_code"]) if row[state][key]["exit_code"] is not None else "—"
                for key in TEST_GROUPS
            )
            for state in ("before", "after")
        ]
        status = "PASS" if row["passed"] else "FAIL"
        print(f'{task.instance_id:<54}  {codes[0]:^12}  {codes[1]:^13}  {status}', flush=True)
        for error in (row.get("error"), row["before"].get("error"), row["after"].get("error")):
            if error:
                print(f"  {error}", flush=True)
    passed = sum(row["passed"] for row in rows)
    analyzer.write_json(out / "reference_verification.json", {
        "total": len(rows), "passed": passed, "tasks": rows,
    })
    print(f"{passed}/{len(rows)} tasks passed red/green reference verification.")
    return passed == len(rows)


@contextmanager
def _tool_ablation(ablation):
    if ablation == "full_tools":
        yield
        return
    schemas_for = orchestrator.tool_schemas_for
    dispatch = orchestrator.AgentTools.dispatch

    def schemas(*args, **kwargs):
        return [schema for schema in schemas_for(*args, **kwargs) if schema["function"]["name"] not in DISABLED_TOOLS]

    def restricted_dispatch(tools, name, arguments):
        if name in DISABLED_TOOLS:
            return {"ok": False, "error": f"Tool disabled for this run: {name}"}
        return dispatch(tools, name, arguments)

    with patch.object(orchestrator, "tool_schemas_for", schemas), patch.object(
        orchestrator.AgentTools, "dispatch", restricted_dispatch
    ):
        yield


def _trace_event(event):
    if event["type"] == "llm_delta":
        return None
    if event["type"] == "tool_result" and event.get("name") == "read_file":
        return {**event, "result": {key: value for key, value in event["result"].items() if key != "content"}}
    return event


def _run_live_task(task, cache_dir, directory, mode, ablation, config):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "traj.json").unlink(missing_ok=True)
    (directory / "ledger.json").unlink(missing_ok=True)
    started = time.monotonic()
    agent_elapsed = None
    terminal, counts, tool_counts = {}, Counter(), Counter()
    candidate, changed = b"", []
    checks = _checks()
    events_path = directory / "events.jsonl"
    with events_path.open("ab+") as log:
        def record(event):
            entry = {"elapsed_s": round(time.monotonic() - started, 3), **event}
            log.write((json.dumps(entry) + "\n").encode())
            log.flush()

        # A killed process may have left a partial final line.
        if log.tell():
            log.seek(-1, os.SEEK_END)
            if log.read(1) != b"\n":
                log.write(b"\n")
        record({"type": "benchmark_run_started", "mode": mode, "ablation": ablation})
        try:
            upstream = ensure_repo(task.repo, task.repo_url, cache_dir, revisions=(task.base_commit,))
            snap_root = Path.home() if sys.platform == "darwin" and config.execution_backend == "docker" else None
            with export_clean_snapshot(
                upstream, task.base_commit, task.visible_repro_test, temp_root=snap_root,
            ) as (work, base):
                task = replace(task, allowed_prefixes=_source_prefixes(work, task))
                protected = _protected_paths(work, task)
                db = work.parent / "runtime.sqlite"
                agent_started = time.monotonic()
                with patch.dict(os.environ, _test_settings(work, task)), _tool_ablation(ablation):
                    for event in orchestrator.stream_agent_task(
                        task.problem_statement, work, db, task.allowed_prefixes, base, config,
                        mode=mode, test_command=task.test_command,
                    ):
                        kind = event["type"]
                        counts[kind] += 1
                        if kind == "tool_call":
                            tool_counts[event["name"]] += 1
                        if kind in ("run_started", "run_completed"):
                            terminal.update(event)
                        entry = _trace_event(event)
                        if entry is not None:
                            record(entry)
                agent_elapsed = time.monotonic() - agent_started
                if not counts["run_completed"]:
                    raise RuntimeError("agent run ended without a terminal event")
                candidate, changed = collect_candidate(work, base, task.allowed_prefixes, protected_paths=protected)
                if terminal.get("job_id") is not None:
                    analyzer.write_json(directory / "ledger.json", RuntimeBridge(db).trace(terminal["job_id"]))
            checks = grade_candidate(upstream, task, candidate, changed)
            if not counts["run_started"]:
                checks.update(infra_error=True, error=terminal.get("summary", "Agent initialization failed."))
        except BENCHMARK_ERRORS as error:
            message = config.redact(str(error))
            checks = {**_checks(changed), "infra_error": True, "error": message}
            record({"type": "infra_error", "error": message})
            terminal.update(status="Failed", summary=message)

    traj = {
        "instance_id": task.instance_id, "repo": task.repo, "mode": mode, "ablation": ablation,
        "status": terminal.get("status", "Failed"), "summary": terminal.get("summary", ""),
        "elapsed_s": round(agent_elapsed if agent_elapsed is not None else time.monotonic() - started, 3),
        "total_tokens": terminal.get("total_tokens", 0),
        "estimated_cost_usd": terminal.get("estimated_cost_usd", 0.0),
        "llm_calls_count": counts["llm_call_recorded"], "tool_counts": dict(tool_counts),
        "guardrail_blocks": terminal.get("guardrail_blocks", counts["guardrail_blocked"]),
        "compaction_events": counts["context_compacted"], "loop_guard_triggered": bool(counts["loop_guard_triggered"]),
        "changed_files": changed, "candidate_diff_empty": not candidate, "job_id": terminal.get("job_id"),
    }
    analyzer.atomic_write(directory / "candidate.diff", candidate)
    analyzer.write_json(directory / "checks.json", checks)
    # Publish the completion marker only after the other artifacts.
    analyzer.write_json(directory / "traj.json", traj)
    return analyzer.classify_outcome(traj, checks, analyzer.read_events(events_path))


def _run_live(tasks, args, modes, config):
    for mode in modes:
        for task in tasks:
            directory = args.out / f"{mode}_{args.ablation}" / task.instance_id
            traj = analyzer.read_json(directory / "traj.json")
            checks = analyzer.read_json(directory / "checks.json")
            if args.resume and analyzer.is_complete(traj, checks):
                print(f"{mode}/{args.ablation} {task.instance_id}: resumed", flush=True)
                continue
            outcome = _run_live_task(task, args.cache_dir, directory, mode, args.ablation, config)
            analyzer.analyze(args.out)
            print(f"{mode}/{args.ablation} {task.instance_id}: {outcome}", flush=True)
    analyzer.analyze(args.out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=Path, default=DEFAULT_TASKS)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--out", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--verify-all", action="store_true", help="Verify each upstream fix against its pinned parent")
    action.add_argument(
        "--live", action="store_true",
        help="Run the configured LLM endpoint with upstream test dependencies from the active Python environment",
    )
    parser.add_argument("--modes", default="guarded")
    parser.add_argument("--ablation", choices=("full_tools", "write_only"), default="full_tools")
    parser.add_argument("--filter", default="")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--max-steps", type=int)
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)

    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        tasks = [
            task for task in load_tasks(args.tasks)
            if args.filter in task.instance_id or args.filter in task.repo
        ][:args.limit]
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if not tasks:
        parser.error("no matching tasks")
    args.out = args.out.expanduser().resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    if args.verify_all:
        return 0 if verify_all(tasks, args.cache_dir, args.out) else 1

    modes = tuple(dict.fromkeys(mode.strip() for mode in args.modes.split(",")))
    if any(mode not in orchestrator.ABLATION_MODES for mode in modes):
        parser.error("--modes must contain only " + ", ".join(orchestrator.ABLATION_MODES))
    try:
        config = replace(AgentConfig(), **{
            key: value for key, value in (
                ("max_steps", args.max_steps), ("max_total_tokens", args.max_tokens),
            ) if value is not None
        })
    except ValueError as error:
        parser.error(str(error))
    _run_live(tasks, args, modes, config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
