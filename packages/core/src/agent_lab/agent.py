"""Agent loop: LLM call -> optional tool calls -> repeat until a final answer.

Model-agnostic: the LLM is a parameter (see llm/__init__.py for the contract). Storage-agnostic: the
caller passes the history in and gets every new message back through `save`."""

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable

from agent_lab.llm import LLM
from agent_lab.sandbox import Sandbox

log = logging.getLogger(__name__)

MAX_TURNS = int(os.environ.get("MAX_TURNS", "10"))  # model calls per message
MAX_TOOL_CALLS = int(os.environ.get("MAX_TOOL_CALLS", "20"))  # code executions per message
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

Event = tuple[str, dict]
# save(message, reasoning): called with each message the run adds, in order. reasoning is the model's
# thinking for an assistant message, for display only; keep it out of what goes back to a model.
Save = Callable[[dict, str | None], None]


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


async def run(
    thread_id: str, history: list[dict], sandbox: Sandbox, llm: LLM, save: Save,
    max_turns: int = MAX_TURNS, max_tool_calls: int = MAX_TOOL_CALLS,
) -> AsyncIterator[Event]:
    """One answer to the conversation so far. history ends with the new user message, already stored
    by the caller. thread_id picks the sandbox workspace."""
    history = close_dangling_tool_calls(history)
    calls_left = max_tool_calls

    for _ in range(max_turns):
        text, reasoning, tool_calls, replay = "", "", [], None
        try:
            async for chunk in llm([SYSTEM, *history], TOOLS):
                if chunk["type"] == "text":
                    text += chunk["text"]
                    yield "message.delta", {"text": chunk["text"]}
                elif chunk["type"] == "reasoning":
                    reasoning += chunk["text"]
                    yield "reasoning.delta", {"text": chunk["text"]}
                elif chunk["type"] == "replay":
                    replay = chunk["replay"]
                else:
                    tool_calls = chunk["tool_calls"]
        except asyncio.CancelledError:  # stopped (client disconnected): keep the text already shown
            if text:
                save({"role": "assistant", "content": text}, reasoning or None)
            raise

        assistant = {"role": "assistant", "content": text or None}
        if tool_calls:
            assistant["tool_calls"] = tool_calls
        if replay:
            assistant["_replay"] = replay
        save(assistant, reasoning or None)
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
            elif calls_left <= 0:  # the model sees this and can still answer with what it has
                result = {"error": f"tool call limit reached ({max_tool_calls} per message), answer without code"}
            else:
                calls_left -= 1
                try:
                    result = await sandbox.execute(thread_id, code, EXEC_TIMEOUT)
                except Exception as e:
                    log.exception("sandbox execute failed")
                    result = {"error": f"sandbox failure: {e}"}

            tool_msg = {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)}
            save(tool_msg, None)
            history.append(tool_msg)
            yield "tool.completed", {"call_id": call["id"], **result}

    yield "error", {"message": f"stopped after {max_turns} turns without a final answer"}
