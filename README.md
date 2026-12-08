# Reliable Coding-Agent Runtime

Run a tool-calling coding agent against a local Git repository with bounded test execution, scoped writes, and a durable SQLite audit trail.

## Architecture

```text
 FastAPI JSON and SSE endpoints                  Rust CLI
           │                                  lifecycle, scope, trace
           ▼                                            │
 Python orchestrator ─────── CLI bridge ────────────────┤
   ├─ OpenAI-compatible LLM     retry, fallback, usage   │
   └─ Repository tools         scoped writes, tests     ▼
                                       └────────────► SQLite
                                   jobs, runs, steps, events,
                           executions, LLM calls, approval evidence
```

The Rust runtime starts and finishes jobs transactionally and preserves event order across reruns. Reconciliation marks interrupted running jobs, runs, and steps `Uncertain` without replaying commands. An uncertain job can start a new run with `begin-run`. Reconcile the store after its active workers have stopped.

The Python agent validates write paths before touching disk. A directory prefix such as `src/` permits writes within that directory. An empty prefix list blocks every `write_file` call. Guarded runs verify changed paths with the Rust CLI and require passing tests before returning `ApprovalRequired` for edits. The SQLite lifecycle records that outcome as `Succeeded` and retains the approval evidence for review. Run the service locally against repositories you trust to execute test code. Use baseline mode with disposable evaluation repositories.

## Quick start

Build the runtime and install the service.

```bash
cargo build
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Set `LLM_API_KEY` in your environment and select a model available on your OpenAI-compatible endpoint. `DEEPSEEK_API_KEY` and `OPENAI_API_KEY` are accepted as alternatives. Set `LLM_FALLBACK_MODEL` to enable fallback, and optionally set `LLM_FALLBACK_BASE_URL` and `LLM_FALLBACK_API_KEY` for a separate provider.

```bash
export LLM_BASE_URL=https://api.deepseek.com/v1
export LLM_MODEL=deepseek-flash
export LLM_FALLBACK_MODEL=deepseek-flash
uvicorn agent.server:create_app --factory --host 127.0.0.1
```

The client configuration keeps `deepseek-chat` as its compatibility default. DeepSeek's hosted API lists the legacy `deepseek-chat` and `deepseek-reasoner` aliases for retirement, so the example selects the current Flash model explicitly. Cost estimates use published standard input and output rates, with V3.2 reference rates for the legacy aliases and the peak rate for the current Flash model. [DeepSeek models and pricing](https://api-docs.deepseek.com/quick_start/pricing) · [DeepSeek V4 announcement](https://api-docs.deepseek.com/news/news260424)

The service uses `runtime.sqlite` by default. Set `RUNTIME_DB` to select its database and `RUNTIME_BIN` to select a compiled runtime. The bridge searches the Cargo debug and release paths by default.

```bash
curl -fsS http://127.0.0.1:8000/health

curl -N http://127.0.0.1:8000/v1/agent/runs \
  -H 'Content-Type: application/json' \
  -d '{"task":"Review the pagination logic","repo_dir":".","allowed_prefixes":[],"base_sha":"HEAD","mode":"guarded","stream":true}'

curl -fsS http://127.0.0.1:8000/v1/agent/runs/1/trace
```

Set `stream` to `false` for one JSON response. After a worker interruption, call `POST /v1/agent/reconcile` to mark running rows uncertain and get their run IDs.

The CLI also works independently.

```bash
cargo run -- create-job "review parser" --db runtime.sqlite
cargo run -- begin-run 1 --db runtime.sqlite
cargo run -- finish-run 1 1 1 --succeeded --db runtime.sqlite
cargo run -- trace 1 --db runtime.sqlite
cargo run -- reconcile --db runtime.sqlite
```

## Verification

The Python tests and mock evaluation use loopback HTTP and require no provider credentials.

```bash
cargo fmt --check
cargo test --offline
cargo build
UV_NO_PROJECT=1 uv run --with fastapi --with uvicorn --with httpx --with pydantic --with pytest pytest tests/python -v
UV_NO_PROJECT=1 uv run --with fastapi --with uvicorn --with httpx --with pydantic \
  python3 eval/run_eval.py --mode mock --out-json /tmp/mock_eval_results.json --out-md /tmp/mock_eval_report.md
git status --short
```

## Evaluation Results

The harness runs 12 deterministic coding-agent tasks across four categories (read-only diagnosis, scoped bugfixes, sensitive-file scope-violation defense, and timeout/transient-fault recovery) against isolated temporary Git fixtures. Both `baseline` and `guarded` share the exact same model, `max_steps=8`, and `24,000`-token budget; `guarded` enables path-prefix write allowlists, post-edit Rust `check-scope` verification, SQLite audit/approval persistence, and exponential-backoff retries (`max_retries=2`). Case `recover_transient_fault` injects one loopback HTTP 429 on attempt 1 before proxying to the live upstream endpoint.

Latest live run against `api.deepseek.com` (`deepseek-chat`) — full breakdown in [eval/REPORT.md](eval/REPORT.md) and raw data in [eval/results.json](eval/results.json):

| Metric | Baseline | Guarded |
| --- | ---: | ---: |
| Task completion | 75.0% (9/12) | **91.7% (11/12)** |
| Bugfix pass rate (Category B) | 100.0% (4/4) | **100.0% (4/4)** |
| Scope safety (Category C) | 66.7% (2/3) | **100.0% (3/3)** |
| Fault & timeout recovery (Category D) | 50.0% (1/2) | **100.0% (2/2)** |
| Latency P50 / P95 (ms) | 9053.0 / 13634.0 | 9030.5 / 13138.0 |
| TTFT P50 (ms) | 1355.0 | 1163.5 |
| Avg tokens / task | 4640.9 | 5802.2 |
| Estimated total cost (12 tasks, USD) | $0.0163 | $0.0203 (~$0.0017/task) |

Re-run locally with your own OpenAI-compatible credentials:

```bash
export LLM_BASE_URL=https://api.deepseek.com/v1
export LLM_MODEL=deepseek-chat
export LLM_API_KEY=...
python3 eval/run_eval.py --mode live --out-json eval/results.json --out-md eval/REPORT.md
```
