"""Agent loop: LLM call -> optional tool calls -> repeat until a final answer."""

import functools
import json
import logging
import os
from collections.abc import AsyncIterator, Callable

from openai import AsyncOpenAI

from app import db
from app.sandbox import Sandbox

log = logging.getLogger(__name__)

MODEL = os.environ.get("OPENAI_MODEL", "gpt-5-mini")
MAX_ITERATIONS = int(os.environ.get("MAX_ITERATIONS", "10"))
EXEC_TIMEOUT = float(os.environ.get("EXEC_TIMEOUT", "30"))

SYSTEM = {
    "role": "system",
    "content": (
        "You are a helpful assistant with a Python sandbox. Use the execute_code tool whenever running "
        "code gives a better answer than reasoning alone. Only printed output is returned to you. "
        "Files in the working directory persist across calls within this conversation; "
        "variables do not, so each call must be self-contained."
    ),
}

TOOLS = [{
    "type": "function",
    "function": {
        "name": "execute_code",
        "description": "Run a Python 3 script and return its stdout, stderr and exit code.",
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string", "description": "Python source to run."}},
            "required": ["code"],
            "additionalProperties": False,
        },
    },
}]

# An LLM is an async generator of {"type": "text", "text"} chunks, then at most one
# {"type": "tool_calls", "tool_calls": [...]} carrying OpenAI-format tool calls.
LLM = Callable[[list[dict]], AsyncIterator[dict]]
Event = tuple[str, dict]


@functools.cache
def _client() -> AsyncOpenAI:
    return AsyncOpenAI()


async def openai_llm(messages: list[dict]) -> AsyncIterator[dict]:
    stream = await _client().chat.completions.create(
        model=MODEL, messages=messages, tools=TOOLS, stream=True
    )
    calls: dict[int, dict] = {}
    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if delta.content:
            yield {"type": "text", "text": delta.content}
        for tc in delta.tool_calls or []:
            call = calls.setdefault(
                tc.index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
            )
            if tc.id:
                call["id"] = tc.id
            if tc.function and tc.function.name:
                call["function"]["name"] = tc.function.name
            if tc.function and tc.function.arguments:
                call["function"]["arguments"] += tc.function.arguments
    if calls:
        yield {"type": "tool_calls", "tool_calls": [calls[i] for i in sorted(calls)]}


def close_dangling_tool_calls(history: list[dict]) -> list[dict]:
    """A run cut off mid-tool-call (client disconnect, crash) leaves tool_calls without results,
    which the API rejects. Fill the gaps with an 'interrupted' result."""
    out: list[dict] = []
    pending: list[str] = []

    def flush() -> None:
        out.extend(
            {"role": "tool", "tool_call_id": i, "content": json.dumps({"error": "interrupted"})}
            for i in pending
        )
        pending.clear()

    for m in history:
        if m["role"] == "tool":
            if m["tool_call_id"] in pending:
                pending.remove(m["tool_call_id"])
        else:
            flush()
        out.append(m)
        if m.get("tool_calls"):
            pending.extend(c["id"] for c in m["tool_calls"])
    flush()
    return out


def _parse_code(call: dict) -> str:
    if call["function"]["name"] != "execute_code":
        raise ValueError(f"unknown tool {call['function']['name']!r}")
    code = json.loads(call["function"]["arguments"])["code"]
    if not isinstance(code, str):
        raise TypeError("'code' must be a string")
    return code


async def run(thread_id: str, user_text: str, sandbox: Sandbox, llm: LLM | None = None) -> AsyncIterator[Event]:
    llm = llm or openai_llm
    db.add_message(thread_id, {"role": "user", "content": user_text})
    history = close_dangling_tool_calls(db.get_messages(thread_id))

    for _ in range(MAX_ITERATIONS):
        text, tool_calls = "", []
        async for chunk in llm([SYSTEM, *history]):
            if chunk["type"] == "text":
                text += chunk["text"]
                yield "message.delta", {"text": chunk["text"]}
            else:
                tool_calls = chunk["tool_calls"]

        assistant = {"role": "assistant", "content": text or None}
        if tool_calls:
            assistant["tool_calls"] = tool_calls
        db.add_message(thread_id, assistant)
        history.append(assistant)

        if not tool_calls:
            yield "message.completed", {}
            return

        for call in tool_calls:
            try:
                code, error = _parse_code(call), None
            except (ValueError, KeyError, TypeError) as e:  # JSONDecodeError is a ValueError
                code, error = call["function"]["arguments"], f"invalid tool call: {e}"
            yield "tool.started", {"call_id": call["id"], "code": code}

            if error:
                result = {"error": error}
            else:
                try:
                    result = await sandbox.execute(thread_id, code, EXEC_TIMEOUT)
                except Exception as e:
                    log.exception("sandbox execute failed")
                    result = {"error": f"sandbox failure: {e}"}

            tool_msg = {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)}
            db.add_message(thread_id, tool_msg)
            history.append(tool_msg)
            yield "tool.completed", {"call_id": call["id"], **result}

    yield "error", {"message": f"stopped after {MAX_ITERATIONS} iterations without a final answer"}
