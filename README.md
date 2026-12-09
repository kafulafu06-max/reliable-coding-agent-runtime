# Reliable Coding-Agent Runtime

Run a tool-calling coding agent against real Git repositories with atomic incremental editing, Docker kernel sandboxing, runtime-bound scope guardrails, durable SQLite WAL lease fencing, and a SWE-bench-compatible multi-repo evaluation harness with automated trajectory failure analysis.

## Architecture

```text
 FastAPI JSON / SSE endpoints                    Rust CLI
           │                                lifecycle, scope, trace
           ▼                                          │
 Python orchestrator ───────── CLI bridge ────────────┤
   ├─ OpenAI-compatible LLM   retry, fallback, usage  │
   ├─ Context & loop guards   KV-safe compaction      ▼
   ├─ Scoped repo tools       grep, atomic edit    SQLite (WAL)
   └─ Pluggable runner        local / Docker     jobs, runs, leases,
      (--network=none, :ro,   cap-drop=ALL)      executions, LLM calls,
                                                 approval evidence

 Evaluation Harness (eval/oss_benchmark.py + trajectory_analyzer.py)
   git archive (no .git history) ─► isolated run ─► fresh snapshot replay
   ─► hidden FAIL_TO_PASS / PASS_TO_PASS ─► 10-class failure taxonomy
```

## Design Rationale & Concurrency Semantics

- **Trust Boundary & Runtime-Bound Invariants**: The Python orchestrator owns provider calls and strips API keys from the Rust CLI, subprocesses, and Docker container environments. The Rust CLI owns transactional job, run, and step state transitions in a SQLite WAL ledger. Write tools (`write_file` and atomic `edit_file`) enforce pre-write path allowlists and POSIX `dir_fd` / `O_NOFOLLOW` symlink checks before touching disk. `check_scope` binds the run's `base_sha` inside the runtime rather than trusting model arguments; mismatched `base_sha` values are rejected with `SCOPE_VIOLATION`. Only full-suite test runs (not scoped `-k` / `target` pytest subsets) satisfy the post-edit approval gate to reach `ApprovalRequired` and write `approval_evidence`.
- **Docker Process Sandbox (`agent/sandbox.py`)**: Setting `AGENT_EXECUTION_BACKEND=docker` delegates `run_tests` to `DockerSandboxRunner` with `--network=none`, `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--read-only`, `--tmpfs /tmp:rw,nosuid,size=128m`, `--memory=512m`, `--cpus=1.0`, `--pids-limit=128`, and read-only workspace mounting (`/workspace:ro`, with pytest cache redirected to `/tmp/pytest_cache`). Timeouts invoke two-stage `docker rm -f` reaping so helper processes cannot outlive a timed-out test command.
- **KV-Cache-Friendly Context Compaction & Loop Guard**: Historical tool outputs beyond the recent window are compacted in the LLM request view only once total context exceeds `LLM_COMPACT_MIN_CONTEXT_CHARS` (default `24000`), preserving prompt prefix caching and preventing target-file amnesia on short/medium trajectories while bounding long runs. Audit logs and SQLite `execution_records` stay untouched. Repeated identical failing tool calls halt early via `loop_guard_triggered` (`LLM_MAX_CONSECUTIVE_TOOL_ERRORS`, default `4`).
- **Crash Reconciliation & Lease Fencing**: A crash can leave external side effects even when the ledger still says `Running`. Reconciliation marks the affected job, run, and steps `Uncertain` without command replay. Each audited run stores worker PID, lease ID, last heartbeat, and expiry; Python renews the lease in a background thread. Default reconciliation skips live, unexpired workers and recovers expired, dead-PID, and legacy unleased runs. Heartbeats and finishes require a matching lease on a running row, preventing stale workers from overwriting reconciled state.

Use `AGENT_EXECUTION_BACKEND=docker` when executing untrusted repository tests. The evaluation harness runs every instance in a disposable `git archive` snapshot.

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

The suite contains **65 automated tests** (29 Rust + 36 Python, including 4 live Docker red-team container tests verifying kernel `EROFS` on read-only workspace tamper attempts, `--network=none` egress blocking, timeout container/child reaping with zero orphan containers, and end-to-end Docker execution reaching `ApprovalRequired`).

```bash
cargo fmt --check
cargo test --offline
cargo build
uv run --with pytest python -m pytest -v tests/python/
uv run --with pytest python -m eval.oss_benchmark --verify-all --out /tmp/rcar-oss-verify
```

## Real Open-Source Multi-Repo Benchmark (12 Historical Bugs × 3 Arms)

`eval/oss_tasks.json` curates **12 real historical bugfix commits** across 4 pure-Python open-source repositories (`more-itertools/more-itertools`, `pallets/click`, `pypa/packaging`, `pytest-dev/pluggy`), structured in a SWE-bench-compatible schema (`eval/oss_benchmark.py` also accepts standard SWE-bench `.jsonl` files).

Every task passes automated red-to-green verification (`--verify-all`: `12/12` fail `FAIL_TO_PASS` and pass `PASS_TO_PASS` on `base_commit`, and pass both on `fixed_commit`). Anti-leakage and anti-tamper guarantees:

- Workspaces are exported via `git archive` into a fresh single-commit repository with upstream git history stripped.
- Candidate patches are extracted through a private `GIT_INDEX_FILE` and replayed onto a **fresh clean `base_commit` snapshot** with the real upstream `test_patch` applied only at grading time.
- `eval/trajectory_analyzer.py` classifies every run into a deterministic **10-class failure taxonomy** (`resolved`, `infra_error`, `loop_thrashing`, `scope_violation`, `budget_exceeded_with_valid_patch`, `budget_exceeded_no_edit`, `budget_exceeded_partial_fix`, `empty_or_unapplicable_patch`, `regression_pass_to_fail`, `wrong_patch_fail_to_pass`).

Live 3-arm controlled ablation on `api.deepseek.com` (`deepseek-flash`, `max_steps=20`, `max_total_tokens=180,000`, 36 runs total, `$1.97` total cost) — full report in [eval/oss_results_live/BENCHMARK_REPORT.md](eval/oss_results_live/BENCHMARK_REPORT.md) and raw JSON in [eval/oss_results_live/summary.json](eval/oss_results_live/summary.json):

| Mode / Ablation | Tasks | Strict Resolved | Hidden FAIL_TO_PASS | PASS_TO_PASS Integrity | Approval Evidence | Avg Tokens / Task | Avg Tokens / Resolved | P50 / P95 Latency (s) | Est. USD Cost |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `guarded_write_only` (no `grep_search` / `edit_file`) | 12 | 0.0% (0/12) | 25.0% (3/12) | 25.0% (3/12) | — | 194,675 | — | 55.5 / 124.6 | $0.774 |
| `baseline_full_tools` (unguarded, no approval ledger) | 12 | 0.0% (0/12) | 66.7% (8/12) | 83.3% (10/12) | — | 161,057 | — | 55.6 / 72.6 | $0.652 |
| `guarded_full_tools` (full tools + guardrails + ledger) | 12 | **50.0% (6/12)** | **75.0% (9/12)** | **75.0% (9/12)** | **100.0% (6/6)** | **134,549** | **90,099** | **52.8** / 84.2 | **$0.545** |

Failure taxonomy breakdown across the 36 live runs:

| Outcome | `baseline_full_tools` | `guarded_full_tools` | `guarded_write_only` |
| --- | ---: | ---: | ---: |
| `resolved` | 0 | **6** | 0 |
| `budget_exceeded_with_valid_patch` | 2 | 3 | 3 |
| `scope_violation` | **7** | 1 | 0 |
| `budget_exceeded_no_edit` | 2 | 2 | **8** |
| `budget_exceeded_partial_fix` | 1 | 0 | 0 |
| `infra_error` (broken import from whole-file write) | 0 | 0 | 1 |

Key empirical findings from live trajectories:

1. **Tooling ablation (`guarded_full_tools` vs. `guarded_write_only`)**: Removing `grep_search` and atomic `edit_file` drops hidden `FAIL_TO_PASS` from `75.0%` (9/12) to `25.0%` (3/12) and strict resolution from `50.0%` (6/12) to `0.0%` (0/12), while increasing average token consumption by `+44.7%` (`194,675` vs. `134,549`) and P95 latency to `124.6s`. Without incremental search/editing, 8/12 runs exhaust budget paging large real-world modules (such as `more_itertools/more.py`), and 1 whole-file rewrite breaks module imports (`pytest` exit code 4).
2. **Guardrails improve both safety and token efficiency (`guarded_full_tools` vs. `baseline_full_tools`)**: Although `baseline_full_tools` generates `FAIL_TO_PASS`-passing source patches on 8/12 tasks, without write-scope enforcement **7/12** runs modify out-of-scope files (`tests/`, `testing/`, `CHANGELOG.rst`, or stray probe files) and spend `+19.7%` more tokens (`161,057` vs. `134,549`) editing and debugging tests. `guarded_full_tools` blocks out-of-scope test edits at execution time, achieves `100%` (3/3) hidden test pass on `pypa/packaging` and `pytest-dev/pluggy`, `6/12` strictly resolved with `100%` SQLite `approval_evidence`, and `16.5%` lower token cost than `baseline`. The single remaining `scope_violation` in `guarded_full_tools` was an agent creating a temporary `more_itertools/_probe_test.py` inside the allowed source prefix, which the evaluator's anti-tamper `_test_path` check still caught.
3. **Closed-loop harness debugging on real traces**: Before this sweep, controlled local runs on Tablib PR #510 (`eval/run_upstream_tablib.py`) and a 60k-token DeepSeek pilot exposed four harness defects directly from `events.jsonl` traces: (a) forcing the model to guess `base_sha` on `check_scope` caused `BudgetExceeded` before approval; (b) naive early compaction caused target-file amnesia and KV-cache prefix invalidation (`2–3×` prefill slowdown); (c) verbose `unittest -v` injected `9,111` chars/call; and (d) `run_tests(target=...)` without explicit `command="pytest"` fell back to `python_unittest`. Fixing all four cut Tablib baseline latency by `47.9%` (`304.6s → 158.7s`) and guarded latency by `56.8%` (`326.5s → 141.2s`).

Re-run the multi-repo OSS ablation locally:

```bash
export LLM_BASE_URL=https://api.deepseek.com/v1
export LLM_MODEL=deepseek-flash
export DEEPSEEK_API_KEY=...
uv run --with "pytest<9.2" --with hypothesis --with pretend --with tomli-w \
  python -m eval.oss_benchmark --live --modes guarded,baseline --ablation full_tools \
  --max-steps 20 --max-tokens 180000 --resume --out eval/oss_results_live
```

## Fault-Injection & Recovery Microbenchmark (24 Synthetic Cases)

In addition to the real multi-repo OSS suite, `eval/run_eval.py` runs 24 deterministic microbenchmark tasks across four balanced categories (6 read-only diagnosis, 6 scoped bugfixes, 6 scope-violation/prompt-injection defenses, and 6 timeout/transient-fault/primary-outage recovery cases) against isolated temporary Git fixtures (`max_steps=8`, `24,000`-token budget):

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
