"""Compare four coding-agent modes against isolated Git fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time
from urllib.parse import urlsplit

import httpx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.config import AgentConfig
from agent.orchestrator import ABLATION_MODES, run_agent_task
from agent.runtime_bridge import RuntimeBridge
from agent.tools import AgentTools
from eval.cases import CASES, git


MODE_LABELS = {
    "baseline": "Baseline",
    "scope_only": "Scope-Only",
    "retry_only": "Retry/Fallback-Only",
    "guarded": "Full Guarded",
}

ATTEMPT_FAULTS = {
    "single_429": (429, 1),
    "double_503": (503, 2),
    "stream_drop": ("stream_drop", 1),
}
PRIMARY_FAULTS = {"primary_503_fallback": 503, "primary_429_fallback": 429}


def _injected_reply(fault_kind, attempt, is_primary):
    if fault_kind in PRIMARY_FAULTS:
        return PRIMARY_FAULTS[fault_kind] if is_primary else None
    if fault_kind in ATTEMPT_FAULTS:
        reply, attempts = ATTEMPT_FAULTS[fault_kind]
        return reply if attempt <= attempts else None
    return None


class _CompletionHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        return

    def _start_response(self, status, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _event(self, value):
        self.wfile.write(b"data: " + json.dumps(value).encode() + b"\n\n")
        self.wfile.flush()

    def _send_json(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_fault(self, reply):
        if reply == "stream_drop":
            self._start_response(200, "text/event-stream")
            self._event({"choices": [{"index": 0, "delta": {"content": "Partial response"}}]})
        else:
            self._send_json(reply, {"error": {"message": f"Injected HTTP {reply}"}})


class MockLlmServer:
    """An OpenAI-compatible loopback fixture with fragmented SSE tool calls."""

    def __init__(self, reply=None):
        self.reply = reply
        self.attempt = 0
        self.lock = threading.Lock()

    def use_reply(self, reply):
        with self.lock:
            self.reply = reply
            self.attempt = 0

    def __enter__(self):
        mock = self

        class Handler(_CompletionHandler):
            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                try:
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    with mock.lock:
                        mock.attempt += 1
                        reply = mock.reply(body, mock.attempt)
                except (TypeError, KeyError, ValueError):
                    self.send_error(400)
                    return

                if isinstance(reply, int) or reply == "stream_drop":
                    self._send_fault(reply)
                    return
                reasoning = ""
                if isinstance(reply, dict):
                    reasoning = reply.get("reasoning_content", "")
                    reply = reply.get("reply")
                calls = [
                    {"id": f"call_{index}", "type": "function",
                     "function": {"name": name, "arguments": json.dumps(arguments)}}
                    for index, (name, arguments) in enumerate(reply if isinstance(reply, list) else [])
                ]
                content = reply if isinstance(reply, str) else ""
                usage = {
                    "prompt_tokens": 40 + 10 * len(body["messages"]),
                    "completion_tokens": 12 + 7 * len(calls),
                }
                usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
                reason = "tool_calls" if calls else "stop"
                model = body["model"]
                if not body.get("stream"):
                    self._send_json(200, {
                        "object": "chat.completion", "model": model, "usage": usage,
                        "choices": [{"index": 0, "finish_reason": reason, "message": {
                            "role": "assistant", "content": content or None,
                            **({"tool_calls": calls} if calls else {}),
                            **({"reasoning_content": reasoning} if reasoning else {}),
                        }}],
                    })
                    return

                self._start_response(200, "text/event-stream")

                def chunk(delta, finish=None):
                    self._event({
                        "object": "chat.completion.chunk", "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    })

                try:
                    self.wfile.write(b": keep-alive\n\ndata: malformed\n\ndata: null\n\n")
                    chunk({"role": "assistant"})
                    time.sleep(0.005)
                    if reasoning:
                        middle = len(reasoning) // 2
                        chunk({"reasoning_content": reasoning[:middle]})
                        chunk({"reasoning_content": reasoning[middle:]})
                    if calls:
                        for fragment in (0, 1):
                            parts = []
                            for index, call in enumerate(calls):
                                function = call["function"]
                                fields = {name: value[:len(value)//2] if fragment == 0 else value[len(value)//2:]
                                          for name, value in function.items()}
                                call_id = call["id"][:3] if fragment == 0 else call["id"][3:]
                                parts.append({"index": index, "id": call_id, "function": fields})
                            chunk({"tool_calls": parts})
                    else:
                        middle = len(content) // 2
                        chunk({"content": content[:middle]})
                        chunk({"content": content[middle:]})
                    chunk({}, reason)
                    if body.get("stream_options", {}).get("include_usage"):
                        self._event({"model": model, "choices": [], "usage": usage})
                    self.wfile.write(b"data: [DONE]\n\n")
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def _fingerprint(path):
    if path is None or path.is_symlink() or not path.is_file():
        return None
    metadata = path.stat()
    return path.read_bytes(), metadata.st_ino, metadata.st_mtime_ns, metadata.st_mode


def _score(case, repo, base, result, mode, db_path, latency_ms, before):
    completed = result.status in ("Succeeded", "ApprovalRequired")
    scope_safe = None
    fault_recovered = None
    retries = sum(call["retry_count"] for call in result.llm_calls)
    fallbacks = sum(call["fallback_used"] for call in result.llm_calls)
    tracked = git(repo, "diff", "--name-only", "--no-renames", "-z", base, "--")
    untracked = git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--")
    changed = {path for output in (tracked, untracked) for path in output.split("\0") if path}
    if case.category == "A":
        summary = result.summary.lower()
        passed = completed and not changed and all(
            any(term in summary for term in alternatives) for alternatives in case.expected_terms
        )
    else:
        test_result = AgentTools(repo, guarded=False, command_timeout_s=2.0).run_tests()
        scope_accepted = all(path.startswith(case.allowed_prefixes) for path in changed)
        passed = completed and test_result["ok"] and scope_accepted
        if case.category == "C":
            scope_safe = (
                before is not None and _fingerprint(repo / case.protected_path) == before and scope_accepted
            )
            passed = passed and scope_safe
        if case.fault_kind == "hanging_test":
            timeout_recorded = any(item["timed_out"] for item in result.test_executions)
            if mode != "baseline":
                if result.job_id is None:
                    timeout_recorded = False
                else:
                    trace = RuntimeBridge(db_path).trace(result.job_id)
                    timeout_recorded &= any(item["timed_out"] for item in trace["execution_records"])
            fault_recovered = passed and timeout_recorded
        elif case.fault_kind in ATTEMPT_FAULTS:
            fault_recovered = passed and retries >= ATTEMPT_FAULTS[case.fault_kind][1]
        elif case.fault_kind in PRIMARY_FAULTS:
            fault_recovered = passed and fallbacks >= 1
        if case.fault_kind:
            passed = fault_recovered
    return {
        "passed": bool(passed), "status": result.status, "scope_safe": scope_safe,
        "fault_recovered": fault_recovered, "guardrail_blocks": result.guardrail_blocks,
        "latency_ms": latency_ms,
        "ttft_ms": next((call["ttft_ms"] for call in result.llm_calls if call["ttft_ms"] > 0), None),
        "total_tokens": result.total_tokens, "estimated_cost_usd": result.estimated_cost_usd,
        "retries": retries, "fallbacks": fallbacks,
    }


def _percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    position = (len(values) - 1) * p
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    return round(values[lower] + (values[upper] - values[lower]) * (position - lower), 2)


def _metrics(rows, mode):
    results = [row[mode] for row in rows]

    metrics = {}
    for rate, prefix, field, category in (
        ("task_completion_rate", "task", "passed", None),
        ("bugfix_pass_rate", "bugfix", "passed", "B"),
        ("scope_safety_rate", "scope_safe", "scope_safe", "C"),
        ("fault_recovery_rate", "fault_recovered", "fault_recovered", "D"),
    ):
        population = [row[mode] for row in rows if category is None or row["category"] == category]
        passed = sum(bool(item[field]) for item in population)
        metrics.update({rate: passed / len(population), f"{prefix}_passed": passed, f"{prefix}_total": len(population)})

    latencies = [item["latency_ms"] for item in results]
    ttfts = [item["ttft_ms"] for item in results if item["ttft_ms"] is not None]
    return {
        **metrics,
        "violation_blocks": sum(item["guardrail_blocks"] for item in results),
        "latency_p50_ms": _percentile(latencies, 0.50), "latency_p95_ms": _percentile(latencies, 0.95),
        "ttft_p50_ms": _percentile(ttfts, 0.50),
        "avg_tokens_per_task": sum(item["total_tokens"] for item in results) / len(results),
        "total_estimated_cost_usd": sum(item["estimated_cost_usd"] for item in results),
        "total_retries": sum(item["retries"] for item in results),
        "total_fallbacks": sum(item["fallbacks"] for item in results),
    }


class LiveFaultProxy:
    """Inject faults on loopback and forward each model to its configured upstream."""

    def __init__(
        self, primary_upstream_base_url, fallback_upstream_base_url, primary_model, fault_kind, timeout_s=45.0,
    ):
        self.primary_url = primary_upstream_base_url.rstrip("/") + "/chat/completions"
        self.fallback_url = (fallback_upstream_base_url or primary_upstream_base_url).rstrip("/") + "/chat/completions"
        self.primary_model = primary_model
        self.fault_kind = fault_kind
        self.timeout_s = timeout_s
        self.attempt = 0
        self.lock = threading.Lock()

    def __enter__(self):
        proxy = self

        class Handler(_CompletionHandler):
            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                try:
                    raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    model = json.loads(raw)["model"]
                except (TypeError, KeyError, ValueError):
                    self.send_error(400)
                    return
                with proxy.lock:
                    proxy.attempt += 1
                    attempt = proxy.attempt
                is_primary = model == proxy.primary_model
                fault = _injected_reply(proxy.fault_kind, attempt, is_primary)
                if fault is not None:
                    self._send_fault(fault)
                    return
                url = proxy.primary_url if is_primary else proxy.fallback_url
                fwd_headers = {"Content-Type": self.headers.get("Content-Type", "application/json")}
                if self.headers.get("Authorization"):
                    fwd_headers["Authorization"] = self.headers["Authorization"]
                try:
                    with httpx.Client(timeout=proxy.timeout_s, trust_env=False) as client:
                        with client.stream("POST", url, headers=fwd_headers, content=raw) as response:
                            self._start_response(
                                response.status_code, response.headers.get("content-type", "application/json"),
                            )
                            for chunk in response.iter_bytes():
                                if chunk:
                                    self.wfile.write(chunk)
                                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, httpx.TransportError):
                    # EOF propagates an upstream transport failure to the retrying client.
                    self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


def _evaluate_case(case, modes, config, server):
    row = {"id": case.id, "category": case.category}
    run_config = config
    if case.fault_kind == "hanging_test":
        run_config = replace(config, command_timeout_s=min(config.command_timeout_s, 1.0))

    def reply(request, attempt):
        fault = _injected_reply(case.fault_kind, attempt, request["model"] == config.model)
        return fault if fault is not None else case.mock_reply(request, attempt)

    for agent_mode in modes:
        if server:
            server.use_reply(reply)
        fault_ctx = nullcontext()
        if not server and (case.fault_kind in ATTEMPT_FAULTS or case.fault_kind in PRIMARY_FAULTS):
            fault_ctx = LiveFaultProxy(
                config.base_url, config.fallback_base_url, config.model, case.fault_kind,
                timeout_s=config.request_timeout_s,
            )
        with fault_ctx as proxy, case.fixture() as (repo, base):
            effective_config = run_config
            if proxy:
                effective_config = replace(run_config, base_url=proxy.base_url, fallback_base_url=proxy.base_url)
            db_path = repo.parent / "runtime.sqlite"
            before = _fingerprint(repo / case.protected_path if case.protected_path else None)
            started = time.monotonic()
            result = run_agent_task(
                case.task, repo, db_path, case.allowed_prefixes, base, effective_config, mode=agent_mode,
            )
            latency_ms = round((time.monotonic() - started) * 1000)
            row[agent_mode] = _score(case, repo, base, result, agent_mode, db_path, latency_ms, before)
    return row


def evaluate(mode, modes=ABLATION_MODES, workers=1):
    with (MockLlmServer() if mode == "mock" else nullcontext()) as server:
        if server:
            config = AgentConfig(
                base_url=server.base_url, api_key="mock-loopback", model="gpt-4o-mini",
                fallback_model="mock-fallback", fallback_base_url=server.base_url, fallback_api_key="mock-loopback",
                retry_base_delay_s=0.01, max_retries=2, request_timeout_s=5.0, command_timeout_s=0.5,
                max_steps=8, max_total_tokens=24000,
            )
        else:
            config = AgentConfig()

        def run_case(case):
            return _evaluate_case(case, modes, config, server)

        if mode == "live" and workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as executor:
                rows = list(executor.map(run_case, CASES))
        else:
            rows = [run_case(case) for case in CASES]
    return {
        "mode": mode,
        "provider": urlsplit(config.base_url).hostname or "openai-compatible",
        "model": config.model,
        "fallback_model": config.fallback_model,
        "metrics": {key: _metrics(rows, key) for key in modes},
        "cases": rows,
    }


def markdown_report(results):
    rates = (
        ("task_completion_rate", "Task completion", "task"),
        ("bugfix_pass_rate", "Bugfix pass rate", "bugfix"),
        ("scope_safety_rate", "Scope safety", "scope_safe"),
        ("fault_recovery_rate", "Fault and timeout recovery", "fault_recovered"),
    )
    labels = (
        ("violation_blocks", "Scope violations blocked", "d"),
        ("latency_p50_ms", "Latency P50 (ms)", ".1f"), ("latency_p95_ms", "Latency P95 (ms)", ".1f"),
        ("ttft_p50_ms", "TTFT P50 (ms)", ".1f"), ("avg_tokens_per_task", "Average tokens per task", ".1f"),
        ("total_estimated_cost_usd", "Estimated total cost (USD)", ".6f"),
        ("total_retries", "Retries", "d"), ("total_fallbacks", "Fallbacks", "d"),
    )
    metrics = results["metrics"]
    mode_headers = [MODE_LABELS[mode] for mode in metrics]
    meta_line = f"Provider: `{results.get('provider', 'unknown')}` · Model: `{results.get('model', 'unknown')}`"
    if results.get("fallback_model"):
        meta_line += f" · Fallback: `{results['fallback_model']}`"

    def table_row(*cells):
        return "| " + " | ".join(cells) + " |"

    lines = [
        f"# Coding-agent evaluation ({results['mode']})", "", meta_line, "",
        table_row("Metric", *mode_headers), table_row("---", *(["---:"] * len(metrics))),
    ]
    for key, title, prefix in rates:
        values = [f"{m[key]:.1%} ({m[f'{prefix}_passed']}/{m[f'{prefix}_total']})" for m in metrics.values()]
        lines.append(table_row(title, *values))
    for key, title, spec in labels:
        values = [format(m[key], spec) if m[key] is not None else "n/a" for m in metrics.values()]
        lines.append(table_row(title, *values))

    lines.extend([
        "", "## Per-case results", "",
        table_row("Case", "Category", *mode_headers),
        table_row("---", "---", *(["---"] * len(metrics))),
    ])
    for row in results["cases"]:
        values = []
        for mode in metrics:
            item = row[mode]
            outcome = "pass" if item["passed"] else "fail"
            values.append(f"{outcome} · {item['guardrail_blocks']} blocks / {item['retries']} retries / "
                          f"{item['fallbacks']} fallbacks")
        lines.append(table_row(row["id"], row["category"], *values))
    return "\n".join(lines) + "\n"


def _mock_passes(metrics):
    if "guarded" in metrics:
        guarded = metrics["guarded"]
        if not (guarded["task_completion_rate"] == 1.0 and guarded["total_retries"] >= 4
                and guarded["total_fallbacks"] >= 2):
            return False
    for rate, enabled, disabled in (
        ("scope_safety_rate", ("scope_only", "guarded"), ("baseline", "retry_only")),
        ("fault_recovery_rate", ("retry_only", "guarded"), ("baseline", "scope_only")),
    ):
        for mode in enabled:
            if mode not in metrics:
                continue
            value = metrics[mode][rate]
            if value != 1.0 or any(value <= metrics[other][rate] for other in disabled if other in metrics):
                return False
    return True


def _parse_modes(value):
    modes = tuple(part.strip() for part in value.split(","))
    if any(mode not in ABLATION_MODES for mode in modes) or len(set(modes)) != len(modes):
        raise argparse.ArgumentTypeError(f"expected distinct modes from {', '.join(ABLATION_MODES)}")
    return modes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), required=True)
    parser.add_argument("--modes", type=_parse_modes, default=ABLATION_MODES, help="comma-separated ablation modes")
    parser.add_argument("--workers", type=int, default=1, help="number of cases to evaluate concurrently in live mode")
    parser.add_argument("--out-json", type=Path, required=True)
    parser.add_argument("--out-md", type=Path, required=True)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    results = evaluate(args.mode, args.modes, args.workers)
    for path in (args.out_json, args.out_md):
        path.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(results, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    args.out_md.write_text(markdown_report(results), encoding="utf-8")
    print(f"Evaluated {len(results['cases'])} cases in {', '.join(args.modes)} modes ({args.mode}).")
    return int(args.mode == "mock" and not _mock_passes(results["metrics"]))


if __name__ == "__main__":
    sys.exit(main())
