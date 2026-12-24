# agent-lab — implementation plan

A single-machine agent control plane. You chat with an LLM in a web UI, either OpenAI or a model
self-hosted on the same machine, chosen per conversation. The LLM can call one tool, `execute_code`,
and each conversation's code runs in its own Firecracker microVM.

## Principles

1. **Three interfaces that don't depend on each other.**
   - *Agent ↔ tools*: the loop knows `execute_code(code) -> {stdout, stderr, exit_code}`. Nothing else.
   - *Control plane ↔ sandbox*: `Sandbox.execute(thread_id, code)` plus lifecycle calls. Only the
     Firecracker backend knows about VMs, sockets or snapshots.
   - *Host ↔ guest*: newline-delimited JSON over vsock.
2. **Every milestone ends with something you can run.** Firecracker doesn't appear until the agent
   loop works with a local backend.
3. **Few files, few dependencies.** The runtime needs `fastapi`, `uvicorn` and `openai`, plus `httpx`,
   which `openai` already pulls in. The frontend is TypeScript built with Vite, with no UI framework
   and no runtime dependencies. The guest agent uses only the Python standard library.

## Phases at a glance

| Phase | Milestones | Result |
|---|---|---|
| 1. Agent foundation ✅ | M1, M2 | Chat UI, streaming, and an agent loop that runs code locally |
| 2. Model choice | M3 | Self-hosted LLMs next to OpenAI, with the model picked per thread in the UI |
| 3. Execution environment ✅ | M4 | A Firecracker VM you boot by hand that runs Python over vsock |
| 4. Integration ✅ | M5 | Each conversation gets its own VM, driven from the browser |
| 5. Optimization + hardening | M6, M7 | Snapshots, idle suspension, jailer, streamed output |
| 6. Users | M8 | Login, sessions and per-user threads, replacing the dev profile |
| 7. Tools | M9, M10 | More built-in tools beside `execute_code`, then tools from MCP servers, all in core |

## Changes from the original proposal

| Original | Here | Why |
|---|---|---|
| TS frontend with `src/` | Vite `vanilla-ts`, no framework | You get types and a dev server without a framework to learn. Add one if the UI outgrows plain DOM code. |
| `POST /messages` plus a separate `GET /events` SSE subscription | `POST /messages` returns the SSE stream directly | No per-thread pub/sub. The run persists each message as it goes, so a reload rebuilds the thread from the DB. Add `/events` if you need to reattach to a run that's still in progress. |
| `tool_executions` table | Messages stored as OpenAI-format JSON. The tool result *is* the `role=tool` message. | History can be replayed to the LLM with no conversion. Add a table if you need to query executions separately. |
| `sandboxes` table from M5 | In-memory registry until M6 | Before snapshots exist, a VM can't outlive the backend process, so there's nothing to persist. |
| `NOT_CREATED → CREATING → RUNNING → IDLE → SUSPENDED → …` | `creating`, `running`, `suspended`, `destroyed`. No row means not created. | "Idle" is just `running` with an old `last_active_at`. |
| "Execute in a subprocess", but also "Python variables persist" | Subprocess per execution: **files persist, variables don't** | These two goals conflict. A persistent interpreter is a later, separate step (see Later). LLMs cope fine with re-running setup code. |
| `snapshots.py`, `vsock.py`, `models.py`, `context.py`, `config.py` … | Folded into the modules that use them | Split a file when it gets long, not before. |

## Repository structure

A uv workspace with two packages and one lockfile. **Core** is the agent library: no web framework,
no database. **Server** is the app built on it: the API, persistence and the UI. Tools and MCP (M9,
M10) go in core, so any app built on it gets them.

```
agent-lab/
├── PLAN.md, README.md, AGENTS.md
├── docs/                     # ARCHITECTURE.md, DATA_MODEL.md, API.md: what's built, kept current
├── pyproject.toml, uv.lock   # the workspace (members = packages/*); dev group: pytest
├── Dockerfile                # ui (vite build) → Firecracker assets + guest rootfs → app
├── docker-compose.yml        # api; `--profile dev` adds the Vite dev server (ui)
├── compose.kvm.yml           # passes /dev/kvm to api where it exists
├── Makefile, .env.example
├── packages/
│   ├── core/                 # agent-lab-core, import agent_lab: openai, anthropic (mcp in M10)
│   │   ├── src/agent_lab/
│   │   │   ├── agent.py      # the loop: run(thread_id, history, sandbox, llm, save) → events
│   │   │   ├── llm/          # LLM contract + get_llm(); one module per wire protocol
│   │   │   ├── tools/        # M9: Tool protocol; execute_code and the other built-in tools
│   │   │   ├── mcp/          # M10: MCP client, exposing each server's tools as Tools
│   │   │   └── sandbox/      # Sandbox protocol, local.py, firecracker.py, __main__.py,
│   │   │                     #   guest/ (agent.py + init: what runs inside each VM)
│   │   └── tests/            # test_agent.py (loop + adapters), test_sandbox.py
│   └── server/               # agent-lab, import agent_lab_server: core, fastapi, uvicorn
│       ├── src/agent_lab_server/
│       │   ├── __main__.py   # `agent-lab`: uvicorn on 127.0.0.1:8000
│       │   ├── app.py        # FastAPI app, routes, SSE, settings; loads history, saves messages
│       │   ├── db.py         # sqlite3 schema + query helpers (stdlib, one connection)
│       │   └── ui/           # Vite + strict TypeScript; dist/ is built, packed in the wheel
│       └── tests/            # test_server.py
└── runtime/                  # gitignored
    ├── firecracker/          # `make firecracker`: firecracker, vmlinux, rootfs.ext4
    ├── base/                 # base snapshot (M6)
    ├── sandboxes/<id>/       # per-VM dir: workspace.ext4, vm.json, v.sock, pid, console.log
    └── agent-lab.db
```

## Data model (SQLite)

```sql
CREATE TABLE threads (
  id TEXT PRIMARY KEY, title TEXT, created_at TEXT, updated_at TEXT,
  model TEXT                   -- M3: selected model id, e.g. "local/qwen3:8b"; NULL = DEFAULT_MODEL
);
CREATE TABLE messages (
  id INTEGER PRIMARY KEY, thread_id TEXT REFERENCES threads(id) ON DELETE CASCADE,
  data TEXT NOT NULL,          -- the OpenAI message object as JSON: role, content, tool_calls, tool_call_id
  model TEXT,                  -- M3: which model wrote it (assistant rows only)
  created_at TEXT
);
-- M6 only:
CREATE TABLE sandboxes (
  thread_id TEXT PRIMARY KEY REFERENCES threads(id) ON DELETE CASCADE,
  status TEXT NOT NULL,        -- creating | running | suspended | destroyed
  created_at TEXT, last_active_at TEXT
);
```

A tool result message stores `{"stdout", "stderr", "exit_code", "duration_ms", "truncated"}` as JSON
in `content`. The UI and the LLM read the same row.

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/threads` | Create a thread |
| GET | `/api/threads` | List threads |
| GET | `/api/threads/{id}` | Thread + messages |
| DELETE | `/api/threads/{id}` | Delete the thread and destroy its sandbox |
| POST | `/api/threads/{id}/messages` | Send `{content, model?}`. The response is `text/event-stream` for the whole agent run. |
| GET | `/api/models` | Models available right now, across providers (M3) |
| GET | `/api/me` | The current user. A fixed dev profile until M8. |
| POST | `/api/auth/login`, `/api/auth/logout` | Session login and logout (M8) |
| GET | `/api/threads/{id}/sandbox` | Sandbox status |
| DELETE | `/api/threads/{id}/sandbox` | Destroy the sandbox |

SSE events (`event:` name, JSON `data:`):

```
message.delta     {"text": "..."}
tool.started      {"call_id", "code"}
tool.output       {"call_id", "stream": "stdout"|"stderr", "text"}     # M7
tool.completed    {"call_id", "stdout", "stderr", "exit_code", "duration_ms"}
message.completed {}
error             {"message"}
```

Only one run per thread at a time. A second POST while a run is in flight gets `409`, enforced with an
in-memory set.

The frontend uses `fetch()` and reads `response.body`. `EventSource` only supports GET.
`packages/server/src/agent_lab_server/ui/src/events.ts` defines these events as a discriminated union on `event`. Any change to an
event's payload must be made on both sides. If drift becomes a problem, generate the types from
FastAPI's OpenAPI schema.

---

## Milestones

### M1 — Chat with streaming (macOS is fine)

- `db.py`: schema creation on startup, `create_thread`, `list_threads`, `get_messages`, `add_message`.
- `agent.py`: `stream_chat(messages)` wraps `openai.AsyncOpenAI().chat.completions.create(stream=True)`.
  The model is set by the `OPENAI_MODEL` env var.
- `main.py`: routes above (no sandbox routes yet), `StreamingResponse` for SSE, and serving
  `packages/server/src/agent_lab_server/ui/dist` when it exists.
- `packages/server/src/agent_lab_server/ui/`: scaffold with Vite `vanilla-ts` and delete the demo files. `api.ts` parses the SSE
  stream into typed events. `main.ts` renders the thread list, the message list and the input box,
  and shows `message.delta` text as it arrives.
- Dev: run `uvicorn agent_lab_server.app:app --reload` and `npm run dev` side by side, then open the Vite URL.
  Vite forwards `/api` to FastAPI, so CORS never comes up.
  - Check that SSE comes through the proxy unbuffered. If it doesn't, set the
    `X-Accel-Buffering: no` and `Cache-Control: no-cache` headers on the response.

**Done when:** you can open the UI, create a thread, chat, see tokens stream in, reload, and still
see the history.

### M2 — Agent loop + `execute_code` (local backend)

`agent.run(thread_id, user_text)` is an async generator that yields events:

```
history = db.get_messages(thread_id) + [user msg]
for i in range(MAX_ITERATIONS):            # 10
    stream completion with tools=[EXECUTE_CODE]; yield deltas; accumulate tool_call deltas
    persist assistant message (content + tool_calls)
    if no tool_calls: yield message.completed; return
    for call in tool_calls:
        yield tool.started
        result = await sandbox.execute(thread_id, code, timeout=EXEC_TIMEOUT)   # 30s
        persist role=tool message; yield tool.completed
yield error("max iterations reached")
```

- `sandbox/__init__.py`: a `Sandbox` Protocol with `execute` and `destroy`. `status` comes in M5,
  along with the sandbox routes.
  This is the one abstraction in the project, and it's justified because it has two real
  implementations.
- `sandbox/local.py`: `asyncio.create_subprocess_exec(sys.executable, "-c", code, cwd=per-thread tmpdir)`,
  using `asyncio.wait_for` for the timeout, killing the process on timeout and returning exit code `-9`.
  stdout and stderr are each capped at 64 KB, with a truncation marker.
- Malformed tool arguments (bad JSON) go back to the LLM as a tool error. The loop doesn't crash.
- UI: a collapsible tool card showing the code, a status badge, stdout/stderr and the exit code.
- `packages/core/tests/test_agent.py`: a fake LLM that requests one tool call and then answers. Assert the event
  sequence and the persisted messages.

> ⚠️ The local backend runs LLM-written code **on your machine**. Bind to `127.0.0.1` only, and never
> enable this backend outside development.

**Done when:** "compute the first 20 Fibonacci numbers" makes the LLM run code, read the output and
answer, and the card shows everything.

### M3 — Model choice: OpenAI + self-hosted LLMs

**Approach: one adapter, several endpoints.**

- Ollama, vLLM and llama.cpp's `llama-server` all serve the OpenAI Chat Completions API
  (`/v1/chat/completions` and `/v1/models`), with streaming and tool calls.
- So a provider is just a `base_url` + `api_key` for `AsyncOpenAI`. There's no new SDK and no new
  dependency.
- Already built: `get_llm` resolves `provider/model` ids (`openai`, `local`, `google`, `anthropic`),
  `GET /api/models` discovers models, and an app-wide settings dialog picks the model and the run
  limits. See `docs/ARCHITECTURE.md`.
  - This milestone adds the per-thread choice and the rest of the UI.
  - The agent loop doesn't change.
- **The default local server is Ollama.** `ollama pull` manages models, and it runs on CPU or GPU.
  - Use vLLM instead if you have a large GPU and need throughput. Tool calling there needs
    `--enable-auto-tool-choice --tool-call-parser <parser>`.
  - Any other OpenAI-compatible server works with no code changes.

**Spike first.** With the chosen server and model, check that streamed responses carry
`delta.tool_calls` in OpenAI's shape: `index` and `id`, plus `arguments` arriving in fragments.

- If a server only returns tool calls without streaming, add a per-provider `stream: false` path
  that yields the whole message once.
- Reasoning models may stream their reasoning in a separate field (`reasoning_content` or
  `reasoning`). The adapter ignores it for now.

**Providers, configured through env vars with no config file:**

| Provider | Enabled when | Models |
|---|---|---|
| `openai` | `OPENAI_API_KEY` is set | Allowlist in `OPENAI_MODELS=gpt-5-mini,gpt-5`. OpenAI's `/v1/models` also lists hundreds of non-chat models. |
| `local` | `LOCAL_LLM_URL` is set, for example `http://ollama:11434/v1` | Discovered live from `GET {LOCAL_LLM_URL}/models`, so whatever has been pulled shows up |
| `anthropic` | `ANTHROPIC_API_KEY` is set | Allowlist in `ANTHROPIC_MODELS=claude-opus-5-6,claude-sonnet-5-6` |
| `google` | `GEMINI_API_KEY` is set | Allowlist in `GEMINI_MODELS=gemini-3.6-flash` |

- Model ids are namespaced as `provider/model`, for example `openai/gpt-5-mini` or
  `local/qwen3:8b`.
- The app works with any one provider configured.
- *ponytail:* providers are hard-coded by name in `get_llm`. Switch to a `PROVIDERS` list if they
  start needing per-provider settings beyond a URL and a key.

**API**

- `GET /api/models` returns `[{"id", "provider", "name"}]`. A provider that's unreachable is skipped
  and logged, so the UI only offers models that work right now.
- `POST /api/threads/{id}/messages` accepts an optional `model`. When it's given, it's saved to
  `threads.model`, so the choice sticks for the thread.
  - An unknown model returns `400`.
  - A model that's known but whose server is down mid-run produces the normal `error` event.

**Switching models**

- The model is resolved when a run starts and stays fixed for that run. A change takes effect on the
  next message.
- History is stored as OpenAI-format JSON, so any model can continue any thread, including tool
  calls an earlier model made.
- Each assistant message records which model wrote it, in `messages.model`.
  - This can't go inside `data`, because the OpenAI API rejects unknown fields on messages.
  - `GET /api/threads/{id}` returns each message's `model` next to its data.

**Data model**

- Adds `threads.model` and `messages.model`.
- This is the first migration. `db.connect()` runs `ALTER TABLE ... ADD COLUMN` when
  `PRAGMA table_info` shows the column is missing. There's still no migration tool.

**Context limits.** Local models have much smaller context windows, and Ollama silently cuts off any
prompt longer than its configured context length (the default is small).

- Set `OLLAMA_CONTEXT_LENGTH` on the Ollama service, for example `32768`.
- For `local` models, trim history before each call to fit `LOCAL_CONTEXT_TOKENS`:
  - Estimate size as characters ÷ 4.
  - Drop the oldest complete turns first, where a turn runs from one user message up to the next.
  - Keep the system prompt and the latest turn.
  - Never separate an assistant `tool_calls` message from its `tool` results.
- Shorten `tool` message content in the request to a smaller cap, for example 8 KB per stream. One
  64 KB result alone can fill a small context window. The stored row keeps the full output.

**Tool-calling quality varies a lot between local models.**

- Document a few known-good, tool-capable models in the README, for example Qwen3, Llama 3.1+ and
  Mistral Small.
- A model without tool support makes Ollama return an error, which surfaces as an `error` event.
- Optional: on Ollama, hide models whose `POST /api/show` capabilities don't include `tools`.

**UI**

- The model `<select>` lives in the settings dialog, opened from the composer, filled from
  `/api/models`.
  - Per thread: when you open a thread it shows that thread's model. A new thread uses the model
    in settings.
  - A change applies to the next message.
- A small model label on each assistant message.
- If the thread's saved model is no longer available, show it as unavailable and select the default.

**Deployment**

- A Compose service `ollama` (`image: ollama/ollama`) under `profiles: [local-llm]`, so it's opt-in.
  - A named volume `ollama:/root/.ollama` holds model weights between restarts.
  - **No published port.** Only `api` can reach it, over the Compose network.
  - On Linux with NVIDIA, add GPU access with `deploy.resources.reservations.devices`
    (`driver: nvidia`, `capabilities: [gpu]`). This needs the NVIDIA Container Toolkit on the host.
  - Pull models with `docker compose exec ollama ollama pull qwen3:8b`. Pin tags.
- macOS development: Docker can't use the Apple GPU. Run Ollama natively instead and set
  `LOCAL_LLM_URL=http://host.docker.internal:11434/v1`.
- Sizing: a 7–8B model quantized to 4 bits needs roughly 5–6 GB of RAM or VRAM. It runs on CPU but
  slowly, so a GPU is recommended.

**Tests**

- `/api/models` with stub providers, one up and one down: only the reachable models are listed.
- A run with `model` set saves it on the thread and on the assistant message.
- Trimming drops whole turns and never splits a tool call from its results.
- History written under one model replays to another, checked by a fake LLM asserting the message
  shape.
- An end-to-end check against a real Ollama, by hand.

**Progress**

- Done:
  - `GET /api/models`: allowlists for hosted providers with a key, live discovery for `local/`.
  - The settings dialog (`GET`/`PUT /api/settings`, a one-row `settings` table): the model, max turns
    and max tool calls, applied to every run.
  - The spike: Ollama with `qwen3:8b` streams tool calls in the shape `assemble_stream` expects. Checked
    by hand: "What is 2**100? Use Python." ran code and answered.
- Left: the per-thread model (`threads.model`, `messages.model`, the optional `model` on
  `POST …/messages`), the model label on messages, context trimming, the `ollama` Compose profile,
  and the README list of known-good models.

**Done when:**

- With Ollama serving a local model, you select it in the UI and ask for the first 20 Fibonacci
  numbers. It runs code and answers.
- Switching the same thread to an OpenAI model (or another local model) continues with the full
  history.
- With `OPENAI_API_KEY` unset, the app works with local models alone.

### M4 — Guest image + protocol (needs Linux/KVM)

**Host:** see "Dev environment" below.

- `install-firecracker.sh`: download a pinned Firecracker release (`firecracker` + `jailer`) and a guest
  `vmlinux` from Firecracker's CI artifacts, matching the host architecture.
- Rootfs as Dockerfile stages, so there's no build script and no Docker-in-Docker:
  - A `rootfs` stage: `debian:bookworm-slim` with `python3 systemd-sysv`, the guest agent and its
    enabled unit.
  - A `rootfs-image` stage: `COPY --from=rootfs / /rootfs`, then `mkfs.ext4 -d /rootfs rootfs.ext4 1G`,
    which needs no privileges.
  - Extract it with `docker build --target rootfs-image --output runtime/ .`, or copy it into the
    app image.
- `guest/agent.py`, stdlib only:
  - `socket(AF_VSOCK, SOCK_STREAM)`, bound to `(VMADDR_CID_ANY, 5000)`. `--unix PATH` is used for tests.
  - Accept a connection and read NDJSON requests. For each `execute` request, run
    `python3 -c code` in `/workspace` with the timeout, capture output with the same caps, and reply
    with `result`.
  - Handle one connection per thread of execution. Serial is fine, because the host sends one
    request at a time per VM.
- Protocol:
  ```json
  → {"id":"exec-1","type":"execute","code":"print(1)","timeout":30}
  ← {"id":"exec-1","type":"result","stdout":"1\n","stderr":"","exit_code":0,"duration_ms":12}
  → {"id":"p","type":"ping"}   ← {"id":"p","type":"pong"}     # readiness check
  ```
- Host-side vsock: connect to the VM's `v.sock` UDS, send `CONNECT 5000\n`, expect `OK <port>\n`,
  then speak NDJSON.
- `tests/test_guest.py`: start the guest agent with `--unix`, send execute, timeout and
  oversized-output requests.

**Done when:** you can boot a VM by hand (curl to the API socket, or a short script) and run
`print('hello from the VM')` over vsock.

### M5 — Firecracker sandbox backend

`sandbox/firecracker.py`, with an in-memory registry `dict[thread_id, VM]`:

- `_create(thread_id)`:
  1. `mkdir runtime/sandboxes/<id>/`, then `cp --reflink=auto rootfs.ext4` into it. This is a real
     copy on ext4. Use XFS or btrfs to get instant clones.
  2. Spawn `firecracker --api-sock api.sock` with **`cwd` set to the sandbox dir** and write `pid`.
  3. Configure it over the API socket with `httpx.AsyncHTTPTransport(uds=...)`: `PUT /machine-config`
     (1 vCPU, 512 MiB), `/boot-source`, `/drives/rootfs` (path `rootfs.ext4`, **relative**),
     `/vsock` (`uds_path: v.sock`, relative), `/actions InstanceStart`. No network device.
  4. Poll `ping` over vsock until it answers, with a boot timeout of about 10 s.
- `execute(thread_id, code, timeout)`: create the VM if it's missing, then send the request. Each VM
  has an `asyncio.Lock`, so there's one execution at a time per VM.
- `destroy`: kill the process, `rm -rf` the sandbox dir, and remove it from the registry.
- Guest crash or hung vsock: destroy the VM, return a tool error, and recreate it on the next call.
- **Startup reconciliation:** kill every pid under `runtime/sandboxes/*/pid` and wipe the dirs. Before
  M6, nothing survives a restart.
- Wire it in with `SANDBOX_BACKEND=firecracker`. The agent code doesn't change.

**Done (M4 and M5).** Built: `guest/agent.py` and `guest/init`, the rootfs and asset stages in the
`Dockerfile`, `packages/core/src/agent_lab/sandbox/firecracker.py`, `SANDBOX_BACKEND=auto` (the default: Firecracker where it
can run, else local with a warning), `python -m app.sandbox` for the by-hand boot, `compose.kvm.yml`,
and the `firecracker` CI job, which boots real VMs on a GitHub Linux runner and checks both **Done
when**s. Development is on macOS, which can't run Firecracker, so that job is where VMs boot.

- Built differently from this plan, on purpose:
  - **Disks:** one shared read-only `rootfs.ext4`, plus a sparse per-thread `workspace.ext4` the guest
    formats and mounts at `/workspace`, instead of copying the rootfs per thread. Nothing is copied
    at boot, and the workspace is the natural unit for M6 snapshots.
  - **Workspaces survive** a VM crash and an app restart. Startup kills leftover VMs but keeps their
    workspaces, instead of wiping them.
  - **No API calls:** `firecracker --no-api --config-file vm.json`, so no HTTP-over-Unix-socket
    client. M6 needs the API for snapshots and can switch to `--api-sock` then.
  - **No systemd:** a shell init plus `tini`. It boots faster and has fewer moving parts.
  - **No install script:** the `firecracker-assets` Docker stage downloads the pinned binary and kernel
    (with checksums) and builds the rootfs; `make firecracker` extracts them.
  - The sandbox status routes and `sandbox.status` event moved to M6, where they show suspension.
  - **Durability:** the guest agent runs `os.sync()` after each execution, because the host kills VMs
    without a shutdown. The first CI run caught files lost across a VM restart without it.

**Done when:** two threads run code at the same time in separate VMs. A file written in one is visible
in later calls from the same thread and invisible to the other thread.

### M6 — Snapshots + idle suspension

- **Base snapshot**, built once with `python -m app.sandbox.firecracker build-base`: boot from the
  pristine rootfs, wait for `ping`, `sync` inside the guest, `PATCH /vm Paused`, then
  `PUT /snapshot/create` (Full) into `runtime/base/{vmstate,mem}`. Keep the rootfs copy *from that
  exact moment* as `base/rootfs.ext4`, because the disk and the memory snapshot must match.
- **Create from base:** clone `base/rootfs.ext4` into the sandbox dir, spawn Firecracker, then
  `PUT /snapshot/load` with `mem_backend File → base/mem` and `resume_vm: true`.
  - The memory file is mapped `MAP_PRIVATE`, so every VM shares it copy-on-write.
  - The relative drive and vsock paths from M5 are what make one snapshot restorable in many sandbox
    dirs. Spike this first. If it doesn't hold, use the jailer's per-VM chroot, which gives every VM
    the same paths.
  - The vsock *listener* survives a restore, but open connections don't, so reconnect after a load.
- **Suspend**, run every 60 s by a background task for VMs idle longer than 5 min: pause, create a
  full snapshot into the sandbox dir, kill the process, set status `suspended`.
- **Resume:** `execute` on a `suspended` thread loads that thread's own snapshot and disk.
- Add the `sandboxes` table now. Reconciliation on startup: `suspended` rows with their files
  present stay valid. `running` and `creating` rows become `destroyed`, and their dirs are wiped.
- An expiry task destroys sandboxes suspended longer than N days.
- Known costs: each suspended VM keeps a full memory file on disk (about 512 MiB). Diff snapshots can
  shrink this later. Every clone of the base also shares RNG state and the snapshot-time clock, so
  reseed in the guest after resume if that matters.

**Done when:** a thread writes a file, gets suspended (its Firecracker process is gone), and the next
`execute` resumes it with the file intact.

### M7 — Hardening + polish

- **Jailer:** run Firecracker through `jailer` as a dedicated unprivileged uid, with a cgroup v2
  cpu/memory/pids limit per VM and a chroot per VM. Do this before anyone but you can reach the app.
  - The jailer needs namespaces, chroot and cgroups, which in Compose effectively means
    `privileged: true`. Decide here between that and running the control plane on the host under
    systemd, keeping Compose for development only. Up to M6, `devices: [/dev/kvm]` is enough.
- Stream output: the guest sends `{"type":"stdout"|"stderr","text"}` chunks before `result`, and the
  host forwards them as `tool.output`.
- `sandbox.status` events and a status pill in the UI. Thread deletion destroys the sandbox.
- README: add host requirements and the Firecracker setup.

**Done when:** everything in M1–M6 works from the browser alone, and the VMs run jailed.

### M8 — Login + users

This replaces the fixed dev profile. `GET /api/me` is already the seam: the UI reads the current user
only from that endpoint. So the frontend change is a login page, a logout button, and real data on
the profile page.

- **Auth modes**, through `AUTH_MODE`:
  - `dev` keeps today's fixed profile, with no login, for local development.
  - `password` requires a login.
  - Refuse to start in `dev` mode when bound to anything other than `127.0.0.1`.
- **Accounts:** `users(id, email UNIQUE, name, password_hash, created_at)`.
  - Passwords are hashed with `hashlib.scrypt`, which is in the standard library, so there's no new
    dependency. Each password gets a random salt, stored as `scrypt$n$r$p$salt$hash`.
  - Hashes are compared with `hmac.compare_digest`.
  - Accounts are created from the command line (`python -m app.users create --email … --name …`).
    There's no public sign-up at first.
- **Sessions:** `sessions(token_hash PRIMARY KEY, user_id, created_at, expires_at)`.
  - The token is `secrets.token_urlsafe(32)`. Only its SHA-256 is stored, so a leaked database can't
    be used to log in.
  - It's sent as a cookie: `HttpOnly; SameSite=Lax; Path=/`, plus `Secure` when served over HTTPS.
  - Sessions expire after 30 days by default. Expired rows are cleaned up on login.
- **Endpoints:**
  - `POST /api/auth/login {email, password}` sets the cookie. It returns `401` with a generic message
    and never says which of the two was wrong.
  - `POST /api/auth/logout` deletes the session.
  - `GET /api/me` returns `401` when there's no valid session.
- **One place checks auth:** a FastAPI dependency, `current_user`, that every `/api/*` route except
  login takes. No route reads the cookie itself.
- **Ownership:**
  - Add `threads.user_id`. The migration assigns existing threads to the first user created.
  - Every thread query filters by the user. Another user's thread returns `404`, not `403`, so it
    doesn't reveal that the thread exists.
  - Sandboxes follow their thread's owner.
- **CSRF:** a `SameSite=Lax` cookie, JSON-only bodies and no CORS together stop cross-site form posts
  from reaching the API. Revisit this if CORS is ever enabled.
- **Brute force:** an in-memory counter of failures per email + IP, with a short lockout after 5 in a
  row. *ponytail:* it's per-process, so move it to SQLite if there's ever more than one worker.
- **UI:**
  - The login page shows whenever `/api/me` returns `401`.
  - The profile page shows name and email, and has "Change password" and "Log out".
  - The `auth` value on the profile already has a place to display.
- **Tests:**
  - log in and out, and a wrong password;
  - an expired session;
  - another user's thread returns `404` on every route;
  - `dev` mode still works without a login;
  - only the hash of the token is stored.
- **Later:**
  - OIDC (Google, GitHub or company SSO) as another way to log in, using the same sessions table;
  - per-user quotas, such as concurrent sandboxes and LLM spend.

**Done when:**

- With `AUTH_MODE=password`, the app opens on a login page.
- Two users each see only their own threads and sandboxes.
- Logging out ends the session on the server.
- `AUTH_MODE=dev` behaves exactly as before.

### M9 — Tools in core

Today the loop knows one tool, `execute_code`, by name. Make tools a list the caller passes in.

- **`agent_lab.tools`:** a `Tool` protocol with `name`, `description`, a JSON-schema `parameters` and
  `async call(args, ctx) -> dict`. `ctx` carries the thread id (which picks the sandbox workspace),
  the sandbox and the limits.
  - `execute_code` moves to `tools/code.py` as the first `Tool`.
  - `agent.run` takes `tools`, builds the schemas it sends to the model from them, and dispatches
    each call by name. An unknown name or invalid arguments go back to the model as an error result,
    as they do today. `max_tool_calls` counts every tool.
- **Generic events:** `tool.started` carries `{call_id, name, arguments}` instead of `code`, and
  `tool.completed` carries the result. The UI keeps its code card for `execute_code` and gets a
  generic card for other tools: the name, the arguments, the result. This is an SSE change:
  `agent.py` + `events.ts` + `docs/API.md` together.
- **A second built-in tool** proves the protocol. For example, files in the thread's workspace
  (`list_files`, `read_file`), which run through the sandbox so they stay isolated. Each new tool is one
  module in `tools/`.
- **Settings:** which tools are enabled, app-wide like the model. The server passes the enabled list
  to `agent.run`.
- **Security:** a tool's result goes back to the model, and a tool runs on the host unless it goes
  through the sandbox. Tools that touch the host (network, host files) need a stated reason and
  their own limits. Results are capped like code output.

**Done when:** the loop has no tool-specific code; `execute_code` and one other tool both work from
the browser, each with its own card; disabling a tool in settings removes it from the next run.

### M10 — MCP servers

Tools from MCP servers, through the official `mcp` SDK, in `agent_lab.mcp`.

- **Each MCP server's tools become `Tool`s.** The loop never knows MCP exists. Names are
  `<server>__<tool>`, so two servers can't collide, and the description and schema come from the server.
- **Transports:** stdio (a local command) and streamable HTTP (a URL, with a token).
- **Lifecycle:** the server app connects to the enabled MCP servers at startup and reconnects on
  failure. A server that's down drops out of the tool list with a warning, and never fails a run.
- **Config, in the server:** an `mcp_servers` table (name, transport, command or URL, enabled), a
  settings section to add, enable and remove them, and the tools each one offers.
- **Security:**
  - MCP servers run on the host, not in a VM. A stdio server runs with the app's privileges, so only
    configure ones you trust. Running them in a sandbox VM is a possible later step.
  - Tokens stay in the server: never in the sandbox's environment, never sent to the UI after saving.
  - Results are untrusted, like code output: capped, and a source of prompt injection. Answers are
    already sanitised before they reach the page.
  - Tool calls that change things outside the app (send, write, delete) may want a confirmation step
    in the UI. Decide here.

**Done when:** a stdio MCP server (for example the reference filesystem server on a scratch folder)
and an HTTP one both show their tools in settings, the model calls them in a chat, each call has a
card in the trace, and stopping an MCP server mid-session removes its tools without breaking the run.

---

## Security baseline (from M4 on)

- No network device in the guest. If it needs external access later, add a host-side proxy over vsock.
- Host API keys live only in the control plane's environment and never in the rootfs or a request.
- Only the control plane process can reach the Firecracker API socket.
- Every execution has a hard timeout, plus output caps on both the guest and the host side.
- vCPU and memory are capped via `machine-config` from M5. The jailer adds cgroups in M7.
- The local LLM server (from M3) isn't published outside the Compose network. Guests have no
  network, so they can't reach it either.
- The control plane binds to `127.0.0.1`. There's no auth until M8, so it's not for shared hosts
  before then. Bring M7's jailer and M8's login forward if anyone else needs access sooner.

## Dev environment

- **M1–M3:** works anywhere, including macOS, with `SANDBOX_BACKEND=local`. For M3 on macOS, run
  Ollama natively so it can use the GPU.
- **M4+:** needs Linux with `/dev/kvm`. Options:
  - Apple Silicon M3 or later on macOS 15+: a Lima VM with `vmType: vz` and
    `nestedVirtualization: true`, plus an arm64 guest kernel. Verify that `/dev/kvm` exists inside
    Lima first.
  - A cloud Linux host with nested virtualization or bare metal (for example a GCP instance with
    nested virt, or an AWS `*.metal` instance).
- Toolchain: Python 3.12+ and Node 20+. Node is only needed to build the frontend.
- Settings come from env vars:
  - `OPENAI_API_KEY` and `OPENAI_MODELS`;
  - `LOCAL_LLM_URL` and `LOCAL_CONTEXT_TOKENS`;
  - `DEFAULT_MODEL`, `ANTHROPIC_API_KEY`, `ANTHROPIC_MODELS`, `GEMINI_API_KEY` and `GEMINI_MODELS`;
  - `SANDBOX_BACKEND`, `RUNTIME_DIR`, `MAX_TURNS`, `MAX_TOOL_CALLS`, `EXEC_TIMEOUT` and
    `IDLE_TIMEOUT`.

## Later (explicitly not in scope)

- **Persistent Python state** (variables surviving between calls): a long-lived worker in the guest
  that `exec`s into a persistent namespace, restarted on timeout, which loses its state. Combined with
  M6 snapshots, variables would then survive suspension too.
- Gemini's native Interactions API. Gemini goes through its OpenAI-compatible endpoint for now; a
  native module is worth it if that endpoint falls behind (it's marked beta).
- Smarter context management: summarizing old turns instead of dropping them, and real tokenizers.
- More languages, file upload/download, multiple agents, guest networking, distributed hosts.
  (Tools and MCP are no longer "later": see M9 and M10.)
