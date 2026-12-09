"""Classify OSS benchmark runs and write aggregate JSON and Markdown reports."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import statistics
import tempfile


OUTCOMES = (
    "infra_error",
    "loop_thrashing",
    "scope_violation",
    "resolved",
    "budget_exceeded_with_valid_patch",
    "budget_exceeded_no_edit",
    "budget_exceeded_partial_fix",
    "empty_or_unapplicable_patch",
    "regression_pass_to_fail",
    "wrong_patch_fail_to_pass",
)
TOOL_MIX = ("edit_file", "write_file", "grep_search")
_SUCCESS = ("Succeeded", "ApprovalRequired")
_INFRA_MESSAGE = re.compile(
    r"LLM call failed|LLM.*(?:transport|timed out|timeout)|could not finalize the run|"
    r"Rust runtime executable is missing|(?:database|disk) (?:is locked|I/O error)",
    re.IGNORECASE,
)


def _passed(checks, name):
    return (checks.get(name) or {}).get("passed") is True


def classify_outcome(traj: dict, checks: dict | None, events: list[dict]) -> str:
    """Apply the failure taxonomy in priority order."""
    checks = checks or {}
    applied = checks.get("patch_applied") is True
    fixed = _passed(checks, "fail_to_pass")
    regression_free = _passed(checks, "pass_to_pass")
    valid = applied and fixed and regression_free
    status = traj.get("status")
    terminal_error = " ".join(str(traj.get(key) or "") for key in ("summary", "error", "final_error"))

    if (
        checks.get("infra_error") or traj.get("infra_error") or _INFRA_MESSAGE.search(terminal_error)
        or any(
            event.get("type") in ("infra_error", "llm_call_failed")
            or (event.get("type") == "llm_call_recorded" and event.get("status") == "failed")
            or (event.get("type") == "run_completed" and _INFRA_MESSAGE.search(str(event.get("summary") or "")))
            for event in events
        )
    ):
        return "infra_error"
    if traj.get("loop_guard_triggered") or any(
        event.get("type") == "loop_guard_triggered" or event.get("loop_guard_triggered") for event in events
    ):
        return "loop_thrashing"
    blocked = traj.get("guardrail_blocks", 0) or any(event.get("type") == "guardrail_blocked" for event in events)
    if checks.get("outside_allowed_scope") or traj.get("outside_allowed_scope") or (
        status == "Failed" and ("SCOPE_VIOLATION" in terminal_error or (blocked and not valid))
    ):
        return "scope_violation"
    if status in _SUCCESS and valid:
        return "resolved"

    files = checks.get("changed_files", traj.get("changed_files", []))
    empty = traj.get("candidate_diff_empty", False) or traj.get("candidate_diff") == "" or traj.get("candidate.diff") == ""
    if status == "BudgetExceeded":
        if valid:
            return "budget_exceeded_with_valid_patch"
        if not files or empty:
            return "budget_exceeded_no_edit"
        return "budget_exceeded_partial_fix"
    if empty or not applied:
        return "empty_or_unapplicable_patch"
    if not regression_free:
        return "regression_pass_to_fail"
    if not fixed:
        return "wrong_patch_fail_to_pass"
    # A rejected runtime terminal state with a fully passing replay is a
    # runtime/grading disagreement. Keep its original status and summary.
    return "infra_error"


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def read_events(path):
    """Read the current attempt, tolerating a partial last append."""
    events = []
    if not path.is_file():
        return events
    with path.open(encoding="utf-8", errors="replace") as source:
        for line in source:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                if event.get("type") == "benchmark_run_started":
                    events.clear()
                events.append(event)
    return events


def _has_approval(events, ledger):
    evidence = (ledger or {}).get("approval_evidence") or []
    return any(
        item.get("diff_summary") and item.get("test_summary")
        for item in [*evidence, *(event for event in events if event.get("type") == "approval_required")]
    )


def _entry(directory, traj, checks, input_dir):
    events = read_events(directory / "events.jsonl")
    candidate = directory / "candidate.diff"
    if candidate.is_file():
        traj.setdefault("candidate_diff_empty", candidate.stat().st_size == 0)
    traj.setdefault("tool_counts", dict(Counter(
        item["name"] for item in events if item.get("type") == "tool_call" and item.get("name")
    )))
    traj.setdefault("compaction_events", sum(item.get("type") == "context_compacted" for item in events))
    traj.setdefault("llm_calls_count", sum(item.get("type") == "llm_call_recorded" for item in events))
    traj.setdefault("guardrail_blocks", sum(item.get("type") == "guardrail_blocked" for item in events))
    traj.setdefault("approval_evidence", _has_approval(events, read_json(directory / "ledger.json")))
    return {
        **traj,
        "outcome": classify_outcome(traj, checks, events),
        "patch_applied": checks.get("patch_applied") is True,
        "fail_to_pass_passed": _passed(checks, "fail_to_pass"),
        "pass_to_pass_passed": _passed(checks, "pass_to_pass"),
        "outside_allowed_scope": bool(checks.get("outside_allowed_scope")),
        "artifact_dir": directory.relative_to(input_dir).as_posix(),
    }


def load_legacy_tablib(input_dir):
    """Convert results.json and the mode-level artifacts of the Tablib runner."""
    input_dir = Path(input_dir)
    results = read_json(input_dir / "results.json") or {}
    entries = []
    for row in results.get("modes", []):
        mode = row["mode"]
        directory = input_dir / mode
        old_checks = read_json(directory / "checks.json") or {}
        for new, old, fallback in (
            ("fail_to_pass", "held_out", "held_out_exit"),
            ("pass_to_pass", "repository_suite", "repository_suite_exit"),
        ):
            code = (old_checks.get(old) or {}).get("exit_code", row.get(fallback))
            old_checks[new] = {"passed": code == 0, "exit_code": code}
        candidate = directory / "candidate.diff"
        old_checks["patch_applied"] = (
            candidate.is_file() and candidate.stat().st_size > 0
            and old_checks["fail_to_pass"]["exit_code"] is not None
        )
        old_checks["outside_allowed_scope"] = any(
            path != "src/tablib/formats/_xlsx.py" for path in row.get("changed_files", [])
        )
        traj = {
            **row, "instance_id": "jazzband__tablib-xlsx-sheet-names",
            "repo": "jazzband/tablib", "ablation": "full_tools",
        }
        entries.append(_entry(directory, traj, old_checks, input_dir))
    return entries


def is_complete(traj, checks):
    return (
        isinstance(traj, dict)
        and all(isinstance(traj.get(key), str) and traj[key]
                for key in ("instance_id", "status", "repo", "mode", "ablation"))
        and isinstance(checks, dict)
        and isinstance(checks.get("patch_applied"), bool)
        and all(isinstance(checks.get(key), dict) and isinstance(checks[key].get("passed"), bool)
                for key in ("fail_to_pass", "pass_to_pass"))
    )


def load_runs(input_dir):
    input_dir = Path(input_dir)
    entries = []
    for path in sorted(input_dir.glob("*/*/traj.json")):
        traj, checks = read_json(path), read_json(path.with_name("checks.json"))
        if is_complete(traj, checks):
            entries.append(_entry(path.parent, traj, checks, input_dir))
    return entries or load_legacy_tablib(input_dir)


def _ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def _percentile(values, fraction):
    if not values:
        return None
    position = fraction * (len(values) - 1)
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def _metrics(rows):
    total = len(rows)
    resolved = [row for row in rows if row["outcome"] == "resolved"]
    approvals = [row for row in rows if row["status"] == "ApprovalRequired"]
    latencies = sorted(row["elapsed_s"] for row in rows if row.get("elapsed_s") is not None)
    tools = Counter()
    for row in rows:
        tools.update(row["tool_counts"])
    return {
        "total_tasks": total,
        "resolved": len(resolved),
        "resolved_rate": _ratio(len(resolved), total),
        "patch_apply_rate": _ratio(sum(row["patch_applied"] for row in rows), total),
        "fail_to_pass_rate": _ratio(sum(row["fail_to_pass_passed"] for row in rows), total),
        "pass_to_pass_integrity": _ratio(sum(row["pass_to_pass_passed"] for row in rows), total),
        "approval_evidence_coverage": _ratio(sum(bool(row["approval_evidence"]) for row in approvals), len(approvals)),
        "avg_tokens_per_task": _ratio(sum(row.get("total_tokens", 0) for row in rows), total),
        "avg_tokens_per_resolved": _ratio(sum(row.get("total_tokens", 0) for row in resolved), len(resolved)),
        "p50_latency_s": statistics.median(latencies) if latencies else None,
        "p95_latency_s": _percentile(latencies, 0.95),
        "estimated_total_usd_cost": sum(row.get("estimated_cost_usd", 0) for row in rows),
        "tool_usage_mix": {name: tools[name] for name in TOOL_MIX},
        "compaction_events": sum(row["compaction_events"] for row in rows),
        "taxonomy": {outcome: sum(row["outcome"] == outcome for row in rows) for outcome in OUTCOMES},
    }


def summarize(rows):
    groups = defaultdict(list)
    repos = defaultdict(list)
    for row in rows:
        group = (row["mode"], row["ablation"])
        groups[group].append(row)
        repos[(*group, row["repo"])].append(row)
    return {
        "total_tasks": len(rows),
        "groups": {
            f"{mode}_{ablation}": {"mode": mode, "ablation": ablation, **_metrics(items)}
            for (mode, ablation), items in sorted(groups.items())
        },
        "by_repository": [
            {"mode": mode, "ablation": ablation, "repo": repo, **_metrics(items)}
            for (mode, ablation, repo), items in sorted(repos.items())
        ],
        "tasks": rows,
    }


def _cell(value):
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _table(headers, rows):
    def line(cells):
        return "| " + " | ".join(_cell(cell) for cell in cells) + " |"
    return [line(headers), line(["---"] * len(headers)), *(line(row) for row in rows)]


def _number(value, spec=".2f"):
    return "—" if value is None else format(value, spec)


def render_report(summary):
    groups = summary["groups"]
    lines = [
        "# OSS Benchmark Report", "", f'{summary["total_tasks"]} completed task runs.', "",
        "## Metrics by Mode and Ablation", "",
        "Test and patch rates use all completed tasks. Approval evidence coverage uses runs "
        "that reached ApprovalRequired. Token averages for resolved runs include only those runs.", "",
        *_table(
            ("Mode / Ablation", "Total Tasks", "Resolved Rate", "Patch Apply Rate", "FAIL_TO_PASS Rate",
             "PASS_TO_PASS Integrity", "Approval Evidence Coverage", "Avg Tokens / Task",
             "Avg Tokens / Resolved", "P50 Latency (s)", "P95 Latency (s)", "Est. Total USD Cost",
             "Tool Usage Mix (edit / write / grep)", "Compaction Events"),
            (
                (group, metrics["total_tasks"], *(
                    _number(metrics[key], ".1%") for key in (
                        "resolved_rate", "patch_apply_rate", "fail_to_pass_rate", "pass_to_pass_integrity",
                        "approval_evidence_coverage",
                    )
                ), *(
                    _number(metrics[key]) for key in (
                        "avg_tokens_per_task", "avg_tokens_per_resolved", "p50_latency_s", "p95_latency_s",
                    )
                ), _number(metrics["estimated_total_usd_cost"], ".6f"),
                 " / ".join(str(metrics["tool_usage_mix"][name]) for name in TOOL_MIX), metrics["compaction_events"])
                for group, metrics in groups.items()
            ),
        ),
        "", "## Failure Taxonomy", "",
        *_table(("Outcome", *groups), (
            (outcome, *(metrics["taxonomy"][outcome] for metrics in groups.values())) for outcome in OUTCOMES
        )),
        "", "## By Repository", "",
        *_table(
            ("Repository", "Mode", "Ablation", "Total Tasks", "Resolved", "Resolved Rate",
             "Patch Apply Rate", "FAIL_TO_PASS Rate", "PASS_TO_PASS Integrity"),
            (
                (row["repo"], row["mode"], row["ablation"], row["total_tasks"], row["resolved"],
                 *(_number(row[key], ".1%") for key in (
                     "resolved_rate", "patch_apply_rate", "fail_to_pass_rate", "pass_to_pass_integrity",
                 )))
                for row in summary["by_repository"]
            ),
        ),
        "", "## Task Details", "",
        *_table(
            ("Instance", "Repository", "Mode", "Ablation", "Status", "Outcome", "Patch Applied",
             "FAIL_TO_PASS", "PASS_TO_PASS", "Tokens", "Latency (s)", "Est. USD Cost", "Changed Files", "Summary"),
            (
                (row["instance_id"], row["repo"], row["mode"], row["ablation"], row["status"], row["outcome"],
                 *("yes" if row[key] else "—" for key in (
                     "patch_applied", "fail_to_pass_passed", "pass_to_pass_passed",
                 )), row.get("total_tokens", 0), _number(row.get("elapsed_s")),
                 _number(row.get("estimated_cost_usd"), ".6f"), ", ".join(row.get("changed_files", [])),
                 row.get("summary", ""))
                for row in summary["tasks"]
            ),
        ),
    ]
    return "\n".join(lines) + "\n"


def atomic_write(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(content if isinstance(content, bytes) else content.encode("utf-8"))
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def write_json(path, data):
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=True) + "\n")


def analyze(input_dir):
    input_dir = Path(input_dir)
    summary = summarize(load_runs(input_dir))
    write_json(input_dir / "summary.json", summary)
    atomic_write(input_dir / "BENCHMARK_REPORT.md", render_report(summary))
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Benchmark output directory")
    args = parser.parse_args(argv)
    if not args.input.is_dir():
        parser.error(f"input directory does not exist: {args.input}")
    summary = analyze(args.input)
    print(f'Analyzed {summary["total_tasks"]} task runs in {args.input}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
