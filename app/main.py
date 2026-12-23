"""HTTP API + SSE. Run: uvicorn app.main:app"""

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints

from app import agent, db
from app.llm import get_llm
from app.sandbox import Sandbox, get_sandbox

log = logging.getLogger(__name__)

RUNTIME_DIR = Path(os.environ.get("RUNTIME_DIR", "runtime"))
DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"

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


@app.post("/api/threads", status_code=201)
def create_thread():
    return db.create_thread()


@app.get("/api/threads")
def list_threads():
    return db.list_threads()


@app.get("/api/threads/{thread_id}")
def get_thread(thread_id: str):
    return {**_thread_or_404(thread_id), "messages": db.get_messages(thread_id)}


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
    running.add(thread_id)

    async def stream():
        try:
            async for event, data in agent.run(thread_id, body.content, sandbox, get_llm()):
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
    app.mount("/", StaticFiles(directory=DIST, html=True), name="frontend")
