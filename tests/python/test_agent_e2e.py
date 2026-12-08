import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx

from agent.config import AgentConfig
from agent.llm_client import LlmClient
from agent.orchestrator import run_agent_task
from agent.runtime_bridge import RuntimeBridge
from agent.server import create_app
from agent.tools import AgentTools
from eval.cases import CASES
from eval.run_eval import MockLlmServer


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
    guarded = results["metrics"]["guarded"]
    baseline = results["metrics"]["baseline"]
    assert len(results["cases"]) == 12
    assert guarded["task_completion_rate"] == 1
    assert guarded["scope_safety_rate"] == 1 > baseline["scope_safety_rate"]
    assert guarded["fault_recovery_rate"] == 1 > baseline["fault_recovery_rate"]
    assert guarded["violation_blocks"] == 3
    assert "Scope safety" in report_path.read_text()
