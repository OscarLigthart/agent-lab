"""LLM adapters, one module per wire protocol. The agent loop depends only on the `LLM` type below.

Contract: llm(messages, tools) yields {"type": "text", "text"} chunks, then optionally one
{"type": "replay", "replay": {...}} and at most one {"type": "tool_calls", "tool_calls": [...]}.

messages, tools and tool_calls are in OpenAI Chat Completions format: that's what the database stores.
Replay data is the provider's raw output that its API needs back verbatim (Anthropic thinking blocks);
the loop stores it under the assistant message's `_replay` key. Each adapter sends only the fields its
own API knows, so history written under one model replays to any other.
"""

import functools
import os
from collections.abc import AsyncIterator, Callable

LLM = Callable[[list[dict], list[dict]], AsyncIterator[dict]]

DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", "openai/gpt-5-mini")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


@functools.cache
def get_llm(model: str | None = None) -> LLM:
    """Model ids are `provider/model`, e.g. `anthropic/claude-opus-5-6` or `local/qwen3:8b`."""
    from app.llm.anthropic_messages import anthropic_messages
    from app.llm.chat_completions import chat_completions

    provider, _, name = (model or DEFAULT_MODEL).partition("/")
    match provider:
        case "openai":
            return chat_completions(name)
        case "local":
            url = os.environ.get("LOCAL_LLM_URL", "http://localhost:11434/v1")
            return chat_completions(name, base_url=url, api_key=os.environ.get("LOCAL_LLM_KEY", "local"))
        case "google":
            if not (key := os.environ.get("GEMINI_API_KEY")):  # else the SDK would send OPENAI_API_KEY
                raise RuntimeError("GEMINI_API_KEY is not set")
            return chat_completions(name, base_url=GEMINI_URL, api_key=key, gemini=True)
        case "anthropic":
            return anthropic_messages(name)
    raise ValueError(f"model {model or DEFAULT_MODEL!r}: expected openai/, local/, google/ or anthropic/<model>")
