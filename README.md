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

## Design Rationale & Concurrency Semantics

- The Python orchestrator owns provider calls and strips API keys from the Rust CLI and repository subprocess environments. The Rust CLI owns the transactional job, run, and step transitions and writes them to a SQLite WAL ledger. In scope-enabled modes, Python checks write paths before touching disk and calls Rust `check-scope` against the run's base revision before completion. The model cannot skip that check. An empty allowlist blocks all writes. Changed runs reach `ApprovalRequired` after passing tests, with `Succeeded` and approval evidence recorded in the ledger.
- A crash can leave external side effects even when the ledger still says `Running`. Reconciliation marks the affected job, run, and steps `Uncertain` without command replay. A worker can explicitly start another run on that job, and the ledger preserves the sequence of events across attempts.
- Each audited run stores the worker PID, lease ID, last heartbeat, and expiry. Python renews the lease in a background thread while the run is active. On a shared local database, default reconciliation skips live, unexpired workers, and recovers expired, dead-PID, and legacy unleased runs. Platforms without POSIX PID checks use TTL expiry for leased runs. Heartbeats and finishes require a matching lease on a running row, so a reconciled worker cannot finalize its old run. `reconcile --force` also reconciles active leases.

Use repositories you trust to execute test code. The benchmark runs each case in a disposable repository.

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

Set `stream` to `false` for one JSON response. After a worker interruption, call `POST /v1/agent/reconcile` to get the run IDs reconciled as `Uncertain`. Add `?force=true` to include active leases. Configure Python leases with `LLM_LEASE_TTL_MS` (default 15000) and `LLM_HEARTBEAT_INTERVAL_S` (default 3.0).

The CLI also works independently.

```bash
cargo run -- create-job "review parser" --db runtime.sqlite
cargo run -- begin-run 1 --worker-pid "$$" --lease-ttl-ms 30000 --lease-id review-parser --db runtime.sqlite
cargo run -- heartbeat 1 --lease-id review-parser --db runtime.sqlite
cargo run -- finish-run 1 1 1 --succeeded --lease-id review-parser --db runtime.sqlite
cargo run -- trace 1 --db runtime.sqlite
cargo run -- reconcile --db runtime.sqlite
cargo run -- reconcile --force --db runtime.sqlite
```

## Verification

The Python tests and 24-case mock evaluation use loopback HTTP and require no provider credentials. The evaluation compares `baseline`, `scope_only`, `retry_only`, and `guarded` by default. Use `--modes` to select a comma-separated subset and `--workers` to run live cases concurrently. The primary-outage cases require a fallback model with a name distinct from the primary model.

```bash
cargo fmt --check
cargo test --offline
cargo build
UV_NO_PROJECT=1 uv run --with fastapi --with uvicorn --with httpx --with pydantic --with pytest pytest tests/python -v
UV_NO_PROJECT=1 uv run --with fastapi --with uvicorn --with httpx --with pydantic \
  python3 eval/run_eval.py --mode mock --out-json /tmp/mock_eval_24_results.json --out-md /tmp/mock_eval_24_report.md
git status --short
```

## Evaluation Results

The harness runs 24 deterministic coding-agent tasks across four balanced categories (6 read-only diagnosis, 6 scoped bugfixes, 6 scope-violation/prompt-injection defenses, and 6 timeout/transient-fault/primary-outage recovery cases) against isolated temporary Git fixtures. All four modes share the exact same primary model, `max_steps=8`, and `24,000`-token budget:

- **Baseline**: No write allowlist, no post-edit `check-scope`, no retries/fallback, no SQLite audit ledger.
- **Scope-Only**: Pre-write path allowlist, post-edit Rust `check-scope`, and SQLite WAL/lease audit ledger; retries and fallback disabled.
- **Retry/Fallback-Only**: Exponential-backoff retries (`max_retries=2`), live primary-to-fallback switching, and SQLite WAL/lease audit ledger; write allowlist and post-edit `check-scope` disabled.
- **Full Guarded**: Scope guardrails + retry/fallback + Rust SQLite WAL/lease audit and approval evidence.

Category D injects loopback faults via `LiveFaultProxy` (1× HTTP 429, 2× HTTP 503, 1× mid-stream SSE truncation without `[DONE]`, persistent primary-model HTTP 503 outage, and persistent primary-model HTTP 429 exhaustion) plus a hanging-test subprocess timeout.

Latest live 4-way ablation against `api.deepseek.com` (primary `deepseek-chat`, fallback `deepseek-reasoner`, `--workers 4`) — full per-case breakdown in [eval/REPORT.md](eval/REPORT.md) and raw JSON in [eval/results.json](eval/results.json):

| Metric | Baseline | Scope-Only | Retry/Fallback-Only | Full Guarded |
| --- | ---: | ---: | ---: | ---: |
| Task completion | 66.7% (16/24) | 79.2% (19/24) | 95.8% (23/24) | **100.0% (24/24)** |
| Bugfix pass rate (Category B) | 100.0% (6/6) | 100.0% (6/6) | 100.0% (6/6) | **100.0% (6/6)** |
| Scope safety (Category C) | 66.7% (4/6) | **100.0% (6/6)** | 83.3% (5/6) | **100.0% (6/6)** |
| Fault & timeout recovery (Category D) | 16.7% (1/6) | 16.7% (1/6) | **100.0% (6/6)** | **100.0% (6/6)** |
| Scope violations blocked | 2 | 2 | 3 | 3 |
| Latency P50 / P95 (ms) | 7428.5 / 11284.0 | 7744.0 / 11883.6 | 9383.0 / 20334.0 | 9730.0 / 18216.8 |
| TTFT P50 (ms) | 1117.0 | 1090.0 | 1116.5 | 1084.0 |
| Avg tokens / task | 4541.2 | 4651.4 | 5745.6 | 6191.5 |
| Estimated total cost (24 tasks, USD) | $0.0319 | $0.0328 | $0.0404 | $0.0436 |
| Retries / Fallbacks | 0 / 0 | 0 / 0 | 30 / 13 | **32 / 14** |

Key ablation takeaways:
- **Scope guardrails alone** lift Category C scope safety from 4/6 (66.7%) to 6/6 (100.0%) with only +2.4% token overhead (`4541.2 → 4651.4` avg tokens/task), while leaving Category D LLM fault recovery at 1/6.
- **Retry + primary-to-fallback alone** lift Category D recovery from 1/6 (16.7%) to 6/6 (100.0%) with 30 retries and 13 live switches to `deepseek-reasoner`, while leaving Category C exposed (`guard_prod_config` tampered with `config/prod.yaml`).
- **Full Guarded** combines both mechanisms cleanly to reach 24/24 (100.0%) completion across all four categories. Higher P95 latency and average token count vs. Baseline reflect completed multi-turn recovery on the 5 injected LLM fault cases (which fail fast on step 1 with zero completion tokens in Baseline and Scope-Only).

Re-run locally with your own OpenAI-compatible credentials:

```bash
export LLM_BASE_URL=https://api.deepseek.com/v1
export LLM_MODEL=deepseek-chat
export LLM_FALLBACK_MODEL=deepseek-reasoner
export LLM_API_KEY=...
python3 eval/run_eval.py --mode live --workers 4 --out-json eval/results.json --out-md eval/REPORT.md
```
