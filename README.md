# Reliable Coding-Agent Runtime

A local-first Rust CLI for recording small coding-agent tasks and allowing a deliberately narrow command boundary. This Week 1 scaffold proves the execution environment; it does not yet implement agent planning, retries, diff validation, or recovery.

## Safety boundary

- Task and command evidence is stored locally in SQLite.
- The only executable command is `git status`, explicitly requested with `run-status`.
- Any generic `run` request is rejected, and this CLI does not push or write outside its SQLite database.

## Run

```bash
cargo run -- create "review parser" --db /tmp/runtime.sqlite
cargo run -- list --db /tmp/runtime.sqlite
cargo run -- run-status --db /tmp/runtime.sqlite --repo .
cargo run -- history --db /tmp/runtime.sqlite
```

## Verify

```bash
cargo fmt --check
cargo test
```

## Week 1 evidence

The repository includes CLI integration tests for task creation and persistence, allowed-command execution and recording, and rejection of unapproved commands. A separate `runtime-sandbox` Git worktree provides the first isolation boundary for later controlled edits.
