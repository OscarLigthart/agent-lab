import asyncio
import json

from fastapi.testclient import TestClient

from types import SimpleNamespace as NS

import pytest
from anthropic.types.beta import BetaMessage

from agent_lab import agent, db, llm, server
from agent_lab.llm import anthropic_messages, chat_completions
from agent_lab.sandbox.local import MAX_OUTPUT, LocalSandbox


@pytest.fixture(autouse=True)
def local_sandbox(monkeypatch):
    monkeypatch.setenv("SANDBOX_BACKEND", "local")  # HTTP tests must not boot VMs where KVM works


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


def test_turn_and_tool_call_limits(tmp_path):
    tid, sb = setup(tmp_path)
    call = [("c", json.dumps({"code": "print(1)"}))]
    events = collect(agent.run(tid, "loop", sb, fake_llm(call, call), max_turns=2))
    assert events[-1] == ("error", {"message": "stopped after 2 turns without a final answer"})

    two = [("a", json.dumps({"code": "print(1)"})), ("b", json.dumps({"code": "print(2)"}))]
    events = collect(agent.run(tid, "again", sb, fake_llm(two, "done"), max_tool_calls=1))
    done = [d for e, d in events if e == "tool.completed"]
    assert done[0]["stdout"] == "1\n" and "limit reached" in done[1]["error"]
    assert events[-1][0] == "message.completed"


def test_stop_keeps_partial_text(tmp_path):
    tid, sb = setup(tmp_path)

    async def slow(messages, tools):
        yield {"type": "text", "text": "Working on"}
        await asyncio.sleep(10)

    async def go():
        async def consume():
            async for _ in agent.run(tid, "hi", sb, slow):
                pass
        task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert db.get_messages(tid)[-1] == {"role": "assistant", "content": "Working on"}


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


def test_list_models(monkeypatch):
    for key in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_MODELS", "gpt-5-mini, gpt-5")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://127.0.0.1:9/v1")  # nothing listens: skipped
    assert asyncio.run(llm.list_models()) == ["openai/gpt-5-mini", "openai/gpt-5"]


def test_title_is_first_line_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RUNTIME_DIR", tmp_path)
    llm_ = fake_llm("ok")
    monkeypatch.setattr(server, "get_llm", lambda model=None, thinking=None: llm_)
    with TestClient(server.app) as client:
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


def test_assemble_stream_reads_reasoning_fields():
    def chunk(**delta):
        return NS(choices=[NS(delta=NS(**{"content": None, "tool_calls": None, **delta}))])

    async def stream():
        for c in (chunk(reasoning="Ollama, "), chunk(reasoning_content="vLLM"), chunk(content="hi")):
            yield c

    assert collect(chat_completions.assemble_stream(stream())) == [
        {"type": "reasoning", "text": "Ollama, "}, {"type": "reasoning", "text": "vLLM"}, {"type": "text", "text": "hi"}]


def test_reasoning_column_is_added_to_old_databases(tmp_path):
    import sqlite3
    old = sqlite3.connect(tmp_path / "old.db")
    old.executescript("CREATE TABLE messages (id INTEGER PRIMARY KEY, thread_id TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL);")
    old.close()
    db.connect(tmp_path / "old.db")
    assert "reasoning" in {r["name"] for r in db.conn.execute("PRAGMA table_info(messages)")}
    db.connect(tmp_path / "old.db")  # and again: the guard makes it a no-op


def test_assemble_stream_joins_tool_call_fragments():
    def chunk(content=None, calls=None):
        return NS(choices=[NS(delta=NS(content=content, tool_calls=calls))])

    def frag(index, id=None, name=None, args=None, extra=None):
        return NS(index=index, id=id, function=NS(name=name, arguments=args), extra_content=extra)

    async def stream():
        for c in [
            chunk("Let me "), chunk("check."),
            chunk(calls=[frag(0, "call_a", "execute_code", '{"co', {"google": {"thought_signature": "s"}})]),
            chunk(calls=[frag(1, "call_b", "execute_code", '{"code": "2"}')]),
            chunk(calls=[frag(0, args='de": "1"}')]),
            NS(choices=[]),  # usage-only chunk
        ]:
            yield c

    async def go():
        return [c async for c in chat_completions.assemble_stream(stream())]

    out = asyncio.run(go())
    assert out[:2] == [{"type": "text", "text": "Let me "}, {"type": "text", "text": "check."}]
    calls = out[2]["tool_calls"]
    assert [c["id"] for c in calls] == ["call_a", "call_b"]
    assert [json.loads(c["function"]["arguments"])["code"] for c in calls] == ["1", "2"]
    assert calls[0]["extra_content"] == {"google": {"thought_signature": "s"}} and "extra_content" not in calls[1]
    assert len(out) == 3


CALL = {"id": "c1", "type": "function", "function": {"name": "execute_code", "arguments": '{"code": "1"}'}}
HISTORY = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": None, "tool_calls": [CALL | {"extra_content": {"google": {"thought_signature": "s"}}},
                                                          {**CALL, "id": "c2"}]},
    {"role": "tool", "tool_call_id": "c1", "content": "{}"},
    {"role": "tool", "tool_call_id": "c2", "content": "{}"},
    {"role": "assistant", "content": "done", "_replay": {"provider": "anthropic", "content": [
        {"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": "done"}]}},
    {"role": "user", "content": "again"},
]


def test_to_chat_sends_only_known_fields():
    plain = chat_completions.to_chat(HISTORY)
    assert "_replay" not in plain[5] and all("extra_content" not in c for c in plain[2]["tool_calls"])
    gemini = chat_completions.to_chat(HISTORY, gemini=True)
    sigs = [c["extra_content"]["google"]["thought_signature"] for c in gemini[2]["tool_calls"]]
    assert sigs == ["s", "skip_thought_signature_validator"]
    assert HISTORY[5]["_replay"]  # the stored history is not mutated


def test_to_anthropic_converts_history():
    system, msgs = anthropic_messages.to_anthropic(HISTORY)
    assert system == "sys"
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant", "user"]
    assert [b["type"] for b in msgs[1]["content"]] == ["tool_use", "tool_use"]
    assert msgs[1]["content"][0]["input"] == {"code": "1"}
    assert [b["tool_use_id"] for b in msgs[2]["content"]] == ["c1", "c2"]  # one turn for parallel results
    assert msgs[3]["content"] == HISTORY[5]["_replay"]["content"]  # Claude's own turn, verbatim
    # a user message right after tool results joins their turn
    _, msgs = anthropic_messages.to_anthropic(HISTORY[:5] + [{"role": "user", "content": "x"}])
    assert [b["type"] for b in msgs[-1]["content"]] == ["tool_result", "tool_result", "text"]


def test_replay_drops_blocks_before_a_fallback():
    content = [{"type": "thinking"}, {"type": "text"}, {"type": "tool_use"}, {"type": "fallback"},
               {"type": "thinking"}, {"type": "tool_use"}]
    assert [b["type"] for b in anthropic_messages.replayable(content)] == ["text", "fallback", "thinking", "tool_use"]


def fake_anthropic(monkeypatch, *responses):
    """Stands in for AsyncAnthropic; records each request's kwargs."""
    requests, responses = [], list(responses)

    class Stream:
        def __init__(self, message):
            self.message = message

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def __aiter__(self):
            for b in self.message.content:
                if b.type == "text":
                    yield NS(type="content_block_delta", delta=NS(type="text_delta", text=b.text))
                elif b.type == "thinking":
                    yield NS(type="content_block_delta", delta=NS(type="thinking_delta", thinking=b.thinking))

        async def get_final_message(self):
            return self.message

    def stream(**kwargs):
        requests.append(kwargs)
        stop, content = responses.pop(0)
        return Stream(BetaMessage.model_validate({
            "id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-6", "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}))

    monkeypatch.setattr(anthropic_messages, "AsyncAnthropic", lambda: NS(beta=NS(messages=NS(stream=stream))))
    return requests


def test_anthropic_tool_round_trip_replays_thinking(tmp_path, monkeypatch):
    tid, sb = setup(tmp_path)
    thinking = {"type": "thinking", "thinking": "Run it to be sure.", "signature": "sig"}
    requests = fake_anthropic(
        monkeypatch,
        ("tool_use", [thinking, {"type": "tool_use", "id": "t1", "name": "execute_code", "input": {"code": "print(2)"}}]),
        ("end_turn", [{"type": "text", "text": "It's 2."}]),
    )
    events = collect(agent.run(tid, "1+1?", sb, anthropic_messages.anthropic_messages("claude-opus-5-6")))

    assert [e for e, _ in events] == ["reasoning.delta", "tool.started", "tool.completed", "message.delta", "message.completed"]
    assert events[0][1] == {"text": "Run it to be sure."} and events[2][1]["stdout"] == "2\n"
    first, second = requests
    assert first["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert first["tools"][0]["name"] == "execute_code" and "input_schema" in first["tools"][0]
    assert first["fallbacks"] == "default" and first["output_config"] == {"effort": "medium"}
    assert second["messages"][1]["content"][0] == thinking  # replayed verbatim
    stored = db.get_messages(tid)[1]
    assert "reasoning" not in stored and "created_at" not in stored  # what models see
    ui = db.get_messages(tid, for_ui=True)[1]  # what the UI sees
    assert ui["reasoning"] == "Run it to be sure." and ui["created_at"]
    assert stored["tool_calls"][0]["function"]["arguments"] == '{"code": "print(2)"}'
    assert "_replay" not in chat_completions.to_chat([stored])[0]  # still replays to OpenAI


def test_anthropic_refusal_raises(monkeypatch):
    fake_anthropic(monkeypatch, ("refusal", []))
    with pytest.raises(RuntimeError, match="declined"):
        collect(anthropic_messages.anthropic_messages("claude-opus-5-6")([{"role": "user", "content": "x"}], []))


def test_thinking_setting_maps_to_each_api(monkeypatch):
    sent = []

    async def create(**kwargs):
        sent.append(kwargs["reasoning_effort"])
        return None  # the stream; assemble_stream is faked below

    async def no_chunks():
        return
        yield

    monkeypatch.setattr(chat_completions, "AsyncOpenAI", lambda **_: NS(chat=NS(completions=NS(create=create))))
    monkeypatch.setattr(chat_completions, "assemble_stream", lambda stream: no_chunks())
    for thinking, off in [("off", "none"), ("off", "minimal"), ("high", "none")]:
        collect(chat_completions.chat_completions("m", thinking, off=off)([], []))
    assert sent == ["none", "minimal", "high"]

    requests = fake_anthropic(monkeypatch, ("end_turn", []))
    collect(anthropic_messages.anthropic_messages("claude-opus-5-6", "off")([{"role": "user", "content": "x"}], []))
    assert requests[0]["output_config"] == {"effort": "low"}  # Claude's thinking can't be turned off


def test_get_llm_resolves_provider_prefixes(monkeypatch):
    llm.get_llm.cache_clear()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        llm.get_llm("google/gemini-3.6-flash")
    with pytest.raises(ValueError, match="expected openai/"):
        llm.get_llm("gpt-5-mini")
    with pytest.raises(ValueError):
        llm.get_llm("openai/")
    assert llm.get_llm("local/qwen3:8b") is llm.get_llm("local/qwen3:8b")
