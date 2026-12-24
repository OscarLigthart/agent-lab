"""LLM adapters, one module per wire protocol. The agent loop depends only on the `LLM` type below.

Contract: llm(messages, tools) yields {"type": "text", "text"} and {"type": "reasoning", "text"}
chunks (the model's thinking, for display only: never sent back), then optionally one
{"type": "replay", "replay": {...}} and at most one {"type": "tool_calls", "tool_calls": [...]}.

messages, tools and tool_calls are in OpenAI Chat Completions format: that's what the database stores.
Replay data is the provider's raw output that its API needs back verbatim (Anthropic thinking blocks);
the loop stores it under the assistant message's `_replay` key. Each adapter sends only the fields its
own API knows, so history written under one model replays to any other.
"""

import functools
import logging
import os
from collections.abc import AsyncIterator, Callable

log = logging.getLogger(__name__)

LLM = Callable[[list[dict], list[dict]], AsyncIterator[dict]]

DEFAULT_MODEL = os.environ.get("DEFAULT_MODEL", "openai/gpt-5-mini")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
# Hosted providers list hundreds of models, most not chat models, so they're offered from an allowlist.
ALLOWLISTS = {  # provider: (key that enables it, env var with the list, default list)
    "openai": ("OPENAI_API_KEY", "OPENAI_MODELS", "gpt-5-mini,gpt-5"),
    "anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_MODELS", "claude-opus-5-6,claude-sonnet-5-6"),
    "google": ("GEMINI_API_KEY", "GEMINI_MODELS", "gemini-3.6-flash"),
}


def local_url() -> str:
    return os.environ.get("LOCAL_LLM_URL", "http://localhost:11434/v1")


async def list_models() -> list[str]:
    """Model ids usable right now: allowlists of the providers with a key, plus whatever the local
    server has pulled. An unreachable local server is skipped."""
    from openai import AsyncOpenAI

    ids = [
        f"{provider}/{name.strip()}"
        for provider, (key, var, default) in ALLOWLISTS.items() if os.environ.get(key)
        for name in os.environ.get(var, default).split(",") if name.strip()
    ]
    client = AsyncOpenAI(base_url=local_url(), api_key=os.environ.get("LOCAL_LLM_KEY", "local"), timeout=3, max_retries=0)
    try:
        ids += [f"local/{m.id}" async for m in client.models.list()]
    except Exception as e:
        log.info("no local models from %s: %s", local_url(), e)
    return ids


@functools.cache
def get_llm(model: str | None = None, thinking: str = "medium") -> LLM:
    """Model ids are `provider/model`, e.g. `anthropic/claude-opus-5-6` or `local/qwen3:8b`.
    thinking (off, low, medium or high) is how hard it thinks; each adapter maps it to its API."""
    from agent_lab.llm.anthropic_messages import anthropic_messages
    from agent_lab.llm.chat_completions import chat_completions

    provider, _, name = (model or DEFAULT_MODEL).partition("/")
    match provider if name else None:
        case "openai":
            return chat_completions(name, thinking, off="minimal")  # gpt-5 can't go lower
        case "local":
            return chat_completions(name, thinking, base_url=local_url(), api_key=os.environ.get("LOCAL_LLM_KEY", "local"))
        case "google":
            if not (key := os.environ.get("GEMINI_API_KEY")):  # else the SDK would send OPENAI_API_KEY
                raise RuntimeError("GEMINI_API_KEY is not set")
            return chat_completions(name, thinking, base_url=GEMINI_URL, api_key=key, gemini=True)
        case "anthropic":
            return anthropic_messages(name, thinking)
    raise ValueError(f"model {model or DEFAULT_MODEL!r}: expected openai/, local/, google/ or anthropic/<model>")
