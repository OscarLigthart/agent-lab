"""HTTP API + SSE, and the built UI. Run: agent-lab (or uvicorn agent_lab_server.app:app)"""

import functools
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StringConstraints

from agent_lab import agent
from agent_lab.llm import DEFAULT_MODEL, get_llm, list_models
from agent_lab.sandbox import Sandbox, get_sandbox
from agent_lab_server import db

log = logging.getLogger(__name__)

RUNTIME_DIR = Path(os.environ.get("RUNTIME_DIR", "runtime"))
# The built UI ships inside the package. UI_DIST overrides it: the Docker image keeps its copy outside the
# source tree, so Compose can mount the source for hot reload without hiding the UI.
DIST = Path(os.environ.get("UI_DIST") or Path(__file__).resolve().parent / "ui" / "dist")

sandbox: Sandbox
running: set[str] = set()  # threads with an agent run in flight


@asynccontextmanager
async def lifespan(_: FastAPI):
    global sandbox
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    db.connect(RUNTIME_DIR / "agent-lab.db")
    sandbox = get_sandbox(RUNTIME_DIR)
    yield


app = FastAPI(lifespan=lifespan)


class NewMessage(BaseModel):
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100_000)]


class Settings(BaseModel):
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=200)]
    max_turns: Annotated[int, Field(ge=1, le=100)]
    max_tool_calls: Annotated[int, Field(ge=0, le=500)]
    thinking: Literal["off", "low", "medium", "high"] = "medium"


def current_settings() -> dict:
    """Env defaults, overridden by whatever was saved from the UI."""
    defaults = {"model": DEFAULT_MODEL, "max_turns": agent.MAX_TURNS, "max_tool_calls": agent.MAX_TOOL_CALLS, "thinking": "medium"}
    return {**defaults, **db.get_settings()}


def _thread_or_404(thread_id: str) -> dict:
    thread = db.get_thread(thread_id)
    if not thread:
        raise HTTPException(404, "thread not found")
    return thread


DEV_USER = {"id": "dev", "name": "Developer", "auth": "dev"}


@app.get("/api/me")
def me():
    # ponytail: fixed dev profile, no auth. The login module (PLAN.md M8) replaces this.
    return DEV_USER


@app.get("/api/models")
async def models():
    return await list_models()


@app.get("/api/settings")
def get_settings():
    return {**current_settings(), "sandbox": sandbox.name}  # read-only: chosen at startup


@app.put("/api/settings")
def put_settings(body: Settings):
    try:
        get_llm(body.model, body.thinking)  # rejects an unknown provider, or Google without a key
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))
    db.save_settings(body.model_dump())
    return {**body.model_dump(), "sandbox": sandbox.name}


@app.post("/api/threads", status_code=201)
def create_thread():
    return db.create_thread()


@app.get("/api/threads")
def list_threads():
    return db.list_threads()


@app.get("/api/threads/{thread_id}")
def get_thread(thread_id: str):
    return {**_thread_or_404(thread_id), "messages": db.get_messages(thread_id, for_ui=True)}


@app.delete("/api/threads/{thread_id}", status_code=204)
async def delete_thread(thread_id: str):
    _thread_or_404(thread_id)
    if thread_id in running:
        raise HTTPException(409, "agent is running")
    await sandbox.destroy(thread_id)
    db.delete_thread(thread_id)


@app.post("/api/threads/{thread_id}/messages")
async def send_message(thread_id: str, body: NewMessage):
    thread = _thread_or_404(thread_id)
    if thread_id in running:
        raise HTTPException(409, "agent is already running for this thread")
    if thread["title"] is None:
        first_line = body.content.splitlines()[0]
        db.set_title(thread_id, first_line if len(first_line) <= 60 else first_line[:59].rstrip() + "…")
    settings = current_settings()  # fixed for this run; a change applies from the next message
    running.add(thread_id)

    async def stream():
        try:
            llm = get_llm(settings["model"], settings["thinking"])
            db.add_message(thread_id, {"role": "user", "content": body.content})
            save = functools.partial(db.add_message, thread_id)  # save(message, reasoning)
            runner = agent.run(thread_id, db.get_messages(thread_id), sandbox, llm, save,
                               settings["max_turns"], settings["max_tool_calls"])
            async for event, data in runner:
                yield f"event: {event}\ndata: {json.dumps(data)}\n\n"
        except Exception as e:
            log.exception("agent run failed")
            yield f"event: error\ndata: {json.dumps({'message': str(e)})}\n\n"
        finally:
            running.discard(thread_id)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


if DIST.is_dir():
    app.mount("/", StaticFiles(directory=DIST, html=True), name="ui")
