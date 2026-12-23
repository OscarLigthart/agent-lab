# Architecture

This describes what is implemented today: phase 1 (M1–M2). For later phases, see [PLAN.md](../PLAN.md).
For storage, see [DATA_MODEL.md](DATA_MODEL.md).

## Overview

```mermaid
flowchart LR
  UI["Browser<br/>frontend/ (TS + Vite)"] -- "REST + SSE<br/>/api/*" --> API["app/main.py<br/>FastAPI"]
  API --> AGENT["app/agent.py<br/>agent loop"]
  API --> DB[("app/db.py<br/>SQLite")]
  AGENT --> DB
  AGENT -- "chat.completions<br/>stream + tools" --> LLM["OpenAI API"]
  AGENT -- "execute(thread_id, code)" --> SB["app/sandbox/<br/>Sandbox protocol"]
  SB --> LOCAL["local.py<br/>subprocess"]
  SB -. "M5" .-> FC["firecracker.py<br/>microVM per thread"]
```

The system has three boundaries, and each side knows only the interface, never the implementation:

| Boundary | Interface | Lives in |
|---|---|---|
| Agent ↔ tools | `execute_code(code)` tool schema → JSON result | `app/agent.py` (`TOOLS`) |
| Control plane ↔ sandbox | `Sandbox.execute(thread_id, code, timeout)`, `Sandbox.destroy(thread_id)` | `app/sandbox/__init__.py` |
| Host ↔ guest | NDJSON over vsock | not built yet (M4) |

## Modules

### `app/main.py`: HTTP layer

- Builds the FastAPI app. On startup, `lifespan` creates `RUNTIME_DIR`, opens the database and picks a
  sandbox backend.
- Holds the process-wide state: the `sandbox` instance and `running`, the set of thread ids with an
  agent run in flight.
- Validates input. `NewMessage.content` must be 1–100,000 characters. An unknown thread returns `404`.
- `POST /api/threads/{id}/messages` sets the thread title from the first message, adds the thread to
  `running` (or returns `409` if it's already there), and returns a `StreamingResponse` that wraps
  `agent.run()`. Each `(event, data)` tuple becomes one SSE frame. An unhandled exception becomes a
  final `error` event, and the thread always leaves `running` in a `finally`.
- Serves `frontend/dist` at `/` when it exists, so production needs only one process.

| Method | Path | Result |
|---|---|---|
| POST | `/api/threads` | `201` + thread |
| GET | `/api/threads` | threads, most recently active first |
| GET | `/api/threads/{id}` | thread + `messages` |
| DELETE | `/api/threads/{id}` | `204`. Destroys the sandbox, then deletes the thread. `409` if a run is in flight. |
| POST | `/api/threads/{id}/messages` | `text/event-stream` for the whole run |

### `app/agent.py`: agent loop

`run(thread_id, user_text, sandbox, llm=None)` is an async generator that yields `(event, data)`:

```mermaid
sequenceDiagram
  participant API as main.py
  participant A as agent.run
  participant DB as db
  participant L as LLM
  participant S as sandbox
  API->>A: run(thread_id, text)
  A->>DB: add user message, load history
  loop up to MAX_ITERATIONS
    A->>L: [SYSTEM, ...history]
    L-->>A: text chunks (→ message.delta)
    L-->>A: tool_calls (optional, at the end)
    A->>DB: add assistant message
    alt no tool calls
      A-->>API: message.completed
    else per tool call
      A-->>API: tool.started
      A->>S: execute(thread_id, code, EXEC_TIMEOUT)
      S-->>A: result dict
      A->>DB: add tool message
      A-->>API: tool.completed
    end
  end
  A-->>API: error (iteration limit)
```

Key decisions:

- **The LLM is a parameter.** An LLM is any async generator that yields
  `{"type": "text", "text"}` chunks, followed by at most one `{"type": "tool_calls", "tool_calls"}`.
  `openai_llm` is the production one. It accumulates OpenAI's streamed tool-call fragments by `index`
  and emits them once the stream ends. Tests pass a scripted fake.
  - `run` looks up `openai_llm` when it's called, not when it's defined, so tests can monkeypatch it.
- **Persist as you go.** Each message is written the moment it's complete, so a crash or disconnect
  loses at most the assistant text that was still streaming.
- **Repairing history.** `close_dangling_tool_calls` runs on every load.
  - Problem: when a run is cut off between an assistant `tool_calls` message and its `tool` results,
    the OpenAI API rejects the next request.
  - Fix: the function inserts an `{"error": "interrupted"}` result for each unanswered call.
  - These repair results are sent to the LLM but never written to the database.
- **Tool errors go to the model, not the user.** Each of these becomes a `{"error": ...}` tool result
  that the LLM can see and recover from:
  - an unknown tool name;
  - arguments that aren't valid JSON, or are missing `code`, or have a `code` that isn't a string;
  - an exception raised by the sandbox.
- **The system prompt is not stored.** `SYSTEM` is prepended on every call. It tells the model that
  files persist between calls but variables don't, which matches the subprocess-per-call backend.

### `app/sandbox/`: execution

`__init__.py` defines the `Sandbox` Protocol. `get_sandbox(runtime_dir)` picks a backend from
`SANDBOX_BACKEND`. Only `local` exists today.

`local.py` (`LocalSandbox`), **for development only, with no isolation**:

- **Process:** runs `sys.executable -c code` with `cwd = RUNTIME_DIR/local/<thread_id>/`. That
  directory is created on first use and deleted by `destroy`. Files persist within a thread.
- **Environment:** only `PATH`, `HOME` (set to the working directory) and `PYTHONUTF8=1`. Host secrets
  such as `OPENAI_API_KEY` never reach the code. stdin is `/dev/null`.
- **Timeout:**
  - `start_new_session=True` puts the child in its own process group.
  - After every run, whether it finished or timed out, the whole group gets `SIGKILL`. This also
    stops background processes the code spawned.
  - A timeout returns `timed_out: true` and `exit_code: -9`.
- **Output cap:**
  - stdout and stderr are read concurrently and capped at 64 KB each; `truncated: true` marks anything
    cut off.
  - Reading continues past the cap and throws the rest away. Otherwise a chatty process would block
    on a full pipe until it hit the timeout.
  - Output written before a timeout is kept.
- **Result:** `{stdout, stderr, exit_code, duration_ms, truncated, timed_out}`.

### `frontend/`: UI

Strict TypeScript bundled by Vite, with no framework and no runtime dependencies.

| File | Role |
|---|---|
| `src/events.ts` | Types for `Thread`, `Message`, `ToolResult` and `AgentEvent`, a discriminated union on `event`. Mirrors the backend by hand. |
| `src/api.ts` | `request<T>()` for REST. `sendMessage()` POSTs, then parses the SSE stream from `fetch` + `ReadableStream` into typed events. `EventSource` can't POST. |
| `src/main.ts` | DOM rendering and state (see below). |
| `src/style.css` | Light and dark themes via `color-scheme` and system colors. |

How `main.ts` works:

- It renders stored messages and live events into the same elements.
  - **Message bubbles:** live `message.delta` text appends to the current assistant bubble, and
    `tool.started` ends that bubble.
  - **Tool cards:** a card is keyed by `call_id`, so a `tool.completed` event or a stored `tool`
    message fills in the card its call created.
- The current thread is kept in `location.hash`, so a reload reopens it.
- A thread is created lazily on the first send.
- The composer is `inert` while a run is in flight.

In development, Vite serves the UI and forwards `/api` to `API_URL` (default
`http://127.0.0.1:8000`). In production, FastAPI serves the built `frontend/dist`.

## Streaming protocol

One SSE frame per event: `event: <name>\ndata: <json>\n\n`. The response sets `Cache-Control: no-cache`
and `X-Accel-Buffering: no` so proxies don't buffer it.

| Event | Data | When |
|---|---|---|
| `message.delta` | `{text}` | Each chunk of assistant text |
| `tool.started` | `{call_id, code}` | Before execution. For an invalid call, `code` is the raw argument string. |
| `tool.completed` | `{call_id, ...result}` | After execution. `result` is the sandbox result or `{error}`. |
| `message.completed` | `{}` | The LLM gave a final answer |
| `error` | `{message}` | Iteration limit reached, or an unhandled exception (for example a missing API key) |

A run ends with exactly one `message.completed` or `error`.

## Concurrency

- **Single process.** Everything runs on one asyncio event loop in one uvicorn worker.
- **Database:** SQLite calls are synchronous and fast. They run inline on the loop thread.
- **Conversations:** different threads run fully in parallel. Each subprocess is awaited, so it never
  blocks the loop.
- **One run per thread at a time,** enforced by the in-memory `running` set.
  - It lives in one process, so it doesn't hold across multiple uvicorn workers. Don't run more than
    one.
- **Client disconnect:** Starlette cancels the response generator, which cancels the run at its
  current `await`.
  - Messages already persisted stay in the database.
  - An interrupted tool call is repaired on the next load (see above).

## Configuration

All configuration comes from environment variables. With Compose they're read from `.env`; see
`.env.example`.

| Variable | Default | Used by |
|---|---|---|
| `OPENAI_API_KEY` | none (required) | OpenAI SDK |
| `OPENAI_MODEL` | `gpt-5-mini` | `agent.py` |
| `MAX_ITERATIONS` | `10` | `agent.py` |
| `EXEC_TIMEOUT` | `30` (seconds) | `agent.py` |
| `SANDBOX_BACKEND` | `local` | `sandbox/__init__.py` |
| `RUNTIME_DIR` | `runtime` (`/srv/runtime` in Docker) | `main.py` |
| `API_URL` | `http://127.0.0.1:8000` | `vite.config.ts` (dev proxy) |

## Deployment

The `Dockerfile` has two stages:

1. `web`: `npm ci` + `npm run build`.
2. `app`: Python 3.13 with dependencies installed by `uv sync --frozen`, then `app/`, then the built
   `dist`.

The image runs as an unprivileged user, `app` (uid 1000). That matters because, under the local
backend, the model's code runs as this user.

`docker-compose.yml`:

- **`api` service:** bind-mounts `./app` read-only with `--reload`, and bind-mounts `./runtime` for
  the database and sandbox directories. The port is published on `127.0.0.1` only.
- **`web` service** (`--profile dev`): Vite with hot reload on port 5173, forwarding `/api` to `api`.

There is no authentication. Keep the app bound to localhost.

## Tests

`tests/test_agent.py` uses a scripted fake LLM, an in-memory database and a temporary directory. It
covers:

- the tool-call → answer event sequence and the persisted messages;
- invalid tool arguments;
- the iteration limit;
- file persistence and isolation between threads;
- timeout and output cap;
- the environment being stripped of secrets;
- history repair;
- a full HTTP/SSE round trip through `TestClient`.

Type checking for the frontend is `npm run build`, which runs `tsc` first.

## What changes next

- **M3:** model choice.
  - Providers (`openai`, plus `local` via `LOCAL_LLM_URL`) behind the same OpenAI-compatible
    adapter.
  - `GET /api/models`, the chosen model saved on each thread, and history trimming for small context
    windows.
  - A model picker in the UI and an opt-in `ollama` Compose service.
  - The agent loop keeps its shape: `run` just gets the LLM for the thread's model.
- **M4:** a guest agent and protocol in `guest/`. No changes to `app/`.
- **M5:** `sandbox/firecracker.py` as a second backend. `SANDBOX_BACKEND=firecracker` switches to it,
  and the agent loop doesn't change. Adds the sandbox status routes and `/dev/kvm` in Compose.
- **M6:** a `sandboxes` table and startup reconciliation (see [DATA_MODEL.md](DATA_MODEL.md#planned)).
