import asyncio
import json

from fastapi.testclient import TestClient

from types import SimpleNamespace as NS

from app import agent, db, llm, main
from app.sandbox.local import MAX_OUTPUT, LocalSandbox


def fake_llm(*turns):
    """Each turn is either a string (final answer) or a list of (call_id, raw_arguments)."""
    turns = list(turns)

    async def fake(messages, tools):
        assert [t["function"]["name"] for t in tools] == ["execute_code"]
        turn = turns.pop(0)
        if isinstance(turn, str):
            yield {"type": "text", "text": turn}
        else:
            yield {"type": "tool_calls", "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "execute_code", "arguments": args}}
                for cid, args in turn
            ]}

    return fake


def collect(gen):
    async def go():
        return [e async for e in gen]
    return asyncio.run(go())


def setup(tmp_path):
    db.connect(":memory:")
    return db.create_thread()["id"], LocalSandbox(tmp_path)


def test_tool_call_then_answer(tmp_path):
    tid, sb = setup(tmp_path)
    llm = fake_llm([("c1", json.dumps({"code": "print(6*7)"}))], "It's 42.")
    events = collect(agent.run(tid, "what is 6*7?", sb, llm))

    assert [e for e, _ in events] == ["tool.started", "tool.completed", "message.delta", "message.completed"]
    done = events[1][1]
    assert done["stdout"] == "42\n" and done["exit_code"] == 0 and not done["timed_out"]

    roles = [m["role"] for m in db.get_messages(tid)]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert json.loads(db.get_messages(tid)[2]["content"])["stdout"] == "42\n"


def test_bad_arguments_go_back_to_llm(tmp_path):
    tid, sb = setup(tmp_path)
    events = collect(agent.run(tid, "hi", sb, fake_llm([("c1", "{not json")], "sorry")))
    assert "invalid tool call" in events[1][1]["error"]
    assert events[-1][0] == "message.completed"


def test_max_iterations(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "MAX_ITERATIONS", 2)
    tid, sb = setup(tmp_path)
    call = [("c", json.dumps({"code": "pass"}))]
    events = collect(agent.run(tid, "loop", sb, fake_llm(call, call)))
    assert events[-1][0] == "error"


def test_files_persist_per_thread(tmp_path):
    sb = LocalSandbox(tmp_path)
    asyncio.run(sb.execute("a", "open('f','w').write('x')", 5))
    assert asyncio.run(sb.execute("a", "print(open('f').read())", 5))["stdout"] == "x\n"
    assert asyncio.run(sb.execute("b", "import os; print(os.path.exists('f'))", 5))["stdout"] == "False\n"


def test_timeout_and_output_cap(tmp_path):
    sb = LocalSandbox(tmp_path)
    r = asyncio.run(sb.execute("t", "print('before', flush=True)\nimport time; time.sleep(10)", 0.5))
    assert r["timed_out"] and r["exit_code"] != 0 and r["stdout"] == "before\n"

    r = asyncio.run(sb.execute("t", f"print('x' * {MAX_OUTPUT * 3})", 10))
    assert r["truncated"] and len(r["stdout"]) == MAX_OUTPUT and r["exit_code"] == 0


def test_no_host_secrets_in_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    r = asyncio.run(LocalSandbox(tmp_path).execute("e", "import os; print(os.environ.get('OPENAI_API_KEY'))", 5))
    assert r["stdout"] == "None\n"


def test_close_dangling_tool_calls():
    history = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}, {"id": "b"}]},
        {"role": "tool", "tool_call_id": "a", "content": "{}"},
        {"role": "user", "content": "again"},
    ]
    fixed = agent.close_dangling_tool_calls(history)
    assert [m.get("tool_call_id") for m in fixed] == [None, None, "a", "b", None]


def test_http_sse_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "RUNTIME_DIR", tmp_path)
    llm_ = fake_llm([("c1", json.dumps({"code": "print(1)"}))], "done")
    monkeypatch.setattr(main, "get_llm", lambda model=None: llm_)
    with TestClient(main.app) as client:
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


def test_title_is_first_line_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "RUNTIME_DIR", tmp_path)
    llm_ = fake_llm("ok")
    monkeypatch.setattr(main, "get_llm", lambda model=None: llm_)
    with TestClient(main.app) as client:
        tid = client.post("/api/threads").json()["id"]
        client.post(f"/api/threads/{tid}/messages", json={"content": "x" * 80 + "\nsecond line"})
        title = client.get(f"/api/threads/{tid}").json()["title"]
        assert title == "x" * 59 + "…"


def test_models_are_interchangeable_mid_thread(tmp_path):
    """Model A runs a tool; model B continues the same thread from the stored history."""
    tid, sb = setup(tmp_path)
    collect(agent.run(tid, "first", sb, fake_llm([("a1", json.dumps({"code": "print(1)"}))], "A done")))

    seen = []

    async def model_b(messages, tools):
        seen.extend(messages)
        yield {"type": "text", "text": "B here"}

    events = collect(agent.run(tid, "second", sb, model_b))
    assert events[-1][0] == "message.completed"
    assert [m["role"] for m in seen] == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert db.get_messages(tid)[-1] == {"role": "assistant", "content": "B here"}


def test_assemble_openai_stream_joins_tool_call_fragments():
    def chunk(content=None, calls=None):
        return NS(choices=[NS(delta=NS(content=content, tool_calls=calls))])

    def frag(index, id=None, name=None, args=None):
        return NS(index=index, id=id, function=NS(name=name, arguments=args))

    async def stream():
        for c in [
            chunk("Let me "), chunk("check."),
            chunk(calls=[frag(0, "call_a", "execute_code", '{"co')]),
            chunk(calls=[frag(1, "call_b", "execute_code", '{"code": "2"}')]),
            chunk(calls=[frag(0, args='de": "1"}')]),
            NS(choices=[]),  # usage-only chunk
        ]:
            yield c

    async def go():
        return [c async for c in llm.assemble_openai_stream(stream())]

    out = asyncio.run(go())
    assert out[:2] == [{"type": "text", "text": "Let me "}, {"type": "text", "text": "check."}]
    calls = out[2]["tool_calls"]
    assert [c["id"] for c in calls] == ["call_a", "call_b"]
    assert [json.loads(c["function"]["arguments"])["code"] for c in calls] == ["1", "2"]
    assert len(out) == 3
