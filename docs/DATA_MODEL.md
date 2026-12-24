# Data model

State lives in three places:

| Where | What | Survives restart |
|---|---|---|
| SQLite (`RUNTIME_DIR/agent-lab.db`) | Threads and messages: the source of truth | yes |
| Filesystem (`RUNTIME_DIR/local/<thread_id>/`) | Each thread's sandbox working directory | yes |
| Process memory (`app.running`) | Thread ids with an agent run in flight | no |

All of it is implemented in `packages/server/src/agent_lab_server/db.py` and `packages/core/src/agent_lab/sandbox/local.py`. For how it's used, see
[ARCHITECTURE.md](ARCHITECTURE.md).

## SQLite schema

```sql
CREATE TABLE threads (
  id TEXT PRIMARY KEY,         -- uuid4 hex, 32 chars
  title TEXT,                  -- NULL until the first message
  created_at TEXT NOT NULL,    -- ISO 8601, UTC
  updated_at TEXT NOT NULL     -- bumped on every new message
);

CREATE TABLE messages (
  id INTEGER PRIMARY KEY,      -- insertion order = conversation order
  thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
  data TEXT NOT NULL,          -- one OpenAI chat message, as JSON
  created_at TEXT NOT NULL,
  reasoning TEXT               -- the model's thinking for an assistant message; UI only
);
CREATE INDEX messages_thread ON messages(thread_id, id);

CREATE TABLE settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),  -- at most one row: app-wide settings
  data TEXT NOT NULL           -- JSON: {"model", "max_turns", "max_tool_calls", "thinking"}
);
```

`settings` is empty until settings are saved from the UI. `main.current_settings()` lays the saved
JSON over the env defaults, so a field that was never saved falls back to its env var. M8 (login)
would make this per user.

Connection settings, from `db.connect()`:

- **One connection for the whole process,** opened in autocommit mode (`isolation_level=None`).
  - Every statement is its own transaction.
  - `add_message` runs two statements, an INSERT plus an `updated_at` bump. A crash between them only
    leaves `updated_at` stale.
- **`PRAGMA foreign_keys = ON`.** SQLite needs this on every connection for `ON DELETE CASCADE` to
  work.
- **Schema creation:** `CREATE ... IF NOT EXISTS` runs at startup. There's no migration tool: a
  column added later gets an `ALTER TABLE ... ADD COLUMN`, run when `PRAGMA table_info` shows it's
  missing. So far that's `messages.reasoning`.

### Why messages are JSON blobs

`messages.data` holds a message in OpenAI Chat Completions format, the canonical format every adapter
converts from (see [ARCHITECTURE.md](ARCHITECTURE.md#appllm-llm-adapters)):

- **No conversion in the loop.** Rebuilding the LLM context is `[SYSTEM, *[json.loads(r.data) for r in rows]]`;
  adapters for other protocols convert on the way out.
- **One source for display and context.** The UI renders the same rows the model sees, so there's no
  separate display table to drift out of sync.
- **Tool calls stay structured,** rather than being flattened into text, which keeps debugging easy.

The cost: you can't easily query inside a message with SQL. SQLite's `json_extract(data, '$.role')`
covers ad-hoc inspection. Add real columns when there's a query that needs them.

## Message shapes

There are three roles. The system prompt is **not** stored; `agent.run` prepends it on every call.

**user**

```json
{"role": "user", "content": "What is 2**100?"}
```

**assistant**: `content` is `null` when the model only called tools. `tool_calls` is present only when
there are calls.

```json
{
  "role": "assistant",
  "content": null,
  "tool_calls": [{
    "id": "call_abc123",
    "type": "function",
    "function": {"name": "execute_code", "arguments": "{\"code\": \"print(2**100)\"}"}
  }]
}
```

Two optional extras hold what a provider needs replayed verbatim. Adapters strip them for every other
provider:

- **`_replay`** on the message: `{"provider": "anthropic", "content": [...]}`, Claude's raw content
  blocks (thinking, text, `tool_use`, `fallback`). Present on every assistant turn Claude wrote.
- **`extra_content`** on a tool call: `{"google": {"thought_signature": "..."}}`, as Gemini's
  OpenAI-compatible endpoint returns it.

**Reasoning** (the model's thinking, when it shares it) is stored in `messages.reasoning`, never in
`data`, so it can't reach a model. `GET /api/threads/{id}` adds it to the message as `reasoning`,
along with `created_at`; `db.get_messages()` leaves both out unless asked (`for_ui=True`).

`function.arguments` is a **JSON-encoded string**, which is OpenAI's format. It's stored as the model
produced it, even when it's invalid JSON.

**tool**: one per tool call, linked to it by `tool_call_id`. `content` is a JSON-encoded string holding
the tool result.

```json
{"role": "tool", "tool_call_id": "call_abc123", "content": "{\"stdout\": \"1267650600228229401496703205376\\n\", ...}"}
```

### Tool result (the decoded `content`)

The sandbox returns this on success, timeout or a non-zero exit:

| Field | Type | Meaning |
|---|---|---|
| `stdout` | string | Up to 64 KB, decoded as UTF-8 with replacement characters |
| `stderr` | string | Same |
| `exit_code` | int | The process exit status. `-9` when killed by the timeout. |
| `duration_ms` | int | Wall-clock time, including process startup |
| `truncated` | bool | Either stream went over 64 KB |
| `timed_out` | bool | Hit `EXEC_TIMEOUT` |

The code never ran when the result is just `{"error": "<message>"}`:

| `error` value | Cause |
|---|---|
| `invalid tool call: ...` | Unknown tool, invalid JSON, or a missing or non-string `code` |
| `sandbox failure: ...` | The sandbox backend raised an exception |
| `tool call limit reached (...)` | The run already used its `max_tool_calls` (see `GET /api/settings`) |
| `interrupted` | Synthetic. Inserted at load time for a call that never got a result. Never persisted. |

The `tool.completed` SSE event carries the same object, plus `call_id`.

## A full exchange

"What is 2**100?" produces four rows, in `id` order:

| # | role | content |
|---|---|---|
| 1 | user | `What is 2**100?` |
| 2 | assistant | `null`, with one `tool_calls` entry `call_abc123` |
| 3 | tool | `{"stdout": "1267650600228229401496703205376\n", "stderr": "", "exit_code": 0, "duration_ms": 21, "truncated": false, "timed_out": false}` |
| 4 | assistant | `2**100 = 1267650600228229401496703205376` |

These ordering rules hold, and the OpenAI API requires them:

- Every assistant message that has `tool_calls` is followed directly by one `tool` message per call.
- No other role comes in between.

### When the ordering breaks

If a run is cancelled after row 2 but before row 3 (the stop button, or the browser closed), the
database holds a `tool_calls` message with no answer. The rows are left as they are. A run cancelled
while the model is still writing text instead saves that partial text as a plain assistant message.

Instead, `agent.close_dangling_tool_calls()` repairs the history in memory on every load. It inserts
an `{"error": "interrupted"}` tool message for each unanswered call, after any results that call's
batch did get. The UI applies the same rule when it renders a stored thread. A call with no `tool`
row is shown as `{"error": "interrupted"}`, so the user and the model see the same thing.

## Thread lifecycle

| Step | Effect |
|---|---|
| Create (`POST /api/threads`, or the first send in the UI) | Inserts a row with `title = NULL` and both timestamps set to now |
| First message | `title` becomes the first line of the message, cut to 60 characters with `…` |
| Each message | Inserts a `messages` row and sets `threads.updated_at`, which orders the thread list |
| Delete (`DELETE /api/threads/{id}`) | `sandbox.destroy()` removes the working directory, then the row is deleted. Messages cascade. Refused with `409` during a run. |

## Sandbox filesystem

Which tree is used depends on the backend chosen at startup (`SANDBOX_BACKEND`):

```
runtime/
├── agent-lab.db
├── sandboxes/              # Firecracker backend
│   └── <thread_id>/
│       ├── workspace.ext4  # the thread's disk, /workspace in the VM (cwd and $HOME); 1 GiB sparse
│       ├── vm.json         # the Firecracker config the VM was started with
│       ├── console.log     # the VM's serial console (kernel messages, boot errors)
│       ├── v.sock          # vsock to the guest agent, while the VM runs
│       └── pid             # the Firecracker process, while it runs
├── local/                  # local backend
│   └── <thread_id>/        # cwd and $HOME for that thread's code
│       └── ...             # whatever the code writes; persists across calls
└── firecracker/            # only after `make firecracker`: assets for running natively
```

- Directories are created on the first `execute` and removed by `destroy` (deleting the thread).
- Firecracker workspaces survive a VM crash and an app restart: only the VM is replaced. To read one
  from the host, mount it (`sudo mount -o loop workspace.ext4 /mnt`) while its VM isn't running.
- Switching backends doesn't move files: each backend sees only its own tree.
- Variables and imports do **not** persist. Every call is a new Python process.
- In Docker, `runtime/` is bind-mounted from the host, and the files belong to uid 1000.

## In-memory state

`app.running: set[str]` holds the thread ids that currently have a run in flight.

- A thread is added before the stream starts and removed in the stream's `finally`.
- It's per-process, which is why the app must run as a single uvicorn worker.

## Frontend types

`packages/server/src/agent_lab_server/ui/src/events.ts` mirrors these shapes: `Thread`, `Settings`, `Message` (a union by `role`),
`ToolCall`, `ToolResult` and `AgentEvent`. They're kept in sync by hand. Change both sides together.

## Planned

**M3** adds two nullable columns, through an `ALTER TABLE` run at startup when they're missing:

- `threads.model`: a per-thread model id, such as `local/qwen3:8b`. `NULL` means the model in
  `settings`.
- `messages.model`: which model wrote an assistant message. It's a column rather than a field in
  `data` because the OpenAI API rejects unknown fields on messages.

**M6** adds a `sandboxes` table once VM state can outlive the backend process through snapshots:

```sql
CREATE TABLE sandboxes (
  thread_id TEXT PRIMARY KEY REFERENCES threads(id) ON DELETE CASCADE,
  status TEXT NOT NULL,        -- creating | running | suspended | destroyed
  created_at TEXT, last_active_at TEXT
);
```

Running Firecracker processes will stay in an in-memory registry. On startup:

- `suspended` rows whose snapshot files still exist stay valid;
- everything else becomes `destroyed`.

Per-VM files move to `runtime/sandboxes/<id>/` (rootfs clone, sockets, pid, snapshot). See
[PLAN.md](../PLAN.md) M5–M6.
