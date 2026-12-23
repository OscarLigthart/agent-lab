"""LLM adapters. The agent loop depends only on the `LLM` type below, never on a provider.

Contract:
- An LLM is called as `llm(messages, tools)` and returns an async iterator of chunks:
  any number of {"type": "text", "text": str}, then at most one
  {"type": "tool_calls", "tool_calls": [OpenAI-format tool call, ...]}.
- `messages` and `tools` use the OpenAI Chat Completions format. That is the canonical format
  (it's what the database stores). An adapter for a provider with a different API translates
  to and from it internally, so the loop and the stored history never change.

To add a provider: write a function that returns an LLM, and teach `get_llm` its model ids.
"""

import functools
import os
from collections.abc import AsyncIterable, AsyncIterator, Callable

from openai import AsyncOpenAI

LLM = Callable[[list[dict], list[dict]], AsyncIterator[dict]]

DEFAULT_MODEL = os.environ.get("OPENAI_MODEL", "gpt-5-mini")


async def assemble_openai_stream(stream: AsyncIterable) -> AsyncIterator[dict]:
    """Turn OpenAI-style streamed chunks into contract chunks.

    Tool calls arrive in fragments keyed by `index`: the id and name come once, and the
    arguments string is split across many chunks. They are emitted together once the stream ends.
    """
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


def openai_compatible(model: str, base_url: str | None = None, api_key: str | None = None) -> LLM:
    """Any server that speaks the OpenAI Chat Completions API: OpenAI, Ollama, vLLM, Groq, ...

    `base_url`/`api_key` default to the SDK's env vars (OPENAI_BASE_URL, OPENAI_API_KEY).
    """

    @functools.cache
    def client() -> AsyncOpenAI:
        # Created on first use, so a missing key surfaces as a stream error, not a failed request.
        return AsyncOpenAI(base_url=base_url, api_key=api_key)

    async def llm(messages: list[dict], tools: list[dict]) -> AsyncIterator[dict]:
        stream = await client().chat.completions.create(
            model=model, messages=messages, tools=tools, stream=True
        )
        async for chunk in assemble_openai_stream(stream):
            yield chunk

    return llm


@functools.cache
def get_llm(model: str | None = None) -> LLM:
    """The one place a model id becomes an LLM. M3 adds provider prefixes such as "local/qwen3:8b"."""
    return openai_compatible(model or DEFAULT_MODEL)
