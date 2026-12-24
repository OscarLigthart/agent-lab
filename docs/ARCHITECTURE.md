# Architecture

This describes what is implemented today: M1, M2, M4 and M5, and part of M3. For later phases, see [PLAN.md](../PLAN.md).
For storage, see [DATA_MODEL.md](DATA_MODEL.md).

## Overview

```mermaid
flowchart LR
  UI["Browser<br/>packages/server/src/agent_lab_server/ui/ (TS + Vite)"] -- "REST + SSE<br/>/api/*" --> API["packages/server/src/agent_lab_server/app.py<br/>FastAPI"]
  API --> AGENT["packages/core/src/agent_lab/agent.py<br/>agent loop"]
  API -- "get_llm(model)" --> LLMS["packages/core/src/agent_lab/llm/<br/>LLM adapters"]
  API --> DB[("packages/server/src/agent_lab_server/db.py<br/>SQLite")]
  AGENT --> DB
  AGENT -- "llm(messages, tools)" --> LLMS
  LLMS -- "chat_completions.py" --> PROV["OpenAI, Gemini,<br/>local servers"]
  LLMS -- "anthropic_messages.py" --> CLAUDE["Anthropic"]
  AGENT -- "execute(thread_id, code)" --> SB["packages/core/src/agent_lab/sandbox/<br/>Sandbox protocol"]
  SB -- "default, needs KVM" --> FC["firecracker.py<br/>microVM per thread"]
  SB -- "fallback" --> LOCAL["local.py<br/>subprocess"]
  FC -- "NDJSON over vsock" --> GUEST["packages/core/src/agent_lab/sandbox/guest/agent.py<br/>in each VM"]
```

The system has three boundaries, and each side knows only the interface, never the implementation:

| Boundary | Interface | Lives in |
|---|---|---|
| Agent ↔ LLM | `llm(messages, tools)` → text chunks, then tool calls | `packages/core/src/agent_lab/llm/__init__.py` (`LLM`) |
| Agent ↔ tools | `execute_code(code)` tool schema → JSON result | `packages/core/src/agent_lab/agent.py` (`TOOLS`) |
| Control plane ↔ sandbox | `Sandbox.execute(thread_id, code, timeout)`, `Sandbox.destroy(thread_id)` | `packages/core/src/agent_lab/sandbox/__init__.py` |
| Host ↔ guest | NDJSON over vsock: `execute`/`result`, `ping`/`pong` | `packages/core/src/agent_lab/sandbox/guest/agent.py`, `packages/core/src/agent_lab/sandbox/firecracker.py` (`call`) |

## Packages

The repo is a uv workspace with two packages and one lockfile. `uv sync` installs both, editable.

| Package (import name) | Folder | Holds | Depends on |
|---|---|---|---|
| `agent-lab-core` (`agent_lab`) | `packages/core/` | the agent loop, LLM adapters, sandboxes, and the code each VM runs (`sandbox/guest/`) | `openai`, `anthropic`. No web framework, no database |
| `agent-lab` (`agent_lab_server`) | `packages/server/` | the HTTP API, SQLite persistence, and the UI (`ui/`) | `agent-lab-core`, `fastapi`, `uvicorn` |

- **Core owns no storage.** The server loads a thread's history, passes it to `agent.run`, and saves
  what the loop hands back through its `save` callback. Another app (a CLI, a different server) can
  use core the same way.
- `agent-lab` (or `python -m agent_lab_server`) serves the API and the UI on `http://127.0.0.1:8000`,
  as a single uvicorn worker.
- `make build` builds the UI into `ui/dist`, then both wheels into `dist/`. Hatchling packs `ui/dist`
  into the server wheel as an artifact, since it's gitignored. Python builds don't run `npm`, so
  `uv sync` never needs Node.
- `app.py` serves `ui/dist` from inside the server package, or `UI_DIST` when it's set. The Docker
  image keeps its built copy at `/srv/ui-dist`, outside `packages/`, so Compose can mount the source
  over it.

Each package has its own `tests/`. Docs and deployment files (`Dockerfile`, Compose, `Makefile`, CI)
sit at the top.

## Modules

### `packages/server/src/agent_lab_server/app.py`: HTTP layer

- Builds the FastAPI app. On startup, `lifespan` creates `RUNTIME_DIR`, opens the database and picks a
  sandbox backend.
- Holds the process-wide state: the `sandbox` instance and `running`, the set of thread ids with an
  agent run in flight.
- Validates input. Message `content` is stripped, then must be 1–100,000 characters. An unknown
  thread returns `404`.
- `POST /api/threads/{id}/messages`:
  - sets the thread title from the first line of the first message;
  - reads `current_settings()` (env defaults overlaid with the saved `settings` row), which stay fixed
    for the run;
  - adds the thread to `running`, or returns `409` if it's already there;
  - returns a `StreamingResponse` that wraps `agent.run()`, with each `(event, data)` tuple becoming
    one SSE frame.
  - An unhandled exception becomes a final `error` event. The thread always leaves `running` in a
    `finally`.
- `GET` and `PUT /api/settings`: the model, `max_turns`, `max_tool_calls` and `thinking`. `PUT` checks the model
  with `get_llm`, so a bad id is a `400` at save time rather than an error on the next run.
- `GET /api/models` returns `llm.list_models()`.
- `GET /api/me` returns a fixed `DEV_USER`. This is the seam the login module (M8) replaces.
- Serves `packages/server/src/agent_lab_server/ui/dist` at `/` when it exists, so production needs only one process.

Routes, request and response bodies, status codes and the SSE event stream are all documented in
**[API.md](API.md)**.

### `packages/core/src/agent_lab/llm/`: LLM adapters

The agent loop never imports a provider SDK. It receives an `LLM`, a plain callable type:

```python
LLM = Callable[[list[dict], list[dict]], AsyncIterator[dict]]
# llm(messages, tools) yields {"type": "text", "text"} and {"type": "reasoning", "text"} chunks,
# then optionally one {"type": "replay", "replay": {...}} and at most one {"type": "tool_calls", ...}
```

- **Canonical format.** `messages`, `tools` and `tool_calls` use the OpenAI Chat Completions format,
  which is also what the database stores. Adapters for other protocols convert to and from it, so
  neither the loop nor the stored history changes when the provider does.
- **Replay data.** Some APIs need parts of their own output sent back verbatim. An adapter yields that
  as a `replay` chunk, and the loop stores it on the assistant message as `_replay`. Each adapter
  sends only the fields its API knows, so a thread can switch models at any point.
- **One module per wire protocol,** not per provider:

| Module | Protocol | Providers |
|---|---|---|
| `chat_completions.py` | OpenAI Chat Completions | `openai`, `local` (Ollama, vLLM, llama-server), `google` (Gemini's OpenAI-compatible endpoint) |
| `anthropic_messages.py` | Anthropic Messages, through the `anthropic` SDK | `anthropic` |

- **`get_llm(model=None)`** is the only place a model id becomes an LLM.
  - Ids are `provider/model`: `openai/gpt-5-mini`, `local/qwen3:8b`, `google/gemini-3.6-flash`,
    `anthropic/claude-opus-5-6`. `DEFAULT_MODEL` is used when none is given. An unknown provider
    raises `ValueError`.
  - An empty model name (`openai/`) also raises `ValueError`.
  - `app.py` calls it once per run, inside the SSE stream, so a bad id or a missing key shows up as
    an `error` event. The result is cached per model, and clients are created on first use.
- **`list_models()`** feeds the settings dialog. Hosted providers with a key contribute their
  allowlist (`ALLOWLISTS`: env var, else a default list), because their own model lists are mostly
  non-chat models. `local/` asks `GET {LOCAL_LLM_URL}/models` with a 3-second timeout, and skips the
  server if that fails.
  - *ponytail:* Anthropic is listed only when `ANTHROPIC_API_KEY` is set. With an `ant auth login`
    profile instead, set `DEFAULT_MODEL` to an `anthropic/` id: the saved model always stays
    selectable.
- **`get_llm(model, thinking)`** is cached per pair. `thinking` (off, low, medium or high) is passed
  to the adapter, which maps it to its API.
- **`chat_completions(model, thinking, base_url, api_key, gemini, off)`**
  - Sends `thinking` as `reasoning_effort`, with "off" sent as `off`: `none` (Ollama, Gemini), or
    `minimal` for OpenAI. A model without reasoning that rejects the field (gpt-4o) won't work.
  - `to_chat(messages, gemini)` whitelists the fields OpenAI knows, dropping `_replay`.
  - Gemini 3+ rejects a replayed function call without its thought signature. The signature arrives
    as `extra_content` on the streamed tool call, is stored there, and is sent back only to Gemini.
    Calls written by other models get Google's `skip_thought_signature_validator` value instead.
  - `assemble_stream(stream)` joins streamed tool-call fragments, keyed by `index`, and emits the
    finished calls once the stream ends. It's tested directly with fake chunks.
  - Thinking isn't in OpenAI's schema: Ollama streams it as `delta.reasoning`, vLLM and DeepSeek as
    `delta.reasoning_content`. Both become `reasoning` chunks. Gemini's isn't requested yet.
- **`anthropic_messages(model, thinking)`**
  - `to_anthropic(messages)` moves the system prompt to `system`, turns tool calls into `tool_use`
    blocks and tool results into `tool_result` blocks, and merges consecutive user-side messages
    (parallel tool results, or a user message after them) into one turn.
  - Requests ask for `thinking: {type: adaptive, display: summarized}`, and `thinking_delta` events
    become `reasoning` chunks (Opus 5.6 sends each summary when its thinking block ends).
  - Claude's own turns are replayed from `_replay` unchanged, thinking blocks included. Opus 5.6
    rejects a history whose earlier turns changed, so the conversion must stay deterministic.
  - Requests set `effort` from `thinking` ("off" is `low`: Claude's thinking can't be turned off),
    `max_tokens: 64000` and automatic prompt caching. For models
    that support it, server-side fallback (`fallbacks: "default"`) re-runs a safety decline on
    another model inside the same call. `replayable()` applies the replay rule for a mid-output
    fallback: thinking and `tool_use` blocks before the last `fallback` block are left out.
  - Tools run only when `stop_reason` is `tool_use`. A `refusal`, or any stop other than `end_turn`,
    `stop_sequence` and `max_tokens`, raises, and so does `max_tokens` in the middle of a tool call.
    The run then ends with an `error` event and the assistant turn isn't saved.

To add a provider that speaks an existing protocol, add a `case` to `get_llm`. For a new protocol,
add a module that returns an `LLM`, then map its prefix in `get_llm`. Nothing else changes.

### `packages/core/src/agent_lab/agent.py`: agent loop

`run(thread_id, history, sandbox, llm, save, max_turns, max_tool_calls)` is an async generator that
yields `(event, data)`. `history` ends with the new user message, which the caller has already stored.
The loop calls `save(message, reasoning)` for each message it adds, and `thread_id` picks the
sandbox workspace:

```mermaid
sequenceDiagram
  participant API as app.py
  participant A as agent.run
  participant DB as db (server)
  participant L as LLM
  participant S as sandbox
  API->>DB: add user message, load history
  API->>A: run(thread_id, history, save)
  loop up to max_turns
    A->>L: llm([SYSTEM, ...history], TOOLS)
    L-->>A: text chunks (→ message.delta)
    L-->>A: tool_calls (optional, at the end)
    A->>DB: save(assistant message)
    alt no tool calls
      A-->>API: message.completed
    else per tool call
      A-->>API: tool.started
      A->>S: execute(thread_id, code, EXEC_TIMEOUT), while under max_tool_calls
      S-->>A: result dict
      A->>DB: save(tool message)
      A-->>API: tool.completed
    end
  end
  A-->>API: error (turn limit)
```

Key decisions:

- **The LLM is a parameter.** `run` takes any `LLM` (see above) and passes it `TOOLS`. The loop
  owns the tools, and the adapter only forwards them.
  - Models can be swapped between runs on the same thread, because history is stored in the
    canonical format.
  - Tests pass a scripted fake.
- **Reasoning is shown, never sent back.** `reasoning` chunks stream as `reasoning.delta` events and
  are saved in the `messages.reasoning` column, not in the message JSON, so no model ever sees them
  (Claude's own thinking still replays through `_replay`).
- **Persist as you go.** Each message is written the moment it's complete, so a crash loses at most
  the assistant text that was still streaming.
- **Stopping.** A client disconnect (the stop button, or closing the tab) cancels the run: Starlette
  cancels the response task, which raises `CancelledError` at whatever the loop is awaiting.
  - Mid-reply, the text streamed so far is saved as the assistant message, so it survives a reload.
  - Mid-execution, the sandbox's `finally` kills the process group. The call has no result, so it
    reads as interrupted (see "Repairing history").
  - *ponytail:* this relies on uvicorn reporting ASGI spec 2.3, so that Starlette watches for the
    disconnect. Under spec 2.4 a run would only notice on its next write. Add a stop route if that
    changes.
- **Repairing history.** `close_dangling_tool_calls` runs on every load.
  - Problem: when a run is cut off between an assistant `tool_calls` message and its `tool` results,
    the OpenAI API rejects the next request.
  - Fix: the function inserts an `{"error": "interrupted"}` result for each unanswered call.
  - These repair results are sent to the LLM but never written to the database.
- **Tool errors go to the model, not the user.** Each of these becomes a `{"error": ...}` tool result
  that the LLM can see and recover from:
  - an unknown tool name;
  - arguments that aren't valid JSON, or are missing `code`, or have a `code` that isn't a string;
  - an exception raised by the sandbox;
  - going over `max_tool_calls`. The call isn't run, and the result tells the model to answer without
    code. That's why the turn limit, not the tool limit, is what ends a runaway run.
- **The system prompt is not stored.** `SYSTEM` is prepended on every call. It tells the model that
  files persist between calls but variables don't, which matches the subprocess-per-call backend.

### `packages/core/src/agent_lab/sandbox/`: execution

`__init__.py` defines the `Sandbox` Protocol (`execute`, `destroy`, and a `name` the UI shows).
`get_sandbox(runtime_dir)` picks the backend once, at startup, from `SANDBOX_BACKEND`:

| Value | Backend |
|---|---|
| `auto` (default) | Firecracker if `firecracker.unavailable()` finds nothing missing, else local with a logged warning |
| `firecracker` | Firecracker, or the app fails to start. Use this wherever isolation matters, so it can't silently fall back. |
| `local` | Local, always |

The choice is per process, never per call, so a conversation's files never split between a VM and a
local directory. `python -m agent_lab.sandbox [code]` runs code once in the selected backend: the quick
check that Firecracker works on a machine.

`firecracker.py` (`FirecrackerSandbox`), **the default where KVM works**:

- **One VM per thread,** booted on the thread's first `execute` and kept in `self.vms`. 1 vCPU,
  512 MiB, no network device. Each VM is a `firecracker --no-api --config-file vm.json` process, with
  the thread's sandbox dir as its cwd, in its own process group.
- **Disks:**
  - `rootfs.ext4` is shared by every VM and attached read-only: Debian, Python, `tini`, the guest
    agent. Nothing is copied per thread.
  - `workspace.ext4` is the thread's own: a 1 GiB sparse file the guest formats on first boot and
    mounts at `/workspace`. Only what's written takes space.
- **Boot:** the kernel runs `/sbin/agent-init` (`packages/core/src/agent_lab/sandbox/guest/init`) as PID 1. It mounts `/proc`, `/sys`,
  `/tmp` and the workspace, then runs the agent under `tini`. The host polls `ping` until the agent
  answers, for up to 10 s; if it doesn't, the error includes the tail of `console.log`.
- **Talking to the guest:** `call()` connects to `v.sock`, the Unix socket Firecracker exposes for the
  VM's vsock, sends `CONNECT 5000`, expects `OK <port>`, then sends one NDJSON request and reads one
  reply. One connection per request, and an `asyncio.Lock` per VM, so one execution at a time.
- **Failure:** if a VM dies or a call hangs (the guest's own timeout plus 10 s), the VM is killed and
  `execute` raises, which the agent turns into a `sandbox failure` tool result. The next call boots a
  fresh VM with the same workspace disk, so files survive.
- **Lifetime:** VMs run until the thread is deleted (`destroy` kills the VM and removes its dir) or the
  app stops. On startup, `_kill_stale` kills Firecracker processes left by a previous run (checking
  `/proc/<pid>/cmdline`, so a reused pid isn't hit). Their workspaces are kept, so files survive an
  app restart.
  - *ponytail:* idle VMs aren't stopped, so each conversation that ran code holds 512 MiB until it's
    deleted or the app restarts. Idle suspension and snapshots are M6.
- **Assets** come from `FIRECRACKER_DIR` (default `/opt/firecracker`, where the app image puts them):
  `firecracker`, `vmlinux` and `rootfs.ext4`. The Dockerfile builds them (see Deployment).

`packages/core/src/agent_lab/sandbox/guest/agent.py`, **inside each VM**, stdlib only:

- Listens on vsock port 5000 and answers NDJSON requests: `ping` → `pong`, and `execute` → `result`,
  with the same fields as the local backend. Unknown types and malformed lines get `{"type": "error"}`
  and the connection stays open.
- Execution **is** the local backend: the image copies `packages/core/src/agent_lab/sandbox/local.py` next to the agent, which
  runs it in `/workspace`. So caps, timeout, process-group kill and the stripped environment are the
  same code in both backends.
- After each execution it runs `os.sync()` before replying. The host kills VMs without a shutdown,
  and the guest's ext4 would otherwise lose writes still in its page cache (up to 5 s of them).
- `--unix PATH` listens on a Unix socket and also answers Firecracker's `CONNECT` handshake, so tests
  can run the host's real `call()` against it without KVM.

`local.py` (`LocalSandbox`), **the fallback, with no isolation**:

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

### `packages/server/src/agent_lab_server/ui/`: UI

Strict TypeScript bundled by Vite, with no framework. Its two runtime dependencies render answers:
`marked` turns Markdown into HTML and `DOMPurify` sanitises it, because the model's text is untrusted.

| File | Role |
|---|---|
| `src/events.ts` | Types for `Thread`, `User`, `Settings`, `Message`, `ToolResult` and `AgentEvent`, a discriminated union on `event`. Mirrors the backend by hand. |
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

**Composer.** One rounded pill: the textarea (it grows up to 200 px, then scrolls), a model chip, a
settings button, and a round send button.

- **Send / stop.** The round button is a play icon (disabled while the textarea is empty). While a run
  is in flight it turns red with a stop icon. Stop calls `abort()` on the run's `AbortController`,
  which drops the fetch. On the server, Starlette sees the disconnect and cancels the run (see the
  agent loop's "Stopping"). The UI marks running tool cards as stopped and adds a "Stopped" note.
- **Working feedback.** Animated "Thinking" dots sit at the end of the log whenever the UI is waiting
  on the model: after sending, and again after each `tool.completed`. They're removed by the next
  `message.delta`, `tool.started`, `message.completed` or `error`. While code runs, its tool step
  shows a spinner and a live timer instead (see Chat rendering).
- **Settings menu.** The settings button and the model chip both open `#settings-menu`, a native
  popover. `beforetoggle` pins it above the composer's right edge. It holds the model `<select>`
  (grouped by provider in `<optgroup>`s), max turns and max tool calls.
  - Opening it fetches `GET /api/models` fresh, so newly pulled local models appear. The saved model
    is always offered, even when discovery didn't return it.
  - Every change is saved at once with `PUT /api/settings`. On an error the menu shows the message
    and the fields go back to the saved values.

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

**Trace.** The agent's working steps sit on a timeline at 70% opacity, so the answer stands out. Each step is a `.step` row with an icon in a gutter (a CSS mask, by its
`step-<kind>` class), a dash to it and a line down to the next icon. The rows run from "Started today
at 11:47:49" (clock), through thoughts and waiting dots (bulb) and tool calls (wrench), to "Took 28 s"
(hourglass). While the trace is live, the thoughts and tool calls between those two rows share one
`.scroll` box that scrolls once it's taller than 250px and follows the newest step, as feedback
that the agent is working. Once done, opening the trace shows every step in full. Each trace is a `<details class="trace">`:

- **Live:** open, with no summary. `addStep()` appends to the last trace in the log while it's
  `.live`, or starts a new one with its "Started" row.
- **Done:** `finishTraces()` runs when a message bubble starts (`bubble()`), when the run ends and
  after rendering a stored thread. It adds the "Took" row, writes a one-line summary, "Took 1 min 33 s ·
  2 tools called", and closes the trace. Clicking the summary opens it, and the summary hides: the
  timeline stands alone. Hovering its "Started" or "Took" row highlights the row with an up chevron,
  and clicking either closes the trace again. A trace that only ever
  held waiting dots is removed.
- Live, the times come from the browser clock. For a stored thread, `render()` uses the messages'
  `created_at`: a trace starts at the message before its first step and ends at the message that
  closes it.

- **Thoughts:** `reasoning.delta` text streams into a thought labelled "Thinking…", shown as a
  five-line window that follows the newest text, faded at the top. When the next
  event arrives it becomes "Thought for N s" and is clamped to three lines with an ellipsis.
  Clicking the text of a longer one opens or closes it; hovering the text brightens it. Stored thoughts (`reasoning` on a message) render the
  same, labelled "Thought". The answer itself goes in a bubble, like the user's, on the left.
- **Tool steps** (below) and the waiting dots go on the same line.

**Chat rendering:**

- Stored messages and live events render into the same elements.
  - **Message bubbles:** live `message.delta` text appends to the current assistant bubble, and
    `tool.started` ends that bubble. `markdown()` renders the answer (the raw text is kept in
    `data-md` and the whole bubble re-rendered on each delta) through `DOMPurify`, with images
    forbidden, since loading one would send its URL, and anything in it, to another server. Links
    open in a new tab. User, error and note bubbles stay plain text.
  - **Tool steps:** each call is a collapsed `<details>` card, keyed by `call_id`, so a
    `tool.completed` event or a stored `tool` message fills in the card its call created.
    - The card is tinted by its state (`--tint`): accent while it runs, green when it worked, red when
      it didn't. The status mark sits on the right, before the chevron.
    - While running: a spinner, "Running code", the code's first line and a timer that ticks every
      second. Opening it shows the full code.
    - When done: ✓ "Ran code", or ✕ "Code failed", "Timed out", "Code not run" or "Stopped", with the
      exit code and duration. Opening it shows the code and the stdout and stderr.
    - Output arrives only when the code finishes. Streaming it live is M7 (`tool.output`).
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
- One run at a time: while any run is in flight, sending is blocked (the textarea stays editable)
  and the button is the stop button, even after navigating to another thread.

In development, Vite serves the UI and forwards `/api` to `API_URL` (default
`http://127.0.0.1:8000`). In production, FastAPI serves the built `packages/server/src/agent_lab_server/ui/dist`.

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
| `DEFAULT_MODEL` | `openai/gpt-5-mini` | `llm/__init__.py`. A `provider/model` id. |
| `OPENAI_API_KEY` | none | OpenAI SDK, for `openai/` |
| `OPENAI_BASE_URL` | OpenAI | OpenAI SDK, for `openai/` |
| `ANTHROPIC_API_KEY` | none | Anthropic SDK, for `anthropic/`. Outside Docker, an `ant auth login` profile also works. |
| `GEMINI_API_KEY` | none | `llm/__init__.py`, for `google/` |
| `LOCAL_LLM_URL` | `http://localhost:11434/v1` | `llm/__init__.py`, for `local/` |
| `LOCAL_LLM_KEY` | `local` | `llm/__init__.py`, for `local/` servers that check a key |
| `OPENAI_MODELS` | `gpt-5-mini,gpt-5` | `llm/__init__.py`. Offered in settings when `OPENAI_API_KEY` is set. |
| `ANTHROPIC_MODELS` | `claude-opus-5-6,claude-sonnet-5-6` | `llm/__init__.py`. Offered when `ANTHROPIC_API_KEY` is set. |
| `GEMINI_MODELS` | `gemini-3.6-flash` | `llm/__init__.py`. Offered when `GEMINI_API_KEY` is set. |
| `MAX_TURNS` | `10` | `agent.py`. Default for the `max_turns` setting: model calls per message. |
| `MAX_TOOL_CALLS` | `20` | `agent.py`. Default for the `max_tool_calls` setting: code runs per message. |
| `EXEC_TIMEOUT` | `30` (seconds) | `agent.py` |
| `SANDBOX_BACKEND` | `auto` | `sandbox/__init__.py`: `auto`, `firecracker` or `local` (see Modules) |
| `FIRECRACKER_DIR` | `/opt/firecracker` | `sandbox/firecracker.py`: `firecracker`, `vmlinux` and `rootfs.ext4` |
| `RUNTIME_DIR` | `runtime` (`/srv/runtime` in Docker) | `app.py` |
| `UI_DIST` | `ui/dist` in the package (`/srv/ui-dist` in Docker) | `app.py`. Where the built UI is served from. |
| `API_URL` | `http://127.0.0.1:8000` | `vite.config.ts` (dev proxy) |

## Deployment

The `Dockerfile` stages:

1. `ui`: `npm ci` + `npm run build`.
2. `firecracker-download`: the pinned Firecracker release and guest kernel (Firecracker's CI build of
   Linux 6.1) for the build architecture, each checked against a pinned SHA-256.
3. `guest-rootfs`: Debian trixie with `python3`, `tini` and `e2fsprogs`, plus `packages/core/src/agent_lab/sandbox/guest/agent.py`,
   `packages/core/src/agent_lab/sandbox/local.py` and `packages/core/src/agent_lab/sandbox/guest/init`.
4. `guest-image`: `mkfs.ext4 -d` turns that tree into `rootfs.ext4`, sized to fit plus 25%. This needs
   no loop device and no privileges.
5. `firecracker-assets`: just the three files. `make firecracker` extracts them to
   `runtime/firecracker` with `--output`, for running natively or for tests.
6. The app: Python 3.13 with dependencies from `uv sync --frozen` (then the package itself, editable,
   from `src/`), the assets in `/opt/firecracker`, and the built UI in `/srv/ui-dist`.

To upgrade Firecracker or the kernel, change the `ARG`s and their checksums together.

The image runs as an unprivileged user, `app` (uid 1000). That matters because, under the local
backend, the model's code runs as this user.

`docker-compose.yml`:

- **`api` service:** bind-mounts `./src` read-only with `--reload`, and bind-mounts `./runtime` for
  the database and sandbox directories. The port is published on `127.0.0.1` only.
- **`ui` service** (`--profile dev`): Vite with hot reload on port 5173, forwarding `/api` to `api`.

**KVM.** When the machine running `make` has `/dev/kvm`, the Makefile adds `compose.kvm.yml`, which
passes the device to `api` and adds the device's group (`KVM_GID`) so uid 1000 can open it. Without
it (macOS: Docker Desktop's VM has no KVM), the app falls back to the local backend and says so in
the log and the settings menu. `make sandbox` runs `python -m agent_lab.sandbox` in the app image, to see
which backend you get.

The `Makefile` wraps this: `make app` is the `api` service, and `make all` adds the `dev` profile
plus a native Ollama. Ollama runs on the host, not in Compose, so it can use the Mac GPU; the
container reaches it through `LOCAL_LLM_URL=http://host.docker.internal:11434/v1`.

- `make ollama` starts `ollama serve` only if nothing answers on `:11434`. It records the pid in
  `runtime/ollama.pid` and pulls `LOCAL_MODEL` (default `gpt-oss:20b`: its thinking levels work, where qwen3's are only on or off) if it's missing.
- `make stop` stops the containers, and kills Ollama only if that pid file exists, so an Ollama you
  started yourself is left running.
- `make destroy` also removes the containers, network and built image. It keeps `runtime/` (the
  database and sandbox files).

There is no authentication. Keep the app bound to localhost.

## Tests

`packages/core/tests/test_agent.py` uses a scripted fake LLM, an in-memory stand-in for storage
(a list the loop's `save` appends to) and a temporary directory. It covers:

- the tool-call → answer event sequence and the saved messages;
- invalid tool arguments;
- the turn and tool-call limits;
- stopping a run keeps the text already streamed;
- file persistence and isolation between threads;
- timeout and output cap;
- the environment being stripped of secrets;
- history repair;
- swapping models partway through a thread;
- assembling fragmented, interleaved tool calls from a stream, Gemini signatures included;
- reading thinking from `reasoning` and `reasoning_content`;
- converting history for each protocol: field whitelisting, Gemini signatures, Anthropic blocks and
  merged tool results, replay after a fallback;
- an Anthropic tool round trip against a fake client (thinking replayed verbatim, its summary saved
  beside the message but not sent back), and a refusal;
- the thinking setting mapped to each API;
- resolving `provider/model` ids, and listing models from allowlists with an unreachable local server.

`packages/server/tests/test_server.py` uses `TestClient` and an in-memory database. It covers:

- settings: defaults, validation (`400`, `422`), and the saved model, limits and thinking reaching
  the next run;
- a full HTTP/SSE round trip, including `/api/me`, whitespace validation and title truncation;
- reasoning and times stored beside the message: in the UI's view, not in what models see;
- adding the `reasoning` column to an old database.

`packages/core/tests/test_sandbox.py` covers the sandbox backends:

- the guest agent over a Unix socket, through the host's real `call()`: ping, execute, files kept in
  the workspace, timeout, output cap, unknown and malformed requests;
- backend selection: `auto` falls back, `firecracker` refuses to, unknown values fail;
- the `vm.json` Firecracker is started with (read-only root disk, relative socket path);
- **with KVM only:** two threads booting separate VMs at once, files kept within a thread and invisible
  to the other, no network, recovery from a killed VM with files intact, the guest-side timeout,
  `destroy`, and stale VMs killed on restart with their workspace kept.

The KVM tests skip where Firecracker can't run, such as macOS. CI's `firecracker` job runs them on a
GitHub Linux runner (which has KVM) with `REQUIRE_FIRECRACKER=1`, so there they fail instead of
skipping. It then boots one VM from the app image, the way Compose runs it.

Type checking for the UI is `npm run build`, which runs `tsc` first.

## What changes next

- **M3:** model choice.
  - Already built: provider routing (`packages/core/src/agent_lab/llm/`), model discovery (`GET /api/models`), and an
    app-wide model choice in the settings dialog.
  - Left: a per-thread model override, recording which model wrote each message, history trimming for
    small context windows, and an opt-in `ollama` Compose service.
  - The agent loop keeps its shape: `run` just gets the LLM for the thread's model.
- **M6:** snapshots and idle suspension, so idle VMs stop holding memory; a `sandboxes` table (see
  [DATA_MODEL.md](DATA_MODEL.md#planned)); the sandbox status routes and a `sandbox.status` event.
- **M8:** login. A `current_user` dependency on every route, `users` and `sessions` tables, a login
  page, and the dev profile becoming `AUTH_MODE=dev`.
- **M9:** tools in core. A `Tool` protocol in `agent_lab.tools`, with `execute_code` as the first one;
  `agent.run` takes the list, so the loop has no tool-specific code; `tool.started` becomes generic
  (`name`, `arguments`), with a generic card in the UI.
- **M10:** MCP servers in `agent_lab.mcp`, each server's tools exposed as `Tool`s, configured and
  enabled in the server.
