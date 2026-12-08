from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from .config import KEY_ENV_VARS
from .llm_client import LlmResponse


ROOT = Path(__file__).resolve().parents[1]
BINARY_NAME = "reliable-coding-agent-runtime"


def command_environment() -> dict[str, str]:
    return {
        name: value for name, value in os.environ.items()
        if name not in KEY_ENV_VARS and not name.startswith("GIT_")
    }


class RuntimeBridge:
    def __init__(self, db_path):
        self.db_path = Path(db_path).resolve()

    @staticmethod
    def _binary() -> Path:
        if binary := os.environ.get("RUNTIME_BIN"):
            return Path(binary).resolve()
        for profile in ("debug", "release"):
            path = ROOT / "target" / profile / BINARY_NAME
            if path.is_file() and os.access(path, os.X_OK):
                return path
        raise RuntimeError("Rust runtime executable is missing. Run cargo build or set RUNTIME_BIN.")

    def _run(self, command: str, *args) -> str:
        result = subprocess.run(
            [str(self._binary()), command, "--db", str(self.db_path), *map(str, args)],
            text=True, capture_output=True, timeout=45, env=command_environment(),
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"Rust CLI failed during {command}")
        return result.stdout.removesuffix("\n")

    def create_job(self, title: str) -> int:
        return int(self._run("create-job", title).rsplit("#", 1)[1])

    def begin_run(self, job_id: int) -> tuple[int, int]:
        ids = dict(item.split("=", 1) for item in self._run("begin-run", job_id).split())
        return int(ids["run_id"]), int(ids["step_id"])

    def begin_run_with_lease(
        self, job_id: int, worker_pid: int | None = None, lease_ttl_ms: int = 15000,
    ) -> tuple[int, int, str]:
        output = self._run(
            "begin-run", job_id, "--worker-pid", worker_pid or os.getpid(), "--lease-ttl-ms", lease_ttl_ms,
        )
        ids = dict(item.split("=", 1) for item in output.split())
        return int(ids["run_id"]), int(ids["step_id"]), ids["lease_id"]

    def heartbeat(self, run_id: int, lease_id: str, lease_ttl_ms: int = 15000) -> int:
        output = self._run("heartbeat", run_id, "--lease-id", lease_id, "--lease-ttl-ms", lease_ttl_ms)
        return int(output.rsplit("=", 1)[1])

    def finish_run(
        self, job_id: int, run_id: int, step_id: int, succeeded: bool, lease_id: str | None = None,
    ) -> None:
        args = ("--lease-id", lease_id) if lease_id is not None else ()
        self._run("finish-run", job_id, run_id, step_id, "--succeeded" if succeeded else "--failed", *args)

    def reconcile(self, force: bool = False) -> list[int]:
        args = ("--force",) if force else ()
        ids = self._run("reconcile", *args).split(":", 1)[1].strip()
        return [int(item) for item in ids.split(",")] if ids else []

    def record_llm_call(self, run_id: int, step_id: int, call: LlmResponse) -> int:
        output = self._run(
            "record-llm-call", "--run-id", run_id, "--step-id", step_id,
            "--provider", call.provider, "--model", call.model,
            "--prompt-tokens", call.prompt_tokens, "--completion-tokens", call.completion_tokens,
            "--ttft-ms", call.ttft_ms, "--latency-ms", call.latency_ms,
            "--cost-usd", call.estimated_cost_usd, "--retries", call.retry_count,
            "--fallback", str(call.fallback_used).lower(), "--status", call.status,
            "--error-kind", call.error_kind,
        )
        return int(output.rsplit("#", 1)[1])

    def check_scope(self, repo_dir, base_sha: str, allowed_prefixes) -> dict:
        allow = [argument for prefix in allowed_prefixes for argument in ("--allow", prefix)]
        try:
            output = self._run("check-scope", "--repo", repo_dir, "--base", base_sha, *allow)
        except RuntimeError as error:
            if str(error).startswith("scope violation:"):
                return {"ok": False, "blocked": True, "error": f"SCOPE_VIOLATION: {error}"}
            raise
        return {"ok": True, "diff_summary": output.removeprefix("Scope accepted: ")}

    def controlled_status(self, repo_dir) -> dict:
        header, _, stdout = self._run("controlled-status", "--repo", repo_dir).partition("\n")
        exit_code = int(header.split("exit_code=", 1)[1].split()[0])
        return {
            "ok": exit_code == 0, "exit_code": exit_code, "stdout_summary": stdout,
            "timed_out": header.endswith("timed_out=true"),
        }

    def trace(self, job_id: int) -> dict:
        return json.loads(self._run("trace", job_id))

    def record_execution_in_sqlite(self, run_id: int, step_id: int, command: str, repo, result: dict) -> None:
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db, db:
            db.execute("PRAGMA busy_timeout = 5000;")
            db.execute(
                """INSERT INTO execution_records
                    (run_id, step_id, command, working_directory, exit_code,
                     stdout_summary, stderr_summary, timed_out)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, step_id, command, str(repo), result["exit_code"], result["stdout_summary"],
                 result["stderr_summary"], result["timed_out"]),
            )

    def record_approval(self, run_id: int, diff_summary: str, test_summary: str) -> None:
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as db, db:
            db.execute("PRAGMA busy_timeout = 5000;")
            db.execute(
                """INSERT INTO approval_evidence (run_id, diff_summary, test_summary, status)
                   VALUES (?, ?, ?, 'ApprovalRequired')""",
                (run_id, diff_summary, test_summary),
            )
