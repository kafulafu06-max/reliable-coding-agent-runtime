# Reliable Coding-Agent Runtime

A local-first Rust + SQLite execution runtime designed to make coding-agent command execution observable, bounded, and auditable.

## Why This Exists

When a coding agent runs shell commands directly against a local repository, three failure modes occur quickly:

1. Unbounded side effects: commands run outside the intended scope or hang indefinitely.
2. Lost execution state: an interrupted process leaves no durable record of whether a step succeeded, failed, or ended in an unknown state.
3. Unverified approvals: human reviewers are asked to approve changes without persisted diff and test evidence.

This runtime introduces a narrow, testable execution boundary backed by SQLite so every task transition, controlled command invocation, Git scope check, and pre-approval check is recorded durably.

## Architecture Overview

```text
CLI Command
   │
   ├─► Task / Job State Machine (Queued -> Running -> Succeeded / Failed / Uncertain)
   │        └─► SQLite Event Ledger (tasks, task_events, jobs, runs, steps, events)
   │
   ├─► Controlled Command Runner (strict allowlist + hard timeout termination)
   │        └─► Execution Evidence Store (command, cwd, exit_code, stdout/stderr summary, timed_out)
   │
   └─► Git Scope & Pre-Approval Gate
            ├─► changed_paths_since(base_sha) + prefix allowlist validation
            └─► Approval Evidence Store (diff_summary + test_summary, never auto-approves)
```

## Implemented Capabilities

- **Durable State Machine & Event Ledger**: SQLite-backed `tasks`, `task_events`, `jobs`, `runs`, `steps`, and `events` tables with transition rules enforcing that only `Running` tasks can enter `Uncertain` and recording immutable transition events.
- **Controlled Command Execution**: Rejects arbitrary `run` invocations; executes only allowlisted commands (`git status --short`, `cargo test`) with explicit timeout termination and persisted execution evidence.
- **Git Change Scope Guardrail**: Inspects modified files against a base commit (`check-scope`) and rejects any path outside the configured prefix allowlist.
- **Pre-Approval Evidence Recording**: `prepare-approval` verifies change scope, runs `cargo test`, and persists diff and test summaries to `approval_evidence` while explicitly stopping before any approval action.

## Quick Start

```bash
# 1. Create and list tasks
cargo run -- create "audit parser changes" --db /tmp/runtime.sqlite
cargo run -- list --db /tmp/runtime.sqlite

# 2. Run an allowlisted status check with persisted execution evidence
cargo run -- controlled-status --repo . --db /tmp/runtime.sqlite
cargo run -- history --db /tmp/runtime.sqlite

# 3. Record a job lifecycle event ledger
cargo run -- create-job "verify patch" --db /tmp/runtime.sqlite
cargo run -- start-run 1 --db /tmp/runtime.sqlite
cargo run -- events 1 --db /tmp/runtime.sqlite

# 4. Validate Git diff scope and collect pre-approval evidence
cargo run -- check-scope --repo . --base HEAD~1 --allow src/ --db /tmp/runtime.sqlite
cargo run -- prepare-approval --repo . --base HEAD~1 --allow src/ --db /tmp/runtime.sqlite
cargo run -- approvals --db /tmp/runtime.sqlite
```

## Verification

```bash
cargo fmt --check
cargo test
```

Current automated test coverage: **18 tests passing** (`6` unit tests in `src/lib.rs` covering `Uncertain` transitions, immutable events, path allowlist rejection, command evidence capture, and timeout kill; `12` end-to-end CLI integration tests in `tests/cli.rs`).

## Current Status & Roadmap

- [x] SQLite task/job schema, `Uncertain` state transition guard, and ordered event ledger
- [x] Allowlisted command execution, timeout termination, and stdout/stderr evidence capture
- [x] Git diff allowlist validation and pre-approval evidence gate (`prepare-approval`)
- [ ] Bind `execution_records` directly to `run_id` / `step_id` and make event sequences dynamic across re-runs
- [ ] Cross-process crash reconciliation test (re-opening an interrupted run into `Uncertain` without re-executing side effects)
- [ ] Model-driven tool loop adapter with repeatable task evaluation harness
