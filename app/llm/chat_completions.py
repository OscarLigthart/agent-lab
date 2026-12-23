"""OpenAI Chat Completions protocol: OpenAI, local servers (Ollama, vLLM, llama-server) and Gemini's
OpenAI-compatible endpoint."""

import functools
from collections.abc import AsyncIterable, AsyncIterator

from openai import AsyncOpenAI

FIELDS = ("role", "content", "tool_calls", "tool_call_id")
# Gemini 3+ rejects a replayed function call without its thought signature. Calls made by other models
# have none, and Google documents this value for that case.
SKIP_SIGNATURE = {"google": {"thought_signature": "skip_thought_signature_validator"}}


def to_chat(messages: list[dict], gemini: bool = False) -> list[dict]:
    """Keep only the fields this API knows. OpenAI rejects unknown ones such as `_replay`."""
    out = []
    for m in messages:
        m = {k: m[k] for k in FIELDS if k in m}
        if m.get("tool_calls"):
            m["tool_calls"] = [
                {"id": c["id"], "type": "function", "function": c["function"]}
                | ({"extra_content": c.get("extra_content") or SKIP_SIGNATURE} if gemini else {})
                for c in m["tool_calls"]
            ]
        out.append(m)
    return out


async def assemble_stream(stream: AsyncIterable) -> AsyncIterator[dict]:
    """Streamed tool calls arrive in fragments keyed by index; emit them whole at the end."""
    calls: dict[int, dict] = {}
    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if delta.content:
            yield {"type": "text", "text": delta.content}
        for tc in delta.tool_calls or []:
            call = calls.setdefault(tc.index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if tc.id:
                call["id"] = tc.id
            if tc.function and tc.function.name:
                call["function"]["name"] = tc.function.name
            if tc.function and tc.function.arguments:
                call["function"]["arguments"] += tc.function.arguments
            if extra := getattr(tc, "extra_content", None):  # Gemini's thought signature
                call["extra_content"] = extra
    if calls:
        yield {"type": "tool_calls", "tool_calls": [calls[i] for i in sorted(calls)]}


def chat_completions(model: str, base_url: str | None = None, api_key: str | None = None, gemini: bool = False):
    """base_url and api_key default to the SDK's OPENAI_BASE_URL and OPENAI_API_KEY."""

    @functools.cache
    def client() -> AsyncOpenAI:  # created on first use, so a missing key becomes an SSE error
        return AsyncOpenAI(base_url=base_url, api_key=api_key)

    async def llm(messages: list[dict], tools: list[dict]) -> AsyncIterator[dict]:
        stream = await client().chat.completions.create(
            model=model, messages=to_chat(messages, gemini), tools=tools, stream=True
        )
        async for chunk in assemble_stream(stream):
            yield chunk

    return llm
