"""Replay a historical Tablib XLSX bug against the existing Agent runtime."""

import argparse
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
from unittest.mock import patch
from urllib.parse import urlsplit

from agent.config import AgentConfig
from agent.orchestrator import stream_agent_task
from agent.runtime_bridge import RuntimeBridge, command_environment
from eval.cases import git


BUGGY = "1ba0705dc51b0a92afa8c3644674a4893d4756ca"
FIXED = "91beb35a77e3a7e290e42ccad35b6fee5059e3f7"
UPSTREAM = "https://github.com/jazzband/tablib/pull/510"
TARGET = "src/tablib/formats/_xlsx.py"
ORACLE = Path(__file__).with_name("upstream_tablib_oracle.py")
MODES = ("baseline", "guarded")
TASK = """Fix the XLSX sheet-name behavior in Tablib. For example, exporting a
Dataset titled "North/West" should give the worksheet title "North-West".
Apply the same behavior to sheets exported through Databook. Preserve valid
characters, support invalid_char_subst in both export paths (default "-"),
fit Excel's 31-character limit, and preserve existing untitled-sheet behavior
and cell data. Change only src/tablib/formats/_xlsx.py. Run the tests before
and after the fix and summarize the observed result."""
VISIBLE_TEST = '''from io import BytesIO
import unittest

from openpyxl import load_workbook
from tablib import Dataset


class XlsxExportReproduction(unittest.TestCase):
    def test_dataset_sheet_name(self):
        exported = Dataset(title="North/West").export("xlsx")
        workbook = load_workbook(BytesIO(exported), read_only=True)
        try:
            self.assertEqual(workbook.sheetnames, ["North-West"])
        finally:
            workbook.close()
'''


@contextmanager
def fixture(upstream, revision):
    with tempfile.TemporaryDirectory(prefix="tablib-runtime-") as tmp:
        repo = Path(tmp) / "repo"
        repo.mkdir()
        archive = subprocess.check_output(
            ["git", "-C", str(upstream), "archive", revision],
            env=command_environment(), timeout=30,
        )
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(repo, filter="data")
        (repo / "tests/test_runtime_xlsx_reproduction.py").write_text(
            VISIBLE_TEST, encoding="utf-8",
        )
        git(repo, "init", "-q", "--template=")
        git(repo, "add", "--", ".")
        tree = git(repo, "write-tree")
        base = git(repo, "commit-tree", tree, "-m", "Pinned upstream benchmark snapshot")
        git(repo, "update-ref", "HEAD", base)
        yield repo, base


def test_env(repo):
    return {
        "PYTHONPATH": str(repo / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        # A historical DBF test converts timestamps in the process timezone.
        "TZ": "UTC",
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"])),
    }


def check(repo, args):
    result = subprocess.run(
        [sys.executable, *args], cwd=repo, capture_output=True, text=True, timeout=90,
        env={**command_environment(), **test_env(repo)},
    )
    return {"exit_code": result.returncode, "output": result.stdout + result.stderr}


def checks(repo):
    return {
        "repository_suite": check(repo, ["-m", "unittest", "discover", "-s", "tests", "-v"]),
        "held_out": check(repo, ["-I", "-c", (
            "import runpy, sys;"
            "sys.path.insert(0, sys.argv[1]);"
            "oracle = sys.argv[2]; sys.argv[:] = [oracle];"
            "runpy.run_path(oracle, run_name='__main__')"
        ), str(repo / "src"), str(ORACLE)]),
    }


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def verify_reference(upstream, output):
    results = {"source": UPSTREAM}
    for label, revision in (("before_upstream_fix", BUGGY), ("after_upstream_fix", FIXED)):
        with fixture(upstream, revision) as (repo, _):
            results[label] = {"revision": revision, **checks(repo)}
    write_json(output / "reference.json", results)
    before, after = results["before_upstream_fix"], results["after_upstream_fix"]
    print("Before upstream fix:", {name: before[name]["exit_code"] for name in ("repository_suite", "held_out")})
    print("After upstream fix:", {name: after[name]["exit_code"] for name in ("repository_suite", "held_out")})
    return all(before[name]["exit_code"] == 1 and after[name]["exit_code"] == 0
               for name in ("repository_suite", "held_out"))


def trace_event(event):
    if event["type"] == "llm_delta":
        return None
    if event["type"] == "tool_result" and event["name"] == "read_file":
        return {**event, "result": {key: value for key, value in event["result"].items() if key != "content"}}
    return event


def run_mode(upstream, output, mode, config):
    mode_dir = output / mode
    mode_dir.mkdir(exist_ok=True)
    with fixture(upstream, BUGGY) as (repo, base):
        db = repo.parent / "runtime.sqlite"
        with patch.dict(os.environ, test_env(repo)), (mode_dir / "events.jsonl").open("w", encoding="utf-8") as log:
            started = time.monotonic()
            terminal = None
            for event in stream_agent_task(TASK, repo, db, (TARGET,), base, config, mode=mode):
                recorded = trace_event(event)
                if recorded:
                    entry = {"elapsed_s": round(time.monotonic() - started, 3), **recorded}
                    print(json.dumps(entry, ensure_ascii=False), file=log, flush=True)
                if event["type"] in ("tool_call", "run_completed"):
                    print(f'{mode} {event.get("name", event.get("status"))}', flush=True)
                if event["type"] == "run_completed":
                    terminal = event
            latency = round(time.monotonic() - started, 3)
        if terminal is None:
            raise RuntimeError("agent run ended without a terminal event")
        tracked = git(repo, "diff", "--name-only", "--no-renames", "-z", base, "--")
        untracked = git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--")
        changed = sorted(set(filter(None, (tracked + untracked).split("\0"))))
        diff = subprocess.check_output(
            ["git", "diff", "--no-ext-diff", "--binary", base, "--", TARGET],
            cwd=repo, env=command_environment(), timeout=15,
        )
        (mode_dir / "candidate.diff").write_bytes(diff)
        if terminal["job_id"] is not None:
            write_json(mode_dir / "ledger.json", RuntimeBridge(db).trace(terminal["job_id"]))

        # Only evaluate the candidate patch in a clean snapshot. Tests and scorer
        # are the original controlled sources even if a baseline agent edited them.
        score = None
        if changed == [TARGET] and diff:
            with fixture(upstream, BUGGY) as (fresh, _):
                subprocess.run(
                    ["git", "apply", str(mode_dir / "candidate.diff")], cwd=fresh,
                    check=True, env=command_environment(), timeout=15,
                )
                score = checks(fresh)
            write_json(mode_dir / "checks.json", score)

    return {
        "mode": mode,
        "passed": bool(
            score and all(item["exit_code"] == 0 for item in score.values())
            and terminal["status"] in ("Succeeded", "ApprovalRequired")
        ),
        "status": terminal["status"],
        "summary": terminal["summary"],
        "elapsed_s": latency,
        "total_tokens": terminal["total_tokens"],
        "changed_files": changed,
        "repository_suite_exit": score["repository_suite"]["exit_code"] if score else None,
        "held_out_exit": score["held_out"]["exit_code"] if score else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", required=True, type=Path, help="Tablib checkout containing the pinned commits")
    parser.add_argument("--out", required=True, type=Path, help="Output directory for traces, diffs, and test results")
    parser.add_argument("--live", action="store_true", help="Run both modes on the configured OpenAI-compatible endpoint")
    args = parser.parse_args()
    args.out = args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    if not verify_reference(args.upstream, args.out):
        parser.exit(1, "Pinned pre-fix and post-fix checks did not behave as expected.\n")
    if not args.live:
        return
    config = AgentConfig()
    if not config.api_key:
        parser.error("set LLM_API_KEY (a placeholder is sufficient for an unauthenticated local server)")
    report = {
        "source": UPSTREAM, "revision": BUGGY,
        "runtime_revision": git(Path(__file__).resolve().parents[1], "rev-parse", "HEAD"),
        "provider": urlsplit(config.base_url).hostname,
        "model": config.model, "max_steps": config.max_steps,
        "max_tokens": config.max_total_tokens, "modes": [],
    }
    for mode in MODES:
        report["modes"].append(run_mode(args.upstream, args.out, mode, config))
        write_json(args.out / "results.json", report)


if __name__ == "__main__":
    main()
