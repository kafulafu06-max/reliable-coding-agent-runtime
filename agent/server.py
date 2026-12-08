import json
import os
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .config import AgentConfig
from .orchestrator import run_agent_task, stream_agent_task
from .runtime_bridge import RuntimeBridge


class RunRequest(BaseModel):
    task: str = Field(min_length=1)
    repo_dir: str
    allowed_prefixes: list[str] = Field(default_factory=list)
    base_sha: str = Field(min_length=1)
    mode: Literal["guarded", "baseline", "scope_only", "retry_only"] = "guarded"
    stream: bool = True


def create_app(default_db_path=None, config: AgentConfig | None = None) -> FastAPI:
    app = FastAPI(title="Reliable Coding-Agent Runtime")
    db_path = Path(default_db_path or os.getenv("RUNTIME_DB", "runtime.sqlite")).resolve()
    agent_config = config or AgentConfig()

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/v1/agent/runs")
    def create_run(request: RunRequest):
        arguments = (
            request.task, request.repo_dir, db_path, request.allowed_prefixes,
            request.base_sha, agent_config,
        )
        if not request.stream:
            return run_agent_task(*arguments, mode=request.mode, stream_llm=False).summary_dict()

        def sse():
            for event in stream_agent_task(*arguments, mode=request.mode):
                yield f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=True)}\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.get("/v1/agent/runs/{job_id}/trace")
    def trace(job_id: int):
        try:
            return RuntimeBridge(db_path).trace(job_id)
        except RuntimeError as error:
            if str(error).startswith(f"cannot trace job #{job_id}: Query returned no rows"):
                raise HTTPException(404, "Job not found") from None
            raise HTTPException(500, "Runtime trace unavailable") from None

    @app.post("/v1/agent/reconcile")
    def reconcile(force: bool = False):
        return {"reconciled_run_ids": RuntimeBridge(db_path).reconcile(force=force)}

    return app
