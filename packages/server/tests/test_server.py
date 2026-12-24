"""The HTTP API, SSE stream, settings and database. The loop's own tests are in packages/core."""

import json

import pytest
from fastapi.testclient import TestClient

from agent_lab import agent, llm
from agent_lab_server import app as server, db


@pytest.fixture(autouse=True)
def local_sandbox(monkeypatch):
    monkeypatch.setenv("SANDBOX_BACKEND", "local")  # HTTP tests must not boot VMs where KVM works


def fake_llm(*turns):
    """Each turn is either a string (final answer) or a list of (call_id, raw_arguments)."""
    turns = list(turns)

    async def fake(messages, tools):
        turn = turns.pop(0)
        if isinstance(turn, str):
            yield {"type": "text", "text": turn}
        else:
            yield {"type": "tool_calls", "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "execute_code", "arguments": args}}
                for cid, args in turn
            ]}

    return fake


def test_http_sse_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RUNTIME_DIR", tmp_path)
    llm_ = fake_llm([("c1", json.dumps({"code": "print(1)"}))], "done")
    monkeypatch.setattr(server, "get_llm", lambda model=None, thinking=None: llm_)
    with TestClient(server.app) as client:
        assert client.get("/api/me").json()["auth"] == "dev"
        tid = client.post("/api/threads").json()["id"]
        with client.stream("POST", f"/api/threads/{tid}/messages", json={"content": "run it"}) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            body = "".join(r.iter_text())
        assert body.count("event: ") == 4 and "event: message.completed" in body

        thread = client.get(f"/api/threads/{tid}").json()
        assert thread["title"] == "run it" and len(thread["messages"]) == 4
        assert client.post(f"/api/threads/{tid}/messages", json={"content": "  \n "}).status_code == 422
        assert client.delete(f"/api/threads/{tid}").status_code == 204
        assert client.get(f"/api/threads/{tid}").status_code == 404


def test_settings_apply_to_the_next_run(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RUNTIME_DIR", tmp_path)
    with TestClient(server.app) as client:
        settings = client.get("/api/settings").json()
        assert settings["model"] == llm.DEFAULT_MODEL and settings["max_turns"] == agent.MAX_TURNS
        assert client.put("/api/settings", json={**settings, "model": "gpt-5-mini"}).status_code == 400
        assert client.put("/api/settings", json={**settings, "max_turns": 0}).status_code == 422
        assert settings["thinking"] == "medium"
        assert client.put("/api/settings", json={**settings, "thinking": "max"}).status_code == 422
        new = {"model": "local/qwen3:8b", "max_turns": 1, "max_tool_calls": 3, "thinking": "off"}
        assert client.put("/api/settings", json=new).json() == {**new, "sandbox": "local"}
        assert client.get("/api/settings").json() == {**new, "sandbox": "local"}

        used = []
        monkeypatch.setattr(server, "get_llm", lambda model, thinking: used.append((model, thinking)) or fake_llm(
            [("c1", json.dumps({"code": "print(1)"}))]))
        tid = client.post("/api/threads").json()["id"]
        body = client.post(f"/api/threads/{tid}/messages", json={"content": "go"}).text
        assert used == [("local/qwen3:8b", "off")] and "stopped after 1 turns" in body


def test_title_is_first_line_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RUNTIME_DIR", tmp_path)
    llm_ = fake_llm("ok")
    monkeypatch.setattr(server, "get_llm", lambda model=None, thinking=None: llm_)
    with TestClient(server.app) as client:
        tid = client.post("/api/threads").json()["id"]
        client.post(f"/api/threads/{tid}/messages", json={"content": "x" * 80 + "\nsecond line"})
        title = client.get(f"/api/threads/{tid}").json()["title"]
        assert title == "x" * 59 + "…"


def test_reasoning_column_is_added_to_old_databases(tmp_path):
    import sqlite3
    old = sqlite3.connect(tmp_path / "old.db")
    old.executescript("CREATE TABLE messages (id INTEGER PRIMARY KEY, thread_id TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL);")
    old.close()
    db.connect(tmp_path / "old.db")
    assert "reasoning" in {r["name"] for r in db.conn.execute("PRAGMA table_info(messages)")}
    db.connect(tmp_path / "old.db")  # and again: the guard makes it a no-op



def test_reasoning_and_times_are_stored_beside_the_message():
    db.connect(":memory:")
    tid = db.create_thread()["id"]
    db.add_message(tid, {"role": "assistant", "content": "hi"}, "Thought about it.")
    assert db.get_messages(tid) == [{"role": "assistant", "content": "hi"}]  # what models see
    ui = db.get_messages(tid, for_ui=True)[0]  # what the UI sees
    assert ui["reasoning"] == "Thought about it." and ui["created_at"]
