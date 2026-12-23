# Architecture

This describes what is implemented today: phase 1 (M1–M2). For later phases, see [PLAN.md](../PLAN.md).
For storage, see [DATA_MODEL.md](DATA_MODEL.md).

## Overview

```mermaid
flowchart LR
  UI["Browser<br/>frontend/ (TS + Vite)"] -- "REST + SSE<br/>/api/*" --> API["app/main.py<br/>FastAPI"]
  API --> AGENT["app/agent.py<br/>agent loop"]
  API -- "get_llm(model)" --> LLMS["app/llm.py<br/>LLM adapters"]
  API --> DB[("app/db.py<br/>SQLite")]
  AGENT --> DB
  AGENT -- "llm(messages, tools)" --> LLMS
  LLMS -- "chat.completions<br/>stream + tools" --> PROV["OpenAI or any<br/>compatible server"]
  AGENT -- "execute(thread_id, code)" --> SB["app/sandbox/<br/>Sandbox protocol"]
  SB --> LOCAL["local.py<br/>subprocess"]
  SB -. "M5" .-> FC["firecracker.py<br/>microVM per thread"]
```

The system has three boundaries, and each side knows only the interface, never the implementation:

| Boundary | Interface | Lives in |
|---|---|---|
| Agent ↔ LLM | `llm(messages, tools)` → text chunks, then tool calls | `app/llm.py` (`LLM`) |
| Agent ↔ tools | `execute_code(code)` tool schema → JSON result | `app/agent.py` (`TOOLS`) |
| Control plane ↔ sandbox | `Sandbox.execute(thread_id, code, timeout)`, `Sandbox.destroy(thread_id)` | `app/sandbox/__init__.py` |
| Host ↔ guest | NDJSON over vsock | not built yet (M4) |

## Modules

### `app/main.py`: HTTP layer

- Builds the FastAPI app. On startup, `lifespan` creates `RUNTIME_DIR`, opens the database and picks a
  sandbox backend.
- Holds the process-wide state: the `sandbox` instance and `running`, the set of thread ids with an
  agent run in flight.
- Validates input. Message `content` is stripped, then must be 1–100,000 characters. An unknown
  thread returns `404`.
- `POST /api/threads/{id}/messages`:
  - sets the thread title from the first line of the first message;
  - adds the thread to `running`, or returns `409` if it's already there;
  - returns a `StreamingResponse` that wraps `agent.run()`, with each `(event, data)` tuple becoming
    one SSE frame.
  - An unhandled exception becomes a final `error` event. The thread always leaves `running` in a
    `finally`.
- `GET /api/me` returns a fixed `DEV_USER`. This is the seam the login module (M8) replaces.
- Serves `frontend/dist` at `/` when it exists, so production needs only one process.

Routes, request and response bodies, status codes and the SSE event stream are all documented in
**[API.md](API.md)**.

### `app/llm.py`: LLM adapters

The agent loop never imports a provider SDK. It receives an `LLM`, a plain callable type:

```python
LLM = Callable[[list[dict], list[dict]], AsyncIterator[dict]]
# llm(messages, tools) yields {"type": "text", "text"} chunks, then at most one
# {"type": "tool_calls", "tool_calls": [...]}
```

- **Canonical format.** `messages`, `tools` and `tool_calls` use the OpenAI Chat Completions format,
  which is also what the database stores.
  - An adapter for an API with a different format, such as Anthropic's or Gemini's native APIs,
    converts to and from it internally.
  - That way, neither the loop nor the stored history changes when the provider does.
- **`get_llm(model=None)`** is the only place a model id becomes an LLM.
  - `main.py` calls it once per run, and the result is cached per model.
  - M3 extends it with provider prefixes such as `local/qwen3:8b`.
- **`openai_compatible(model, base_url, api_key)`** works with any server that implements the OpenAI
  Chat Completions API: OpenAI, Ollama, vLLM, Groq, OpenRouter and others.
  - `base_url` and `api_key` default to the SDK's `OPENAI_BASE_URL` and `OPENAI_API_KEY`.
  - The client is created on first use, so a missing key shows up as an SSE `error`, not a failed
    request.
- **`assemble_openai_stream(stream)`** turns OpenAI-style streamed chunks into contract chunks.
  - Tool calls arrive in fragments keyed by `index`: the id and name come once, and the arguments are
    spread across many chunks.
  - The finished calls are emitted together once the stream ends.
  - It's a pure function, so it's tested directly with fake chunks.

To add a provider:

1. Write a function that returns an `LLM`.
2. Map its model ids in `get_llm`.

Nothing else changes.

### `app/agent.py`: agent loop

`run(thread_id, user_text, sandbox, llm)` is an async generator that yields `(event, data)`:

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
    A->>L: llm([SYSTEM, ...history], TOOLS)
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

- **The LLM is a parameter.** `run` takes any `LLM` (see above) and passes it `TOOLS`. The loop
  owns the tools, and the adapter only forwards them.
  - Models can be swapped between runs on the same thread, because history is stored in the
    canonical format.
  - Tests pass a scripted fake.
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
| `src/events.ts` | Types for `Thread`, `User`, `Message`, `ToolResult` and `AgentEvent`, a discriminated union on `event`. Mirrors the backend by hand. |
| `src/api.ts` | `request<T>()` for REST. `sendMessage()` POSTs, then parses the SSE stream from `fetch` + `ReadableStream` into typed events. `EventSource` can't POST. |
| `src/main.ts` | Routing, rendering and state (see below). |
| `src/style.css` | Layout, and theme variables defined with `light-dark()` (see Theming below). |

**Layout** (`index.html`):

- **Sidebar:** the "Agent Lab" brand, a "New conversation" button, the thread list, and the profile
  button pinned at the bottom. It's set apart by a background shade (`--sidebar`), not a divider line.
- **Main area:** a title bar showing the thread title (left-aligned), "New conversation" or "Profile",
  then one view, either `#chat` or `#profile`.
- **Top line:** the brand and the title bar share one height (`--bar`) and each has a bottom border,
  so a single horizontal line runs across the full width.

**Profile menu.** The profile button opens a native popover (`popovertarget="profile-menu"`), which
gives you closing on an outside click and on Esc for free. It has two parts:

- "Profile" goes to `#profile`.
- A theme switch: System, Light or Dark.

**Theming:**

- Every colour in `style.css` is a CSS variable defined with `light-dark(<light>, <dark>)`. There are
  no hard-coded colours anywhere else.
- `html[data-theme]` maps the choice onto `color-scheme`. `system` follows the OS (`light dark`), while
  `light` and `dark` force one.
- The choice is saved in `localStorage.theme`.
- An inline script in `<head>` applies it before the first paint, so dark mode never flashes white.
- **To add a colour,** add a `light-dark()` variable to `:root` and use `var(--name)`.

**Routing.** `location.hash` is the only navigation state. `hashchange` calls `show()`, so the back
and forward buttons work.

| Hash | View |
|---|---|
| empty | New conversation. `#chat` gets the `empty` class, which hides the log and centers the composer under a greeting. |
| `<thread id>` | Load the thread with `GET /api/threads/{id}` and render it. An unknown id falls back to empty. |
| `profile` | Profile page, built from `GET /api/me` (loaded once at startup) and the thread count |

**Chat rendering:**

- Stored messages and live events render into the same elements.
  - **Message bubbles:** live `message.delta` text appends to the current assistant bubble, and
    `tool.started` ends that bubble.
  - **Tool cards:** a card is keyed by `call_id`, so a `tool.completed` event or a stored `tool`
    message fills in the card its call created.
  - A stored call with no result renders as interrupted.
- A thread is created lazily on the first send.
  - Its id is written with `history.replaceState`, which fires no `hashchange`, so the live view isn't
    redrawn.
  - The thread list (and so the title) refreshes as soon as the first event arrives, because the
    server has set the title by then.
- **Navigating during a run:**
  - `show()` bumps a `generation` counter. A stream from an older generation keeps reading, so the run
    finishes on the server, but stops drawing.
  - If you come back to that thread before it ends, it's redrawn from storage when the stream closes.
- The composer is `inert` while any run is in flight.

In development, Vite serves the UI and forwards `/api` to `API_URL` (default
`http://127.0.0.1:8000`). In production, FastAPI serves the built `frontend/dist`.

## Streaming protocol

Every run is streamed as SSE. There are five event types, and each run ends with exactly one
`message.completed` or `error`. The full event reference is in
[API.md](API.md#event-stream).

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
| `OPENAI_MODEL` | `gpt-5-mini` | `llm.py` (`DEFAULT_MODEL`) |
| `OPENAI_BASE_URL` | OpenAI | OpenAI SDK. Point it at any OpenAI-compatible server. |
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
- swapping models partway through a thread;
- assembling fragmented, interleaved tool calls from a stream;
- a full HTTP/SSE round trip through `TestClient`, including `/api/me`, whitespace validation and
  title truncation.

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
- **M8:** login. A `current_user` dependency on every route, `users` and `sessions` tables, a login
  page, and the dev profile becoming `AUTH_MODE=dev`.
