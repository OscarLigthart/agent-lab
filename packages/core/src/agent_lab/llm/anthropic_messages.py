"""Anthropic Messages protocol, through the official SDK."""

import functools
import json
from collections.abc import AsyncIterator

from anthropic import AsyncAnthropic

MAX_TOKENS = 64_000
# On a safety decline the API re-runs the request on a fallback model it picks, inside the same call.
FALLBACK_MODELS = {
    "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5",
    "claude-sonnet-5-6", "claude-sonnet-5-5",
}
STOPS = {"end_turn", "tool_use", "stop_sequence", "max_tokens"}


def to_anthropic(messages: list[dict]) -> tuple[str, list[dict]]:
    """OpenAI-format history -> (system, messages). Deterministic, so the history stays append-only,
    which Opus 5.6 checks. Claude's own turns replay verbatim from `_replay`."""
    system, out = [], []
    for m in messages:
        if m["role"] == "system":
            system.append(m["content"])
            continue
        if m["role"] == "assistant":
            replay = m.get("_replay") or {}
            if replay.get("provider") == "anthropic":
                content = replay["content"]
            else:  # written by another model
                content = [{"type": "text", "text": m["content"]}] if m.get("content") else []
                for c in m.get("tool_calls") or []:
                    try:
                        args = json.loads(c["function"]["arguments"])
                    except ValueError:
                        args = {}
                    content.append({"type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                                    "input": args if isinstance(args, dict) else {}})
            if content:
                out.append({"role": "assistant", "content": content})
            continue
        if m["role"] == "tool":
            block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
        else:
            block = {"type": "text", "text": m["content"]}
        if out and out[-1]["role"] == "user":  # parallel tool results share one user turn
            out[-1]["content"].append(block)
        else:
            out.append({"role": "user", "content": [block]})
    return "\n\n".join(system), out


def replayable(content: list[dict]) -> list[dict]:
    """After a mid-output fallback, the API wants the thinking and tool_use blocks before the last
    `fallback` block left out of the replay; the block itself stays where it was."""
    cut = max((i for i, b in enumerate(content) if b["type"] == "fallback"), default=-1)
    drop = {"thinking", "redacted_thinking", "tool_use"}
    return [b for i, b in enumerate(content) if i >= cut or b["type"] not in drop]


def anthropic_messages(model: str, thinking: str = "medium"):
    # Effort is set explicitly so it doesn't drift with the model's default. Thinking can't be turned
    # off on current Claude models, so "off" is the lowest effort.
    effort = "low" if thinking == "off" else thinking

    @functools.cache
    def client() -> AsyncAnthropic:  # reads ANTHROPIC_API_KEY or an `ant auth login` profile
        return AsyncAnthropic()

    async def llm(messages: list[dict], tools: list[dict]) -> AsyncIterator[dict]:
        system, history = to_anthropic(messages)
        fallback = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"} if model in FALLBACK_MODELS else {}
        # ponytail: no eager_input_streaming. The UI shows code only once the call is complete, so the
        # server's buffered validation of tool input is the safer trade.
        async with client().beta.messages.stream(
            model=model,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=history,
            tools=[{"name": t["function"]["name"], "description": t["function"]["description"],
                    "input_schema": t["function"]["parameters"]} for t in tools],
            output_config={"effort": effort},
            thinking={"type": "adaptive", "display": "summarized"},  # default "omitted" streams empty thinking
            cache_control={"type": "ephemeral"},  # the loop resends the whole history every turn
            **fallback,
        ) as stream:
            async for event in stream:
                if event.type == "content_block_delta" and event.delta.type == "text_delta":
                    yield {"type": "text", "text": event.delta.text}
                elif event.type == "content_block_delta" and event.delta.type == "thinking_delta" and event.delta.thinking:
                    yield {"type": "reasoning", "text": event.delta.thinking}
            final = await stream.get_final_message()

        content = replayable(final.to_dict(mode="json")["content"])
        calls = [b for b in content if b["type"] == "tool_use"]
        if final.stop_reason == "refusal":
            raise RuntimeError(f"{model} declined the request ({getattr(final.stop_details, 'category', None)})")
        if final.stop_reason not in STOPS or (final.stop_reason == "max_tokens" and calls):
            raise RuntimeError(f"{model} stopped early: {final.stop_reason}")
        yield {"type": "replay", "replay": {"provider": "anthropic", "content": content}}
        if final.stop_reason == "tool_use":
            yield {"type": "tool_calls", "tool_calls": [
                {"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                for b in calls
            ]}

    return llm
