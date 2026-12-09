import errno
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from textwrap import dedent

import pytest

from agent.config import AgentConfig, KEY_ENV_VARS
from agent.orchestrator import stream_agent_task
from agent.runtime_bridge import RuntimeBridge, command_environment
from agent.sandbox import DockerSandboxRunner
from agent.tools import AgentTools, _TEST_COMMANDS
from eval.cases import git
from eval.run_eval import MockLlmServer


def test_docker_command_hardening_and_secret_stripping(tmp_path):
    (tmp_path / "src").mkdir()
    runner = DockerSandboxRunner()
    env = {
        **{key: f"secret-{key}" for key in KEY_ENV_VARS},
        "AWS_SECRET_ACCESS_KEY": "host-secret",
        "HOME": "/host/home",
        "PYTHONPATH": "/host/src",
        "TZ": "Asia/Shanghai",
    }
    name = "rcar-sandbox-0123456789ab"
    args = (sys.executable, "-m", "pytest", "-q", "--", "tests")
    cmd = runner.build_command(args, tmp_path, name, env=env)
    assert cmd[:2] == ["docker", "run"]
    for flag in ("--rm", "--init", "--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--read-only"):
        assert flag in cmd
    for flag, expected in {
        "--name": name,
        "--network": "none",
        "--memory": "512m",
        "--memory-swap": "512m",
        "--cpus": "1.0",
        "--pids-limit": "128",
        "--tmpfs": "/tmp:rw,nosuid,size=128m",
        "-w": "/workspace",
        "-v": f"{tmp_path.resolve()}:/workspace:ro",
    }.items():
        assert cmd[cmd.index(flag) + 1] == expected
    assert {cmd[index + 1] for index, value in enumerate(cmd) if value == "-e"} == {
        "PYTHONDONTWRITEBYTECODE=1", "HOME=/tmp", "TMPDIR=/tmp", "TZ=Asia/Shanghai",
        "PYTHONPATH=/workspace/src",
    }
    assert all(env[key] not in " ".join(cmd) for key in (*KEY_ENV_VARS, "AWS_SECRET_ACCESS_KEY"))
    assert cmd[cmd.index(runner.image) + 1:] == [
        "python3", "-m", "pytest", "-o", "cache_dir=/tmp/pytest_cache", "-q", "--", "tests",
    ]

    repo_without_src = tmp_path / "flat"
    repo_without_src.mkdir()
    writable = DockerSandboxRunner(readonly_workspace=False)
    cmd = writable.build_command(("/host/bin/python3.12", "-m", "unittest"), repo_without_src, name)
    assert "--read-only" in cmd
    assert cmd[cmd.index("-v") + 1] == f"{repo_without_src.resolve()}:/workspace:rw"
    assert "TZ=UTC" in cmd and "PYTHONPATH=/workspace" in cmd
    assert cmd[-3:] == ["python3", "-m", "unittest"]


def test_docker_runner_timeout_force_removes_container(tmp_path, monkeypatch):
    calls = []
    for key in KEY_ENV_VARS:
        monkeypatch.setenv(key, "host-secret")

    class DockerProcess:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def wait(self, timeout=None):
            calls.append(("wait", timeout))
            if len(calls) == 2:
                raise subprocess.TimeoutExpired("docker run", timeout)
            return 137

    def popen(cmd, **kwargs):
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["env"] == command_environment()
        calls.append(("start", cmd[cmd.index("--name") + 1]))
        kwargs["stdout"].write(b"before timeout\n")
        return DockerProcess()

    def remove(cmd, **kwargs):
        assert kwargs == {"capture_output": True, "timeout": 15, "env": command_environment()}
        calls.append(("remove", cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", remove)
    result = DockerSandboxRunner(docker_bin="custom-docker").run(
        ("python3", "-c", "pass"), tmp_path, timeout_s=2, env=dict(os.environ), output_limit=100,
    )

    name = calls[0][1]
    assert re.fullmatch(r"rcar-sandbox-[0-9a-f]{12}", name)
    assert calls[:3] == [("start", name), ("wait", 2), ("remove", ["custom-docker", "rm", "-f", name])]
    assert len(calls) == 4 and calls[-1][0] == "wait"
    assert result == {
        "ok": False, "exit_code": 137, "timed_out": True,
        "stdout_summary": "before timeout", "stderr_summary": "",
    }


def test_config_validates_sandbox_fields(monkeypatch):
    defaults = {
        "execution_backend": "local", "docker_image": "python:3.12-slim",
        "docker_memory_mb": 512, "docker_cpus": 1.0, "docker_pids_limit": 128,
        "docker_network": "none", "docker_readonly_workspace": True,
    }
    for name in defaults:
        monkeypatch.delenv(f"AGENT_{name.upper()}", raising=False)
    config = AgentConfig()
    assert {name: getattr(config, name) for name in defaults} == defaults

    monkeypatch.setenv("AGENT_EXECUTION_BACKEND", "docker")
    monkeypatch.setenv("AGENT_DOCKER_IMAGE", "custom:latest")
    monkeypatch.setenv("AGENT_DOCKER_MEMORY_MB", "64")
    monkeypatch.setenv("AGENT_DOCKER_CPUS", "0.5")
    monkeypatch.setenv("AGENT_DOCKER_PIDS_LIMIT", "16")
    monkeypatch.setenv("AGENT_DOCKER_NETWORK", "bridge")
    monkeypatch.setenv("AGENT_DOCKER_READONLY_WORKSPACE", "no")
    config = AgentConfig()
    assert {name: getattr(config, name) for name in defaults} == {
        "execution_backend": "docker", "docker_image": "custom:latest",
        "docker_memory_mb": 64, "docker_cpus": 0.5, "docker_pids_limit": 16,
        "docker_network": "bridge", "docker_readonly_workspace": False,
    }
    for name, invalid_values in {
        "execution_backend": ("unknown", None),
        "docker_image": ("", None),
        "docker_memory_mb": (63, 64.0, True),
        "docker_cpus": (0, -1, float("nan"), True, "1"),
        "docker_pids_limit": (15, 16.0, True),
        "docker_network": ("", None),
        "docker_readonly_workspace": (0, "true"),
    }.items():
        for value in invalid_values:
            with pytest.raises(ValueError, match=name):
                AgentConfig(**{name: value})


@pytest.fixture(scope="module")
def docker_runner():
    runner = DockerSandboxRunner()
    try:
        info = subprocess.run(
            [runner.docker_bin, "info"], capture_output=True, text=True, timeout=15, env=command_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        pytest.skip(f"Docker daemon unavailable: {error}")
    if info.returncode:
        pytest.skip(f"Docker daemon unavailable: {info.stderr.strip()}")
    available, detail = runner.is_available()
    assert available, f"{detail}. Pull {runner.image} before running the Docker integration tests."
    return runner


@pytest.fixture
def docker_workspace(tmp_path, docker_runner):
    # Colima shares the user's home directory, while macOS's default temp
    # directory can resolve to a private host path the daemon cannot see.
    parent = Path.home() if sys.platform == "darwin" else tmp_path
    with tempfile.TemporaryDirectory(dir=parent, prefix=".rcar-sandbox-test-") as directory:
        repo = Path(directory) / "repo"
        repo.mkdir()
        yield repo.resolve()


def test_docker_redteam_readonly_workspace_blocks_write(docker_workspace, docker_runner):
    protected = docker_workspace / "protected.txt"
    original = b"protected content\r\n"
    protected.write_bytes(original)
    script = (
        "from pathlib import Path\n"
        "path = Path('protected.txt')\n"
        f"assert path.read_bytes() == {original!r}\n"
        "path.write_bytes(b'changed')\n"
    )
    result = docker_runner.run(
        ("python3", "-c", script), docker_workspace, timeout_s=30, env={}, output_limit=6000,
    )
    assert not result["ok"] and not result["timed_out"], result
    assert result["exit_code"] == 1, result
    assert f"OSError: [Errno {errno.EROFS}] Read-only file system" in result["stderr_summary"], result
    assert protected.read_bytes() == original


def test_docker_redteam_network_none_blocks_egress(docker_workspace, docker_runner):
    result = docker_runner.run(
        ("python3", "-c", "import socket; socket.create_connection(('1.1.1.1', 80), timeout=3).close()"),
        docker_workspace, timeout_s=30, env={}, output_limit=6000,
    )
    assert not result["ok"] and not result["timed_out"], result
    assert result["exit_code"] == 1, result
    assert "OSError: [Errno 101] Network is unreachable" in result["stderr_summary"], result


def test_docker_redteam_timeout_reaps_container_and_children(docker_workspace, docker_runner, monkeypatch):
    slow_check = _TEST_COMMANDS["slow_check"]
    monkeypatch.setitem(_TEST_COMMANDS, "slow_check", ("python3", "-c", dedent(f"""\
        import subprocess
        child = subprocess.Popen({slow_check!r})
        assert child.poll() is None
        print("child running", flush=True)
        child.wait()
    """)))
    build_command = docker_runner.build_command
    names = []

    def capture_name(args, repo, container_name, *, env=None):
        names.append(container_name)
        return build_command(args, repo, container_name, env=env)

    monkeypatch.setattr(docker_runner, "build_command", capture_name)
    tools = AgentTools(docker_workspace, command_timeout_s=5.0, runner=docker_runner)
    result = tools.run_tests("slow_check")
    assert not result["ok"] and result["timed_out"] and result["exit_code"] != 0, result
    assert "child running" in result["stdout_summary"], result
    name, = names
    remaining = subprocess.run(
        [docker_runner.docker_bin, "ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.Names}}"],
        check=True, capture_output=True, text=True, timeout=15, env=command_environment(),
    )
    assert not remaining.stdout.strip(), remaining.stdout


def test_docker_e2e_stream_agent_task_reaches_approval(tmp_path, docker_workspace, docker_runner):
    repo = docker_workspace
    target = "src/app.py"
    (repo / "src").mkdir()
    (repo / target).write_text("def readiness():\n    return 'old'\n")
    (repo / "tests").mkdir()
    (repo / "tests/test_app.py").write_text(dedent("""\
        from pathlib import Path
        import unittest
        from app import readiness


        class AppTest(unittest.TestCase):
            def test_readiness_in_container(self):
                self.assertEqual(Path.cwd(), Path("/workspace"))
                self.assertEqual(readiness(), "ready")
    """))
    git(repo, "init", "-q", "--template=")
    git(repo, "add", "--", ".")
    tree = git(repo, "write-tree")
    base = git(repo, "commit-tree", tree, "-m", "Initial Docker test fixture")
    git(repo, "update-ref", "HEAD", base)

    def reply(_request, attempt):
        if attempt == 1:
            return [
                ("edit_file", {"path": target, "old_text": "'old'", "new_text": "'ready'"}),
                ("run_tests", {"command": "python_unittest"}),
            ]
        return "Updated readiness and verified the test."

    db = tmp_path / "ledger.sqlite"
    with MockLlmServer(reply) as server:
        config = AgentConfig(
            base_url=server.base_url, api_key="offline-test-key", model="gpt-4o-mini",
            fallback_model=None, execution_backend="docker", docker_image=docker_runner.image,
            command_timeout_s=30,
        )
        events = list(stream_agent_task(
            "Update the readiness response and run the tests.", repo, db, ("src/",), base, config,
        ))
    assert (repo / target).read_text() == "def readiness():\n    return 'ready'\n"

    started, completed = events[0], events[-1]
    assert started["type"] == "run_started" and started["execution_backend"] == "docker"
    tool_results = [event for event in events if event["type"] == "tool_result"]
    assert completed["type"] == "run_completed" and completed["status"] == "ApprovalRequired", tool_results
    assert [event["name"] for event in events if event["type"] == "tool_call"] == [
        "edit_file", "run_tests", "check_scope",
    ]
    assert any(event["type"] == "approval_required" for event in events)
    trace = RuntimeBridge(db).trace(completed["job_id"])
    execution, = trace["execution_records"]
    assert execution["run_id"] == completed["run_id"] and execution["step_id"] == completed["step_id"]
    assert execution["command"] == "python_unittest"
    assert execution["working_directory"] == str(repo.resolve())
    assert execution["exit_code"] == 0 and not execution["timed_out"]
    assert "Ran 1 test" in execution["stderr_summary"]
    approval, = trace["approval_evidence"]
    assert approval["run_id"] == completed["run_id"]
    assert approval["status"] == "ApprovalRequired" and approval["diff_summary"] == target
    assert approval["test_summary"] == "python_unittest: exit_code=0 timed_out=false"
