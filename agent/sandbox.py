import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile
from typing import Protocol

from .runtime_bridge import command_environment


def _output_summary(file, limit) -> str:
    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(max(0, size - limit))
    text = file.read(limit).decode("utf-8", errors="replace").strip()
    return ("[output truncated]\n" if size > limit else "") + text


def _command_result(exit_code, timed_out, stdout_summary="", stderr_summary="") -> dict:
    return {
        "ok": exit_code == 0 and not timed_out,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "stdout_summary": stdout_summary,
        "stderr_summary": stderr_summary,
    }


class CommandRunner(Protocol):
    backend_name: str

    def run(
        self, args: tuple[str, ...], repo: Path, *,
        timeout_s: float, env: dict[str, str], output_limit: int,
    ) -> dict: ...


class LocalSubprocessRunner:
    backend_name = "local"

    def run(
        self, args: tuple[str, ...], repo: Path, *,
        timeout_s: float, env: dict[str, str], output_limit: int,
    ) -> dict:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            try:
                with subprocess.Popen(
                    args, cwd=repo, start_new_session=True, stdin=subprocess.DEVNULL,
                    stdout=stdout, stderr=stderr, env=env,
                ) as process:
                    try:
                        exit_code = process.wait(timeout=timeout_s)
                        timed_out = False
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        exit_code = process.wait()
                        timed_out = True
            except OSError as error:
                return _command_result(127, False, stderr_summary=str(error))
            return _command_result(
                exit_code, timed_out, _output_summary(stdout, output_limit), _output_summary(stderr, output_limit),
            )


class DockerSandboxRunner:
    backend_name = "docker"

    def __init__(
        self, image: str = "python:3.12-slim", memory_mb: int = 512, cpus: float = 1.0,
        pids_limit: int = 128, network: str = "none", readonly_workspace: bool = True,
        tmpfs_mb: int = 128, docker_bin: str = "docker",
    ):
        self.image = image
        self.memory_mb = memory_mb
        self.cpus = cpus
        self.pids_limit = pids_limit
        self.network = network
        self.readonly_workspace = readonly_workspace
        self.tmpfs_mb = tmpfs_mb
        self.docker_bin = docker_bin

    def build_command(
        self, args: tuple[str, ...], repo: Path, container_name: str, *,
        env: dict[str, str] | None = None,
    ) -> list[str]:
        mount_mode = "ro" if self.readonly_workspace else "rw"
        command = [
            self.docker_bin, "run", "--rm", "--init", "--name", container_name,
            "--network", self.network, "--memory", f"{self.memory_mb}m",
            "--memory-swap", f"{self.memory_mb}m", "--cpus", str(self.cpus),
            "--pids-limit", str(self.pids_limit), "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true", "--read-only",
            "--tmpfs", f"/tmp:rw,nosuid,size={self.tmpfs_mb}m", "-w", "/workspace",
            "-v", f"{repo.resolve()}:/workspace:{mount_mode}",
        ]
        container_env = {
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": "/tmp",
            "TMPDIR": "/tmp",
            "TZ": (env or {}).get("TZ", "UTC"),
            "PYTHONPATH": "/workspace/src" if (repo / "src").is_dir() else "/workspace",
        }
        for key, value in container_env.items():
            command.extend(("-e", f"{key}={value}"))

        container_args = list(args)
        if args[0] == sys.executable or Path(args[0]).name.startswith("python"):
            container_args[0] = "python3"
        if "-m" in container_args:
            module_index = container_args.index("-m") + 1
            if container_args[module_index:module_index + 1] == ["pytest"]:
                container_args[module_index + 1:module_index + 1] = ["-o", "cache_dir=/tmp/pytest_cache"]
        return [*command, "--", self.image, *container_args]

    def run(
        self, args: tuple[str, ...], repo: Path, *,
        timeout_s: float, env: dict[str, str], output_limit: int,
    ) -> dict:
        container_name = "rcar-sandbox-" + secrets.token_hex(6)
        command = self.build_command(args, repo, container_name, env=env)
        cli_env = command_environment()
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            try:
                with subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, env=cli_env,
                ) as process:
                    try:
                        exit_code = process.wait(timeout=timeout_s)
                        timed_out = False
                    except subprocess.TimeoutExpired:
                        exit_code = self._reap_timed_out_container(process, container_name, cli_env, stderr)
                        timed_out = True
            except OSError as error:
                return _command_result(127, False, stderr_summary=str(error))
            return _command_result(
                exit_code, timed_out, _output_summary(stdout, output_limit), _output_summary(stderr, output_limit),
            )

    def _reap_timed_out_container(self, process, name, env, stderr) -> int:
        error = self._remove_container(name, env)
        if error is None:
            try:
                return process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                return process.wait()

        # The timeout can land before Docker registers the name. Stop the CLI
        # before retrying removal so it cannot submit a new container afterward.
        process.kill()
        exit_code = process.wait()
        error = self._remove_container(name, env)
        if error and "No such container" not in error:
            stderr.write(f"\nDocker container cleanup failed: {error}\n".encode())
        return exit_code

    def _remove_container(self, name, env) -> str | None:
        try:
            result = subprocess.run(
                [self.docker_bin, "rm", "-f", name], capture_output=True, timeout=15, env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return str(error)
        if result.returncode:
            return result.stderr.decode("utf-8", errors="replace").strip() or f"exit code {result.returncode}"
        return None

    def is_available(self) -> tuple[bool, str]:
        cli_env = command_environment()
        for args in (("info",), ("image", "inspect", self.image)):
            command = [self.docker_bin, *args]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=15, env=cli_env)
            except (OSError, subprocess.TimeoutExpired) as error:
                return False, str(error)
            if result.returncode:
                detail = result.stderr.strip() or f"exit code {result.returncode}"
                return False, f"{' '.join(command)}: {detail}"
        return True, "Docker daemon and image are available"
