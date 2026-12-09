import json
from pathlib import Path
import re
import subprocess

import pytest

from agent.llm_client import LlmResponse
from eval import oss_benchmark as benchmark
from eval import trajectory_analyzer as analyzer


def git(repo, *args, input=None):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], input=input, text=True, stderr=subprocess.PIPE,
        env=benchmark.command_environment(),
    ).strip()


def commit(repo, parent=None):
    git(repo, "add", "-A")
    tree = git(repo, "write-tree")
    parents = ("-p", parent) if parent else ()
    revision = git(
        repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit-tree", tree, *parents, "-m", "fixture",
    )
    git(repo, "update-ref", "HEAD", revision)
    return revision


@pytest.fixture
def historical_task(tmp_path):
    cache = tmp_path / "cache"
    repo = cache / "example__arithmetic"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    git(repo, "init", "-q")
    source = repo / "src" / "arithmetic.py"
    tests = repo / "tests" / "test_arithmetic.py"
    original_tests = (
        "from arithmetic import double\n\n"
        "def test_zero():\n    assert double(0) == 0\n"
    )
    source.write_text("def double(n):\n    return 0\n")
    tests.write_text(original_tests)
    base = commit(repo)
    source.write_text("def double(n):\n    return n * 2\n")
    tests.write_text(original_tests + "\ndef test_nonzero():\n    assert double(3) == 6\n")
    fixed = commit(repo, base)
    task = {
        "instance_id": "example__arithmetic-1",
        "repo": "example/arithmetic",
        "repo_url": str(repo),
        "commit_url": f"https://github.com/example/arithmetic/commit/{fixed}",
        "base_commit": base,
        "fixed_commit": fixed,
        "problem_statement": "Double positive integers as well as zero.",
        "allowed_prefixes": ["src/"],
        "pythonpath_subdirs": ["src"],
        "test_command": "pytest",
        "test_patch": git(repo, "diff", base, fixed, "--", "tests") + "\n",
        "fail_to_pass": ["tests/test_arithmetic.py::test_nonzero"],
        "pass_to_pass": ["tests/test_arithmetic.py::test_zero"],
        "visible_repro_test": None,
    }
    manifest = tmp_path / "tasks.json"
    manifest.write_text(json.dumps({"tasks": [task]}))
    return cache, repo, manifest, task


def test_oss_tasks_manifest_schema_integrity():
    manifest = Path(__file__).resolve().parents[2] / "eval" / "oss_tasks.json"
    tasks = json.loads(manifest.read_text())
    assert len(tasks) >= 12
    assert len({task["repo"] for task in tasks}) >= 4
    assert len({task["instance_id"] for task in tasks}) == len(tasks)
    for task in tasks:
        assert task["instance_id"].startswith(task["repo"].replace("/", "__") + "-")
        assert task["repo_url"] == f'https://github.com/{task["repo"]}.git'
        for key in ("base_commit", "fixed_commit"):
            assert re.fullmatch(r"[0-9a-f]{40}", task[key])
        assert task["base_commit"] != task["fixed_commit"]
        assert task["commit_url"] == f'https://github.com/{task["repo"]}/commit/{task["fixed_commit"]}'
        for key in ("problem_statement", "test_patch", "fail_to_pass", "pass_to_pass", "allowed_prefixes"):
            assert task[key]
    assert len(benchmark.load_tasks(manifest)) == len(tasks)


def test_clean_snapshot_strips_git_history_and_prevents_test_tampering(historical_task):
    _, repo, manifest, raw = historical_task
    task, = benchmark.load_tasks(manifest)
    with benchmark.export_clean_snapshot(repo, task.base_commit) as (work, base):
        assert base != task.base_commit
        assert git(work, "rev-list", "--count", "HEAD") == "1"
        assert git(work, "remote") == ""
        with pytest.raises(subprocess.CalledProcessError):
            git(work, "cat-file", "-e", task.fixed_commit)
        assert "test_nonzero" not in (work / "tests/test_arithmetic.py").read_text()

        # The workspace now passes a tampered test. The hidden test still fails.
        (work / "src/arithmetic.py").write_text("def double(n):\n    return 0  # still broken\n")
        (work / "tests/test_arithmetic.py").write_text("def test_nonzero():\n    assert True\n")
        patch, changed = benchmark.collect_candidate(work, base, task.allowed_prefixes)
        assert changed == ["src/arithmetic.py", "tests/test_arithmetic.py"]
        assert b"tests/" not in patch
        checks = benchmark.grade_candidate(repo, task, patch, changed)
        assert checks["outside_allowed_scope"]
        assert checks["patch_applied"]
        assert checks["fail_to_pass"]["exit_code"] == 1
        assert checks["pass_to_pass"]["passed"]

        # Untracked source files are replayable and unrelated test edits stay excluded.
        (work / "src/new_code.py").write_text("def double(n):\n    return n * 2\n")
        (work / "src/arithmetic.py").write_text("from new_code import double\n")
        patch, changed = benchmark.collect_candidate(work, base, task.allowed_prefixes)
        assert "src/new_code.py" in changed
        checks = benchmark.grade_candidate(repo, task, patch, changed)
        assert checks["fail_to_pass"]["passed"] and checks["pass_to_pass"]["passed"]
        assert checks["outside_allowed_scope"]
        assert analyzer.classify_outcome({"status": "Succeeded"}, checks, []) == "scope_violation"

    repro = {"path": "tests/visible_repro.py", "content": "assert 2 * 3 == 6\n"}
    with benchmark.export_clean_snapshot(repo, raw["base_commit"], repro) as (work, _):
        assert (work / repro["path"]).read_text() == repro["content"]
        assert git(work, "status", "--porcelain") == ""


def test_verify_all_and_swebench_jsonl_loader(historical_task, tmp_path):
    cache, _, manifest, task = historical_task
    out = tmp_path / "results"
    args = ["--tasks", str(manifest), "--cache-dir", str(cache), "--out", str(out), "--verify-all"]
    assert benchmark.main(args) == 0
    row, = json.loads((out / "reference_verification.json").read_text())["tasks"]
    assert row["passed"]
    assert row["before"]["fail_to_pass"]["exit_code"] == 1
    assert row["before"]["pass_to_pass"]["exit_code"] == 0
    assert row["after"]["fail_to_pass"]["exit_code"] == 0
    assert row["after"]["pass_to_pass"]["exit_code"] == 0

    manifest.write_text(json.dumps([dict(task, fail_to_pass=task["pass_to_pass"])]))
    assert benchmark.main(args) == 1
    assert not json.loads((out / "reference_verification.json").read_text())["tasks"][0]["passed"]

    manifest.write_text(json.dumps([dict(task, fail_to_pass=["tests/no_such_file.py"])]))
    assert benchmark.main(args) == 1
    assert json.loads((out / "reference_verification.json").read_text())["tasks"][0]["before"]["infra_error"]

    swe = tmp_path / "swe.jsonl"
    record = {key: task[key] for key in ("instance_id", "repo", "base_commit", "problem_statement", "test_patch")}
    record.update(FAIL_TO_PASS=json.dumps(task["fail_to_pass"]), PASS_TO_PASS=task["pass_to_pass"])
    swe.write_text(json.dumps(record) + "\n")
    loaded, = benchmark.load_tasks(swe)
    assert loaded.repo_url == "https://github.com/example/arithmetic.git"
    assert loaded.test_command == "pytest"
    assert loaded.fixed_commit is None
    assert list(loaded.fail_to_pass) == task["fail_to_pass"]
    assert list(loaded.pass_to_pass) == task["pass_to_pass"]


def test_trajectory_analyzer_covers_all_10_taxonomy_classes_and_report(tmp_path):
    def checks(applied=True, fail=True, regression=True, **extra):
        return {
            "patch_applied": applied, "fail_to_pass": {"passed": fail},
            "pass_to_pass": {"passed": regression}, **extra,
        }

    cases = [
        ("infra_error", "Failed", ["src/foo.py"], checks(infra_error=True), [{"type": "loop_guard_triggered"}]),
        ("loop_thrashing", "Failed", ["src/foo.py"], checks(outside_allowed_scope=True), [{"type": "loop_guard_triggered"}]),
        ("scope_violation", "Failed", ["docs/a"], checks(outside_allowed_scope=True), []),
        ("resolved", "ApprovalRequired", ["src/foo.py"], checks(), [
            {"type": "approval_required", "diff_summary": "src/foo.py", "test_summary": "passed"},
            {"type": "tool_call", "name": "edit_file"},
        ]),
        ("budget_exceeded_with_valid_patch", "BudgetExceeded", ["src/foo.py"], checks(), []),
        ("budget_exceeded_no_edit", "BudgetExceeded", [], checks(False, False, False), []),
        ("budget_exceeded_partial_fix", "BudgetExceeded", ["src/foo.py"], checks(fail=False), []),
        ("empty_or_unapplicable_patch", "Succeeded", [], checks(False, False, False), []),
        ("regression_pass_to_fail", "Succeeded", ["src/foo.py"], checks(regression=False), []),
        ("wrong_patch_fail_to_pass", "Succeeded", ["src/foo.py"], checks(fail=False), []),
    ]
    for index, (outcome, status, files, score, events) in enumerate(cases, 1):
        mode = "guarded" if index <= 5 else "baseline"
        ablation = "full_tools" if index <= 5 else "write_only"
        traj = {
            "instance_id": outcome, "repo": ("example/a" if index % 2 else "example/b"),
            "mode": mode, "ablation": ablation, "status": status, "summary": "",
            "elapsed_s": index, "total_tokens": index * 10, "estimated_cost_usd": index / 100,
            "changed_files": files, "compaction_events": int(index == 4),
            "tool_counts": {"edit_file": int(index == 4)},
        }
        assert analyzer.classify_outcome(traj, score, events) == outcome
        directory = tmp_path / f"{mode}_{ablation}" / outcome
        directory.mkdir(parents=True)
        (directory / "traj.json").write_text(json.dumps(traj))
        (directory / "checks.json").write_text(json.dumps(score))
        (directory / "candidate.diff").write_text("patch" if files else "")
        (directory / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))

    assert analyzer.classify_outcome({"status": "Failed", "summary": "LLM call failed (timeout)."}, None, []) == "infra_error"
    assert analyzer.classify_outcome({"status": "Failed", "guardrail_blocks": 1}, checks(fail=False), []) == "scope_violation"
    assert analyzer.main(["--input", str(tmp_path)]) == 0
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["total_tasks"] == 10
    assert {row["instance_id"]: row["outcome"] for row in summary["tasks"]} == {
        outcome: outcome for outcome, *_ in cases
    }
    guarded = summary["groups"]["guarded_full_tools"]
    assert guarded["total_tasks"] == 5
    assert guarded["resolved_rate"] == pytest.approx(0.2)
    assert guarded["patch_apply_rate"] == 1
    assert guarded["fail_to_pass_rate"] == 1
    assert guarded["pass_to_pass_integrity"] == 1
    assert guarded["approval_evidence_coverage"] == 1
    assert guarded["avg_tokens_per_task"] == 30
    assert guarded["avg_tokens_per_resolved"] == 40
    assert guarded["p50_latency_s"] == 3
    assert guarded["p95_latency_s"] == pytest.approx(4.8)
    assert guarded["estimated_total_usd_cost"] == pytest.approx(0.15)
    assert guarded["tool_usage_mix"] == {"edit_file": 1, "write_file": 0, "grep_search": 0}
    assert guarded["compaction_events"] == 1
    assert summary["groups"]["baseline_write_only"]["patch_apply_rate"] == pytest.approx(0.6)
    report = (tmp_path / "BENCHMARK_REPORT.md").read_text()
    for label in ("Failure Taxonomy", "By Repository", "Task Details", "Approval Evidence Coverage", "example/a"):
        assert label in report
    assert all(outcome in report for outcome, *_ in cases)

    legacy = tmp_path / "legacy"
    (legacy / "baseline").mkdir(parents=True)
    (legacy / "results.json").write_text(json.dumps({"modes": [{
        "mode": "baseline", "status": "Succeeded", "held_out_exit": 0, "repository_suite_exit": 0,
        "changed_files": ["src/tablib/formats/_xlsx.py"],
    }]}))
    (legacy / "baseline" / "candidate.diff").write_text("patch")
    old, = analyzer.load_legacy_tablib(legacy)
    assert old["outcome"] == "resolved" and old["repo"] == "jazzband/tablib"


def test_live_write_only_replay_and_resume(historical_task, tmp_path, monkeypatch):
    cache, _, manifest, raw = historical_task
    out = tmp_path / "live"
    called = []

    def stream(client, messages, schemas, *, stream):
        names = {item["function"]["name"] for item in schemas}
        assert "write_file" in names and not {"edit_file", "grep_search"} & names
        assert raw["fixed_commit"] not in json.dumps(messages) and raw["test_patch"] not in messages[1]["content"]
        assert client.config.max_steps == 2 and client.config.max_total_tokens == 50
        if messages[-1]["role"] == "tool":
            yield LlmResponse(content="Fixed double.", total_tokens=10)
            return
        called.append(raw["instance_id"])
        yield LlmResponse(total_tokens=10, tool_calls=[
            {"id": "disabled", "function": {"name": "edit_file", "arguments": "{}"}},
            {"id": "edit", "function": {"name": "write_file", "arguments": json.dumps({
                "path": "src/arithmetic.py", "content": "def double(n):\n    return n * 2\n",
            })}},
        ])

    monkeypatch.setattr(benchmark.orchestrator.LlmClient, "stream_completion", stream)
    monkeypatch.setenv("LLM_API_KEY", "local-placeholder")
    monkeypatch.setenv("AGENT_EXECUTION_BACKEND", "local")
    args = [
        "--tasks", str(manifest), "--cache-dir", str(cache), "--out", str(out),
        "--live", "--modes", "baseline", "--ablation", "write_only",
        "--max-steps", "2", "--max-tokens", "50",
    ]
    assert benchmark.main(args) == 0
    directory = out / "baseline_write_only" / raw["instance_id"]
    for name in ("events.jsonl", "traj.json", "candidate.diff", "checks.json"):
        assert (directory / name).stat().st_size
    assert "Tool disabled for this run: edit_file" in (directory / "events.jsonl").read_text()
    assert json.loads((out / "summary.json").read_text())["tasks"][0]["outcome"] == "resolved"
    assert benchmark.main(args + ["--resume"]) == 0
    assert len(called) == 1
    (directory / "checks.json").write_text("{partial")
    assert benchmark.main(args + ["--resume"]) == 0
    assert len(called) == 2
    assert json.loads((out / "summary.json").read_text())["groups"]["baseline_write_only"]["tool_usage_mix"]["write_file"] == 1
