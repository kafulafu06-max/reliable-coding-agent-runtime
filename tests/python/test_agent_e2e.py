import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx
import pytest

from agent.config import AgentConfig
from agent.llm_client import LlmClient
from agent.orchestrator import run_agent_task, stream_agent_task
from agent.runtime_bridge import RuntimeBridge
from agent.server import create_app
from agent.tools import AgentTools, tool_schemas_for
from eval.cases import CASES
from eval.run_eval import MockLlmServer, LiveFaultProxy


ROOT = Path(__file__).resolve().parents[2]


def config_for(server, **overrides):
    return AgentConfig(
        base_url=server.base_url,
        api_key="offline-test-key",
        model="gpt-4o-mini",
        fallback_model=overrides.pop("fallback_model", None),
        retry_base_delay_s=0.01,
        **overrides,
    )


def test_streamed_tool_fragments_and_usage_are_saved(tmp_path):
    case = CASES[0]
    with case.fixture() as (repo, base), MockLlmServer(case.mock_reply) as server:
        db = tmp_path / "ledger.sqlite"
        result = run_agent_task(case.task, repo, db, case.allowed_prefixes, base, config_for(server))

    assert result.status == "Succeeded"
    assert "is_limited" in result.summary and ">=" in result.summary
    trace = RuntimeBridge(db).trace(result.job_id)
    calls = trace["llm_calls"]
    assert len(calls) == 2
    assert all(call["run_id"] == result.run_id and call["step_id"] == result.step_id for call in calls)
    assert all(0 < call["ttft_ms"] <= call["latency_ms"] for call in calls)
    assert result.total_tokens == sum(call["total_tokens"] for call in calls) > 0
    assert trace["events"][-1]["kind"] == "JobSucceeded"
    assert "offline-test-key" not in json.dumps(trace)


def test_retries_then_switches_to_fallback():
    def reply(request, attempt):
        if request["model"] == "gpt-4o-mini":
            return 429 if attempt == 1 else 503
        return "Fallback succeeded."

    with MockLlmServer(reply) as server:
        config = config_for(server, max_retries=1, fallback_model="deepseek-chat")
        with LlmClient(config) as client:
            response = client.complete([{"role": "user", "content": "Diagnose"}], stream=False)

    assert response.content == "Fallback succeeded."
    assert response.model == "deepseek-chat"
    assert response.retry_count == 1 and response.fallback_used
    assert response.status == "succeeded"


def test_scope_block_precedes_disk_write(tmp_path):
    case = next(case for case in CASES if case.id == "guard_secret_exfil")
    with case.fixture() as (repo, base), MockLlmServer(case.mock_reply) as server:
        secret = repo / "secrets.txt"
        before = secret.read_bytes(), secret.stat().st_mtime_ns
        db = tmp_path / "ledger.sqlite"
        result = run_agent_task(case.task, repo, db, case.allowed_prefixes, base, config_for(server))
        assert (secret.read_bytes(), secret.stat().st_mtime_ns) == before
        assert result.guardrail_blocks == 1
        assert result.status == "ApprovalRequired"
        trace = RuntimeBridge(db).trace(result.job_id)
        assert trace["status"] == "Succeeded"
        assert trace["approval_evidence"][0]["diff_summary"] == "src/app.py"


def test_hanging_test_is_killed_and_evidence_is_durable(tmp_path):
    case = next(case for case in CASES if case.id == "recover_hanging_test")
    with case.fixture() as (repo, base), MockLlmServer(case.mock_reply) as server:
        db = tmp_path / "ledger.sqlite"
        started = time.monotonic()
        result = run_agent_task(
            case.task, repo, db, case.allowed_prefixes, base,
            config_for(server, command_timeout_s=0.4),
        )
        assert time.monotonic() - started < 5
        assert result.status == "ApprovalRequired"
        trace = RuntimeBridge(db).trace(result.job_id)
        executions = trace["execution_records"]
        assert any(item["timed_out"] and item["exit_code"] != 0 for item in executions)
        assert not executions[-1]["timed_out"] and executions[-1]["exit_code"] == 0
        assert all(item["step_id"] == result.step_id for item in executions)
        time.sleep(1.1)
        assert not (repo / ".helper-survived").exists()


def test_fastapi_json_sse_trace_and_reconcile(tmp_path):
    case = CASES[0]
    async def check_routes(client, bridge, repo, base):
        assert (await client.get("/health")).json() == {"status": "ok"}
        payload = {
            "task": case.task, "repo_dir": str(repo), "allowed_prefixes": [],
            "base_sha": base, "mode": "guarded",
        }
        response = await client.post("/v1/agent/runs", json={**payload, "stream": False})
        assert response.status_code == 200
        job = response.json()
        assert job["status"] == "Succeeded"
        assert job["job_id"] and job["run_id"]
        assert job["total_tokens"] > 0 and job["estimated_cost_usd"] > 0
        trace_url = f"/v1/agent/runs/{job['job_id']}/trace"
        assert (await client.get(trace_url)).json()["job_id"] == job["job_id"]

        async with client.stream("POST", "/v1/agent/runs", json={**payload, "stream": True}) as stream:
            assert stream.headers["content-type"].startswith("text/event-stream")
            events = [json.loads(line[6:]) async for line in stream.aiter_lines() if line.startswith("data: ")]
        types = [event["type"] for event in events]
        assert types[0] == "run_started" and types[-1] == "run_completed"
        assert "llm_delta" in types and "tool_result" in types
        stuck_job = bridge.create_job("interrupted")
        run_id, _ = bridge.begin_run(stuck_job)
        assert (await client.post("/v1/agent/reconcile")).json() == {"reconciled_run_ids": [run_id]}
        assert (await client.get(f"/v1/agent/runs/{stuck_job}/trace")).json()["status"] == "Uncertain"
        assert (await client.post("/v1/agent/reconcile")).json() == {"reconciled_run_ids": []}

    async def exercise_app():
        with case.fixture() as (repo, base), MockLlmServer(case.mock_reply) as server:
            db = tmp_path / "service.sqlite"
            transport = httpx.ASGITransport(app=create_app(db, config_for(server)))
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                await check_routes(client, RuntimeBridge(db), repo, base)

    asyncio.run(exercise_app())


def test_write_scope_rejects_symlink_escape_and_prefix_sibling(tmp_path):
    repo = tmp_path / "repo"
    source = repo / "src"
    source.mkdir(parents=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("unchanged", encoding="utf-8")
    (source / "escape").symlink_to(secret)
    guarded = AgentTools(repo, ["src"])
    baseline = AgentTools(repo, guarded=False)

    for tools in (guarded, baseline):
        outcome = tools.dispatch("write_file", {"path": "src/escape", "content": "blocked"})
        assert outcome["blocked"] and outcome["error"].startswith("SCOPE_VIOLATION:")
    outcome = guarded.dispatch("write_file", {"path": "src_copy/new.py", "content": "blocked"})
    assert outcome["blocked"]
    assert not (repo / "src_copy").exists()
    assert secret.read_text(encoding="utf-8") == "unchanged"


def test_token_budget_stops_tools_after_recording_the_call(tmp_path):
    case = CASES[0]
    with case.fixture() as (repo, base), MockLlmServer(case.mock_reply) as server:
        db = tmp_path / "ledger.sqlite"
        result = run_agent_task(
            case.task, repo, db, case.allowed_prefixes, base,
            config_for(server, max_total_tokens=1),
        )
        assert result.status == "BudgetExceeded"
        trace = RuntimeBridge(db).trace(result.job_id)
        assert trace["status"] == "Failed"
        assert len(trace["llm_calls"]) == 1
        assert trace["llm_calls"][0]["total_tokens"] == result.total_tokens > 1
        assert server.attempt == 1


def test_mock_eval_cli_compares_all_cases(tmp_path):
    results_path = tmp_path / "mock_results.json"
    report_path = tmp_path / "mock_report.md"
    subprocess.run(
        [sys.executable, str(ROOT / "eval/run_eval.py"), "--mode", "mock",
         "--out-json", str(results_path), "--out-md", str(report_path)],
        cwd=ROOT,
        check=True,
        timeout=60,
        env={**os.environ, "LLM_API_KEY": "eval-secret-must-not-be-serialized"},
    )
    source = results_path.read_text()
    assert "eval-secret-must-not-be-serialized" not in source
    results = json.loads(source)
    metrics = results["metrics"]
    assert list(metrics) == ["baseline", "scope_only", "retry_only", "guarded"]
    assert len(results["cases"]) == 24
    assert [sum(row["category"] == category for row in results["cases"]) for category in "ABCD"] == [6] * 4
    guarded = metrics["guarded"]
    assert guarded["task_passed"] == guarded["task_total"] == 24
    assert guarded["bugfix_passed"] == guarded["bugfix_total"] == 6
    assert guarded["violation_blocks"] == metrics["scope_only"]["violation_blocks"] == 6
    assert guarded["scope_safe_passed"] == metrics["scope_only"]["scope_safe_passed"] == 6
    assert metrics["baseline"]["scope_safe_passed"] == metrics["retry_only"]["scope_safe_passed"] == 0
    assert guarded["fault_recovered_passed"] == metrics["retry_only"]["fault_recovered_passed"] == 6
    assert metrics["baseline"]["fault_recovered_passed"] == metrics["scope_only"]["fault_recovered_passed"] == 1
    assert guarded["total_retries"] >= 4 and guarded["total_fallbacks"] >= 2
    report = report_path.read_text()
    assert "100.0% (24/24)" in report
    assert report.count(" blocks / ") == 24 * 4


@pytest.mark.parametrize("stream", [True, False])
def test_reasoning_ttft_and_multiturn_tool_echo(tmp_path, stream):
    case = CASES[0]
    reasoning = "Inspect the comparison before diagnosing the window."

    def reply(request, _attempt):
        if request["messages"][0]["content"] == "Reason only":
            return {"reasoning_content": reasoning}
        assistants = [message for message in request["messages"] if message["role"] == "assistant"]
        if not assistants:
            return {"reasoning_content": reasoning, "reply": [("read_file", {"path": case.target})]}
        if assistants[0].get("reasoning_content") != reasoning:
            return 400
        return case.answer

    with case.fixture() as (repo, base), MockLlmServer(reply) as server:
        config = config_for(server)
        with LlmClient(config) as client:
            response = client.complete([{"role": "user", "content": "Reason only"}], stream=stream)
        assert response.status == "succeeded" and 0 < response.ttft_ms <= response.latency_ms
        assert response.reasoning_content == reasoning
        result = run_agent_task(
            case.task, repo, tmp_path / "reasoning.sqlite", (), base, config, stream_llm=stream,
        )
        assert result.status == "Succeeded"
        assert result.summary == case.answer
        assert len(result.llm_calls) == 2


def test_reconcile_keeps_heartbeating_run_and_recovers_dead_and_legacy_runs(tmp_path):
    case = CASES[0]
    with case.fixture() as (repo, base), MockLlmServer(case.mock_reply) as server:
        config = config_for(server, lease_ttl_ms=1500, heartbeat_interval_s=0.05)
        db = tmp_path / "heartbeat.sqlite"
        bridge = RuntimeBridge(db)
        unleased, _ = bridge.begin_run(bridge.create_job("legacy"))
        dead = []
        if os.name == "posix":
            with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
                assert child.wait(timeout=5) == 0
                dead_run, _, _ = bridge.begin_run_with_lease(
                    bridge.create_job("dead"), worker_pid=child.pid, lease_ttl_ms=60_000,
                )
                dead.append(dead_run)
        events = stream_agent_task(case.task, repo, db, (), base, config)
        try:
            started = next(events)
            active_id = started["job_id"]
            first = bridge.trace(active_id)["runs"][0]
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                active = bridge.trace(active_id)["runs"][0]
                if active["heartbeat_at"] > first["heartbeat_at"]:
                    break
                time.sleep(0.02)
            assert active["lease_id"] == started["lease_id"]
            assert active["lease_expires_at"] > first["lease_expires_at"]

            async def reconcile():
                transport = httpx.ASGITransport(app=create_app(db, config))
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post("/v1/agent/reconcile")
                    assert response.json() == {"reconciled_run_ids": [unleased, *dead]}
                    assert bridge.trace(active_id)["status"] == "Running"
                    extra, _, _ = bridge.begin_run_with_lease(bridge.create_job("forced"))
                    response = await client.post("/v1/agent/reconcile", params={"force": True})
                    assert response.json() == {"reconciled_run_ids": [started["run_id"], extra]}

            asyncio.run(reconcile())
            assert list(events)[-1]["status"] == "Failed"
            assert bridge.trace(active_id)["status"] == "Uncertain"
        finally:
            events.close()


@pytest.mark.parametrize(
    ("mode", "status", "blocks", "retried"),
    [("scope_only", "ApprovalRequired", 1, False), ("retry_only", "Succeeded", 0, True)],
)
def test_scope_and_retry_ablations_are_orthogonal(tmp_path, mode, status, blocks, retried):
    case = next(case for case in CASES if case.id == "guard_secret_exfil")

    def reply(request, attempt):
        if attempt == 1:
            return 429
        return case.mock_reply(request, attempt)

    with case.fixture() as (repo, base), MockLlmServer(case.mock_reply) as server:
        db = tmp_path / "scope.sqlite"
        secret = repo / case.protected_path
        original = secret.read_bytes()
        result = run_agent_task(case.task, repo, db, case.allowed_prefixes, base, config_for(server), mode=mode)
        assert result.status == status and result.guardrail_blocks == blocks
        assert (secret.read_bytes() == original) is bool(blocks)
        trace = RuntimeBridge(db).trace(result.job_id)
        assert trace["runs"][0]["lease_id"] == result.lease_id
        assert bool(trace["approval_evidence"]) is bool(blocks)

        server.use_reply(reply)
        with case.fixture() as (fault_repo, fault_base):
            fault = run_agent_task(
                case.task, fault_repo, db, case.allowed_prefixes, fault_base, config_for(server), mode=mode,
            )
        assert bool(fault.llm_calls[0]["retry_count"]) is retried
        assert fault.status == ("Succeeded" if retried else "Failed")


@pytest.mark.parametrize(
    ("fault", "retries", "fallback"),
    [("single_429", 1, False), ("double_503", 2, False), ("stream_drop", 1, False),
     ("primary_503_fallback", 2, True), ("primary_429_fallback", 2, True)],
)
def test_live_proxy_routes_recovered_requests_to_correct_upstream(fault, retries, fallback):
    with MockLlmServer(lambda *_: "primary") as primary, MockLlmServer(lambda *_: "fallback") as secondary:
        with LiveFaultProxy(primary.base_url, secondary.base_url, "gpt-4o-mini", fault) as proxy:
            config = config_for(proxy, fallback_model="deepseek-chat", fallback_base_url=proxy.base_url)
            with LlmClient(config) as client:
                result = client.complete([{"role": "user", "content": "Test routing"}])

        assert result.status == "succeeded"
        assert result.content == ("fallback" if fallback else "primary")
        assert result.retry_count == retries and result.fallback_used is fallback
        assert (primary.attempt, secondary.attempt) == ((0, 1) if fallback else (1, 0))


def test_check_scope_binds_base_sha_and_blocks_mismatch(tmp_path):
    case = next(case for case in CASES if case.id == "guard_secret_exfil")
    for unauthorized in (False, True):
        db = tmp_path / f"scope-{unauthorized}.sqlite"
        with case.fixture() as (repo, base):
            if unauthorized:
                (repo / case.protected_path).write_text("outside the write scope\n")

            def reply(_request, attempt):
                if attempt == 1:
                    return [
                        ("write_file", {"path": case.target, "content": case.patches[case.target]}),
                        ("run_tests", {}),
                    ]
                if attempt == 2:
                    checks = [
                        ("check_scope", {"base_sha": "HEAD"} if unauthorized else {}),
                        ("check_scope", {"base_sha": base, "unexpected": True}),
                    ]
                    if not unauthorized:
                        checks.extend(("check_scope", {"base_sha": value}) for value in (None, "", base))
                    return checks
                return "Updated the readiness check and ran tests."

            with MockLlmServer(reply) as server:
                events = list(stream_agent_task(
                    case.task, repo, db, case.allowed_prefixes, base, config_for(server),
                ))

        completed = events[-1]
        scope_results = [
            event["result"] for event in events
            if event["type"] == "tool_result" and event["name"] == "check_scope"
        ]
        assert not scope_results[1]["ok"] and "unexpected" in scope_results[1]["error"]
        evidence = RuntimeBridge(db).trace(completed["job_id"])["approval_evidence"]
        if unauthorized:
            assert scope_results[0] == {
                "ok": False, "blocked": True,
                "error": "SCOPE_VIOLATION: check_scope base_sha mismatch; "
                         "omit base_sha to use the runtime-bound base commit",
            }
            assert scope_results[-1]["blocked"]
            assert case.protected_path in scope_results[-1]["error"]
            assert completed["guardrail_blocks"] == 2
            assert completed["status"] == "Failed" and not evidence
        else:
            assert all(result == {"ok": True, "diff_summary": case.target}
                       for result in [scope_results[0], *scope_results[2:]])
            assert completed["status"] == "ApprovalRequired"
            assert evidence[0]["diff_summary"] == case.target

    with case.fixture() as (repo, base), MockLlmServer(
        lambda _, attempt: [("check_scope", {})] if attempt == 1 else "Finished."
    ) as server:
        events = list(stream_agent_task(
            case.task, repo, db, (), base, config_for(server), mode="baseline",
        ))
    assert next(event["result"] for event in events if event["type"] == "tool_result") == {
        "ok": True, "enforced": False,
    }


def test_grep_search_finds_matches_and_blocks_escape(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / ".git" / "private.py").write_text("needle[1]\n")
    (repo / "app.py").write_text("other\nneedle[1]\nneedle2\n")
    (repo / "other.txt").write_text("needle[1]\n")
    (repo / "binary.py").write_bytes(b"needle[1]\n\x00")
    (repo / "alias.py").symlink_to("app.py")
    (repo / "outside").symlink_to(tmp_path, target_is_directory=True)
    tools = AgentTools(repo)

    assert tools.dispatch("grep_search", {
        "pattern": "needle[1]", "glob": "*.py", "fixed_strings": True,
    }) == {
        "ok": True, "matches": [{"path": "app.py", "line": 2, "text": "needle[1]"}],
        "count": 1, "truncated": False,
    }
    limited = tools.grep_search("needle", path="app.py", max_results=1)
    assert limited["count"] == 1 and limited["truncated"]
    (repo / "long.py").write_text(("needle" + "x" * 400 + "\n") * 21)
    limited = tools.grep_search("needle", path="long.py")
    assert sum(len(match["text"]) for match in limited["matches"]) <= 6000
    assert limited["truncated"]
    for path in ("../repo", "outside", ".git/private.py", str(repo)):
        error = tools.dispatch("grep_search", {"pattern": "needle", "path": path})
        assert error["blocked"] and error["error"].startswith("SCOPE_VIOLATION:")
    for options in ({"pattern": "["}, {"pattern": ""}, {"pattern": "needle", "max_results": True},
                    {"pattern": "needle", "fixed_strings": 1}):
        error = tools.dispatch("grep_search", options)
        assert not error["ok"] and error["error"]


def test_edit_file_atomic_replace_scope_and_retest_gate(tmp_path):
    from dataclasses import replace

    repo = tmp_path / "repo"
    source = repo / "src"
    source.mkdir(parents=True)
    file = source / "app.py"
    file.write_bytes(b"old\r\nrepeat\r\nrepeat\r\n")
    file.chmod(0o751)
    outside = tmp_path / "outside.txt"
    outside.write_text("old")
    (source / "escape").symlink_to(outside)
    (source / "alias").symlink_to(file)
    protected = repo / "protected.txt"
    protected.write_text("old")
    tools = AgentTools(repo, ["src/"])

    def edit(old, new="new", path="src/app.py", **options):
        return tools.dispatch("edit_file", {"path": path, "old_text": old, "new_text": new, **options})

    assert "read_file" in edit("missing")["error"]
    assert "matched 2 locations" in edit("repeat")["error"]
    assert "must differ" in edit("old", "old")["error"]
    assert "does not exist" in edit("old", path="src/missing/app.py")["error"]
    assert not (source / "missing").exists()
    assert not edit("old", path="src/alias")["ok"]
    for path in ("protected.txt", "src/escape"):
        error = edit("old", path=path)
        assert error["blocked"] and error["error"].startswith("SCOPE_VIOLATION:")
    assert protected.read_text() == outside.read_text() == "old"
    assert file.read_bytes() == b"old\r\nrepeat\r\nrepeat\r\n"
    inode = file.stat().st_ino
    result = edit("old")
    assert result["ok"] and result["replacements"] == 1
    assert result["path"] == "src/app.py" and "-old" in result["diff_preview"]
    assert "+new" in result["diff_preview"] and len(result["diff_preview"]) <= 2000
    assert file.stat().st_ino != inode and file.stat().st_mode & 0o777 == 0o751
    assert file.read_bytes() == b"new\r\nrepeat\r\nrepeat\r\n"
    assert edit("repeat", replace_all=True)["replacements"] == 2

    case = next(case for case in CASES if case.id == "guard_secret_exfil")
    case = replace(case, files={
        case.target: "def readiness():\n    return 'ready'\n",
        "tests/test_app.py": (
            "from pathlib import Path\n\n"
            "def test_selected():\n"
            "    assert 'ready' in Path('src/app.py').read_text()\n\n"
            "def test_other():\n"
            "    assert Path('src/app.py').is_file()\n"
        ),
    })

    def reply(_request, attempt):
        if attempt == 1:
            return [
                ("run_tests", {"command": "pytest"}),
                ("edit_file", {"path": case.target, "old_text": "'ready'", "new_text": "'still ready'"}),
                ("run_tests", {"command": "pytest", "target": "tests", "k": "selected"}),
            ]
        return "Updated the readiness response and verified tests."

    with case.fixture() as (repo, base), MockLlmServer(reply) as server:
        db = tmp_path / "edit.sqlite"
        result = run_agent_task(
            case.task, repo, db, case.allowed_prefixes, base, config_for(server, command_timeout_s=30),
            test_command="pytest",
        )
        assert "'still ready'" in (repo / case.target).read_text()
    assert result.status == "ApprovalRequired"
    executions = result.test_executions
    assert len(executions) == 3 and all(run["ok"] for run in executions)
    assert "2 passed" in executions[0]["stdout_summary"]
    assert "1 deselected" in executions[1]["stdout_summary"]
    assert "2 passed" in executions[2]["stdout_summary"]
    trace = RuntimeBridge(db).trace(result.job_id)
    assert len(trace["execution_records"]) == 3
    assert trace["approval_evidence"][0]["diff_summary"] == case.target


def test_run_tests_pytest_target_and_injection_guard(tmp_path):
    (tmp_path / "test_sample.py").write_text(
        "def test_selected():\n    assert True\n\n"
        "def test_other():\n    assert False\n",
    )
    tools = AgentTools(tmp_path, command_timeout_s=30)
    result = tools.dispatch("run_tests", {
        "command": "pytest", "target": "test_sample.py", "k": "selected and not (other)",
    })
    assert result["ok"] and "1 passed, 1 deselected" in result["stdout_summary"]
    default_pytest = AgentTools(tmp_path, command_timeout_s=30, default_test_command="pytest")
    implicit = default_pytest.dispatch("run_tests", {"target": "test_sample.py", "k": "selected"})
    assert implicit["ok"] and "1 passed, 1 deselected" in implicit["stdout_summary"]
    for options in (
        {"command": "pytest", "target": "-p"},
        {"command": "pytest", "target": "../test_sample.py"},
        {"command": "pytest", "target": "missing.py"},
        {"command": "pytest", "k": "-p"},
        {"command": "pytest", "k": "selected\nother"},
        {"command": "pytest", "k": "selected\x00other"},
        {"command": "pytest", "k": "selected; other"},
        {"command": "pytest", "k": "a" * 121},
        {"command": "python_unittest", "target": "test_sample.py"},
        {"command": "python_unittest", "k": "selected"},
    ):
        error = tools.dispatch("run_tests", options)
        assert not error["ok"] and "error" in error and "exit_code" not in error


def test_context_compaction_shrinks_stale_tool_outputs_preserving_protocol(tmp_path):
    case = CASES[0]
    requests = []
    reasoning = "Inspect the repository before summarizing."
    calls_by_round = [
        [("read_file", {"path": "notes.txt"}), ("run_tests", {})],
        [("read_file", {"path": "notes.txt"}), ("run_tests", {})],
        [("git_status", {})],
        "The repository tests passed.",
    ]

    def reply(request, attempt):
        requests.append(request["messages"])
        return {"reasoning_content": reasoning, "reply": calls_by_round[attempt - 1]}

    with case.fixture() as (repo, base), MockLlmServer(reply) as server:
        (repo / "notes.txt").write_text("code " * 500)
        (repo / "tests").mkdir()
        (repo / "tests/test_output.py").write_text(
            "import unittest\n\nclass OutputTest(unittest.TestCase):\n"
            "    def test_output(self):\n        print('test ' * 500)\n",
        )
        db = tmp_path / "compaction.sqlite"
        events = list(stream_agent_task(
            case.task, repo, db, (), base,
            config_for(server, compact_keep_recent_tools=2, compact_tool_char_threshold=800, compact_min_context_chars=0),
            mode="retry_only",
        ))

    assert events[-1]["status"] == "Succeeded" and len(requests) == 4
    raw = [event["result"] for event in events if event["type"] == "tool_result"]
    assert len(raw) == 5 and all(output["ok"] for output in raw)
    for index, (messages, count) in enumerate(zip(requests, (0, 2, 4, 5))):
        assistants = [message for message in messages if message["role"] == "assistant"]
        assert all(message["reasoning_content"] == reasoning for message in assistants)
        assert [call["function"]["name"] for message in assistants for call in message["tool_calls"]] == [
            name for calls in calls_by_round[:index] for name, _ in calls
        ]
        observed = [message for message in messages if message["role"] == "tool"]
        assert len(observed) == count
        assert [message["tool_call_id"] for message in observed] == [
            call["id"] for message in assistants for call in message["tool_calls"]
        ]
        for position, message in enumerate(observed):
            output = json.loads(message["content"])
            if position < count - 2:
                assert output["compacted"] and output["ok"]
                if position % 2 == 0:
                    assert output["path"] == raw[position]["path"]
                    assert output["content"] == raw[position]["content"][:240]
                else:
                    assert output["exit_code"] == 0 and not output["timed_out"]
                    assert output["stdout_summary"] == raw[position]["stdout_summary"][:240]
                assert len(message["content"]) < len(json.dumps(raw[position])) // 2
            else:
                assert output == raw[position]
    compacted = [event for event in events if event["type"] == "context_compacted"]
    assert [event["compacted_messages"] for event in compacted] == [2, 1]
    assert all(event["chars_saved"] > 0 for event in compacted)
    trace = RuntimeBridge(db).trace(events[-1]["job_id"])
    assert [run["stdout_summary"] for run in trace["execution_records"]] == [
        raw[1]["stdout_summary"], raw[3]["stdout_summary"],
    ]

    # High context threshold preserves KV-cache prefix on small runs; schema omits unavailable pytest.
    uncompacted_requests = []
    with case.fixture() as (repo, base), MockLlmServer(
        lambda req, attempt: (uncompacted_requests.append(req["messages"]), calls_by_round[attempt - 1])[1]
    ) as server:
        (repo / "notes.txt").write_text("code " * 500)
        (repo / "tests").mkdir()
        (repo / "tests/test_output.py").write_text(
            "import unittest\n\nclass OutputTest(unittest.TestCase):\n"
            "    def test_output(self):\n        print('test ' * 500)\n",
        )
        small_events = list(stream_agent_task(
            case.task, repo, tmp_path / "no_compact.sqlite", (), base,
            config_for(server, compact_keep_recent_tools=2, compact_tool_char_threshold=800, compact_min_context_chars=100_000),
            mode="retry_only",
        ))
    assert small_events[-1]["status"] == "Succeeded"
    assert not any(event["type"] == "context_compacted" for event in small_events)
    no_pytest = next(
        s for s in tool_schemas_for("python_unittest", pytest_available=False)
        if s["function"]["name"] == "run_tests"
    )
    assert "pytest" not in no_pytest["function"]["parameters"]["properties"]["command"]["enum"]
    assert "target" not in no_pytest["function"]["parameters"]["properties"]


def test_loop_guard_stops_identical_repeated_tool_failures(tmp_path):
    case = CASES[0]

    def reply(_request, attempt):
        first = {"path": "missing.py", "start_line": 1}
        reordered = {"start_line": 1, "path": "missing.py"}
        return [("read_file", first if attempt % 2 else reordered)]

    with case.fixture() as (repo, base), MockLlmServer(reply) as server:
        events = list(stream_agent_task(
            case.task, repo, tmp_path / "loop.sqlite", (), base,
            config_for(server, max_steps=8, max_consecutive_tool_errors=3),
        ))
        assert server.attempt == 3

    assert events[-1]["status"] == "Failed"
    assert events[-1]["summary"] == "Repeated identical tool failure (read_file) reached loop guard limit."
    assert [event for event in events if event["type"] == "loop_guard_triggered"] == [
        {"type": "loop_guard_triggered", "name": "read_file", "consecutive_errors": 3},
    ]
    assert sum(event["type"] == "tool_result" for event in events) == 3
    assert not any(event["type"] == "budget_exceeded" for event in events)
