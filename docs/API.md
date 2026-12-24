# HTTP API

This is the FastAPI app in `packages/server/src/agent_lab_server/app.py`, as built today (phase 1 + the dev profile). For how it fits
together, see [ARCHITECTURE.md](ARCHITECTURE.md). For what's stored, see [DATA_MODEL.md](DATA_MODEL.md).

FastAPI also serves interactive docs generated from the code:

- **Swagger UI** at `/docs`;
- **ReDoc** at `/redoc`;
- **the OpenAPI schema** at `/openapi.json`.

Those are always in sync with the routes. This file adds what they can't show: the SSE event stream,
the error semantics, and the reasons behind them.

## Conventions

- **Base URL:** `http://127.0.0.1:8000` (Compose or native). In Vite development, use
  `http://localhost:5173`, which forwards `/api/*`.
- **Format:** JSON in and out, except the message endpoint, which responds with `text/event-stream`.
- **Ids:** thread ids are 32-character lowercase hex (uuid4).
- **Timestamps:** ISO 8601 in UTC, for example `2026-12-23T20:52:49.256355+00:00`.
- **Authentication:** none yet. Every request acts as the fixed dev profile (see `GET /api/me`). The
  login module in [PLAN.md](../PLAN.md) M8 adds session cookies.
- **Errors** use FastAPI's standard bodies:

  ```json
  {"detail": "thread not found"}
  ```

  Validation failures (`422`) list every problem:

  ```json
  {"detail": [{"type": "string_too_short", "loc": ["body", "content"],
               "msg": "String should have at least 1 character", "input": "", "ctx": {"min_length": 1}}]}
  ```

| Status | Meaning |
|---|---|
| `200` / `201` / `204` | OK / created / deleted, with no body |
| `404` | The thread doesn't exist |
| `409` | An agent run is already in flight for this thread |
| `422` | The request body failed validation |

## Endpoints

### `GET /api/me`

The current user. For now this is always the dev profile:

```json
{"id": "dev", "name": "Developer", "auth": "dev"}
```

`auth` says how the user was authenticated. `"dev"` means no login. The UI shows this on the profile
page.

### `GET /api/models` → `200`

Model ids that can be used right now, as `provider/model` strings:

```json
["openai/gpt-5-mini", "openai/gpt-5", "local/qwen3:8b"]
```

- Hosted providers appear only when their key is set, and list their allowlist (`OPENAI_MODELS`,
  `ANTHROPIC_MODELS`, `GEMINI_MODELS`). See the configuration table in
  [ARCHITECTURE.md](ARCHITECTURE.md#configuration).
- `local/` models are whatever `GET {LOCAL_LLM_URL}/models` returns at the time of the request, so a
  newly pulled model shows up with no restart. If the local server is unreachable, it's skipped.

### `GET /api/settings` → `200`

App-wide settings that apply to every run:

```json
{"model": "local/qwen3:8b", "max_turns": 10, "max_tool_calls": 20, "thinking": "medium", "sandbox": "firecracker"}
```

- `sandbox`: read-only, `"firecracker"` or `"local"`: the backend picked at startup (see
  `SANDBOX_BACKEND`). The UI warns when it's `local`, because that runs code without isolation.

- `model`: the model used for each run.
- `max_turns`: the most model calls in one run. When it's reached, the run ends with an `error` event.
- `max_tool_calls`: the most code executions in one run. Calls beyond that aren't run; each gets a
  `{"error": "tool call limit reached …"}` result, so the model can still answer.
- `thinking`: how hard the model thinks: `"off"`, `"low"`, `"medium"` or `"high"`. Chat Completions
  models get it as `reasoning_effort` ("off" is `none`, or `minimal` on OpenAI). Claude gets it as
  `effort`; its thinking can't be turned off, so "off" means `low`.

Until something is saved, the values come from `DEFAULT_MODEL`, `MAX_TURNS` and `MAX_TOOL_CALLS`,
and `thinking` is `"medium"`.

### `PUT /api/settings` → `200` | `400` | `422`

Replaces the settings. The body has the same shape as the `GET` response, with every field but
`sandbox` and `thinking` required (`sandbox` is ignored; `thinking` defaults to `"medium"`), and the
saved settings are returned.

- `422`: `max_turns` is outside 1–100, `max_tool_calls` is outside 0–500, or `thinking` isn't one
  of its four values.
- `400`: the model has an unknown provider or no name, or its provider needs a key that isn't set
  (Google). The model doesn't have to appear in `GET /api/models`.

Saved settings win over the env defaults until they're changed again. A run in flight keeps the
settings it started with.

### `POST /api/threads` → `201`

Creates an empty thread. There's no request body. `title` stays `null` until the first message.

```json
{"id": "e07366a1655e451bbfba0a804f701e47", "title": null,
 "created_at": "2026-12-23T20:52:49.256355+00:00", "updated_at": "2026-12-23T20:52:49.256355+00:00"}
```

### `GET /api/threads` → `200`

All threads, sorted with the most recently active first (`updated_at` descending). Each has the same
shape as above. There's no pagination yet.

### `GET /api/threads/{id}` → `200` | `404`

The thread plus its full message history, oldest first:

```json
{"id": "…", "title": "What is 2**100?", "created_at": "…", "updated_at": "…",
 "messages": [
   {"role": "user", "content": "What is 2**100?"},
   {"role": "assistant", "content": null, "tool_calls": [{"id": "call_1", "type": "function",
     "function": {"name": "execute_code", "arguments": "{\"code\": \"print(2**100)\"}"}}]},
   {"role": "tool", "tool_call_id": "call_1", "content": "{\"stdout\": \"1267650600228229401496703205376\\n\", …}"},
   {"role": "assistant", "content": "2**100 = 1267650600228229401496703205376"}
 ]}
```

- `messages` are returned as stored, in OpenAI Chat Completions format. Assistant messages may carry
  provider replay data (`_replay`, `extra_content`), which the UI ignores, and `reasoning` (the
  model's thinking, from its own column), which the UI shows. Every message also carries its
  `created_at` (ISO 8601, from its own column), so the UI can time the steps after a reload.
- A `tool` message's `content` is a JSON-encoded string holding the tool result.
- [DATA_MODEL.md](DATA_MODEL.md#message-shapes) defines every field.

### `DELETE /api/threads/{id}` → `204` | `404` | `409`

Destroys the thread's sandbox (its working directory), then deletes the thread and its messages.
Returns `409` while a run is in flight, so a sandbox is never deleted while code is running in it.

### `POST /api/threads/{id}/messages` → `200` (SSE) | `404` | `409` | `422`

Sends a user message and runs the agent until it gives a final answer.

```json
{"content": "Compute the first 20 Fibonacci numbers"}
```

**Validation:**

- Leading and trailing whitespace is stripped from `content`.
- The stripped `content` must be 1–100,000 characters, so whitespace-only input returns `422`.

**Before the stream starts:**

- If the thread has no title yet, it gets one: the first line of `content`, cut to 60 characters with
  `…`.
- The current settings are read (see `GET /api/settings`). They stay fixed for this run.
- The thread is marked as running. A second request for the same thread returns `409` until this run
  ends. Different threads can run at the same time.

**The response** is a `text/event-stream` that stays open for the whole run. See the next section.

**To stop a run,** close the connection (the UI aborts its `fetch`). The server cancels the run: text
streamed so far is saved as the assistant message, and running code is killed. There's no stop route.

To watch a run from the shell:

```sh
T=$(curl -s -X POST localhost:8000/api/threads | jq -r .id)
curl -N localhost:8000/api/threads/$T/messages -H 'Content-Type: application/json' -d '{"content":"print 2**100"}'
```

## Event stream

The message endpoint responds with SSE frames, one per event:

```
event: <name>
data: <one line of JSON>

```

It sends `Cache-Control: no-cache` and `X-Accel-Buffering: no`, so proxies pass frames through
straight away.

The browser's `EventSource` can't send a POST, so the UI reads the stream with `fetch()`
(`packages/server/src/agent_lab_server/ui/src/api.ts`).

| Event | Data | Sent |
|---|---|---|
| `reasoning.delta` | `{"text"}` | For each chunk of the model's thinking, when the model shares it (qwen3 on Ollama; Claude, as a summary). Concatenate them. Comes before that turn's text and tool calls. |
| `message.delta` | `{"text"}` | For each chunk of assistant text. Concatenate them. |
| `tool.started` | `{"call_id", "code"}` | Before a tool runs. For an invalid call, `code` is the raw argument string. |
| `tool.completed` | `{"call_id", "stdout", "stderr", "exit_code", "duration_ms", "truncated", "timed_out"}`, or `{"call_id", "error"}` | After the tool runs. `error` means the code never ran. |
| `message.completed` | `{}` | The model gave its final answer. **Terminal.** |
| `error` | `{"message"}` | Iteration limit reached, or a failure such as a missing API key. **Terminal.** |

**Ordering:**

- Zero or more `reasoning.delta`, then zero or more `message.delta`, then zero or more
  `tool.started` → `tool.completed` pairs, repeated once per agent turn.
- Exactly one terminal event ends the stream.

A typical run:

```
event: message.delta      data: {"text": "I'll compute that."}
event: tool.started       data: {"call_id": "call_1", "code": "print(2**100)"}
event: tool.completed     data: {"call_id": "call_1", "stdout": "1267650600228229401496703205376\n", "stderr": "", "exit_code": 0, "duration_ms": 21, "truncated": false, "timed_out": false}
event: message.delta      data: {"text": "2**100 = 1267650600228229401496703205376"}
event: message.completed  data: {}
```

**If the client disconnects,** the run is cancelled at its current step.

- Messages already written stay in the database.
- A tool call that never got a result reads as `{"error": "interrupted"}`, both to the model on its
  next turn and in the UI.

The events are typed in `packages/server/src/agent_lab_server/ui/src/events.ts` (`AgentEvent`). Change both sides together.

## Frontend routes

FastAPI serves the built UI from `packages/server/src/agent_lab_server/ui/dist` at `/`. API routes take precedence. The UI uses hash
routes, which never reach the server:

| Route | View |
|---|---|
| `/` or `/#` | New conversation: an empty, centered message box. The thread is created on the first send. |
| `/#<thread id>` | That thread |
| `/#profile` | Profile page |

## Planned

| Milestone | Change |
|---|---|
| M3 | `POST …/messages` accepts an optional `model` that overrides the setting for that thread, and responses include `threads.model` and each message's `model`. |
| M6 | `GET` and `DELETE /api/threads/{id}/sandbox`, and a `sandbox.status` event |
| M7 | A `tool.output` event that streams stdout and stderr while code runs |
| M8 | `POST /api/auth/login` and `POST /api/auth/logout`. Session cookies. `GET /api/me` returns `401` when logged out. Every thread route is limited to the caller's own threads. |
