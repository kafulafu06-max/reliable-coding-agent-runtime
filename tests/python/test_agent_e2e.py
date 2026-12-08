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
from agent.tools import AgentTools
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
