# agent-lab: guide for coding agents

A web chat where an LLM can run Python in a sandbox: a Firecracker microVM per conversation where
`/dev/kvm` exists, else a local subprocess. Two packages in a uv workspace: **core**
(`packages/core/src/agent_lab/`: the loop, LLM adapters, sandboxes and the guest) and **server**
(`packages/server/src/agent_lab_server/`: the API, the database and the UI in `ui/`). Core never
imports the server, FastAPI or the database; the server passes history in and saves what the loop
hands back.

## Read first

| File | Answers |
|---|---|
| `PLAN.md` | What to build next. Milestones have **Done when** criteria. **Status is the phases table** (✅ = done). |
| `docs/ARCHITECTURE.md` | How the code that's already built works: modules, flows, UI, config |
| `docs/DATA_MODEL.md` | What's stored where: the schema, message JSON shapes, tool results |
| `docs/API.md` | HTTP routes, status codes, the SSE event stream and the UI's hash routes. The live schema is at `/docs` and `/openapi.json`. |

`PLAN.md` describes the future and `docs/` describes the present. Don't mix the two.

## Commands

```sh
uv sync                                  # Python deps
uv run pytest                            # backend tests; no API key or network needed
cd packages/server/src/agent_lab_server/ui && npm install && npm run build   # tsc type-check + bundle
docker compose up --build                # full app on http://127.0.0.1:8000 (needs .env, see .env.example)
make                                     # lists the shortcuts: make all / app / stop / destroy / test
```

**Before calling anything done:** `uv run pytest && (cd packages/server/src/agent_lab_server/ui && npm run build)`. CI (`.github/workflows/ci.yml`) runs the
same two checks on every PR and on pushes to `main`.

## Rules

- **Keep it small.**
  - Prefer the standard library, then existing dependencies. Don't add a new dependency without a
    stated reason.
  - Don't add abstractions with a single implementation.
  - Split a file only when it gets long.
  - Mark deliberate shortcuts with a `ponytail:` comment that names their limit.
- **Respect the boundaries.** The agent loop (`packages/core/src/agent_lab/agent.py`) never imports a provider SDK or a
  sandbox backend.
  - Models: only through the `LLM` type and `get_llm()` in `packages/core/src/agent_lab/llm/__init__.py`.
  - Execution: only through the `Sandbox` protocol in `packages/core/src/agent_lab/sandbox/__init__.py`. The host ↔ guest
    protocol (NDJSON over vsock) lives in `packages/core/src/agent_lab/sandbox/guest/agent.py` and `firecracker.call()`: change both
    together.
  - `packages/core/src/agent_lab/llm/` has one module per **wire protocol**, not per provider. A provider that speaks an
    existing protocol (Groq, vLLM, OpenRouter) is a new `case` in `get_llm`. A new protocol is a new
    module. Never change the loop for one.
- **Messages are OpenAI-format JSON** in `messages.data`. The only extras are what a provider needs
  replayed verbatim: `_replay` on assistant messages (Anthropic's raw content blocks) and
  `extra_content` on tool calls (Gemini's thought signatures). Each adapter whitelists the fields its
  API knows, because APIs reject unknown ones. Any other metadata goes in its own column.
- **Change these together:**
  - An SSE event or payload: `packages/core/src/agent_lab/agent.py` + `packages/server/src/agent_lab_server/ui/src/events.ts` + `docs/API.md`.
  - A route or a request/response body: `packages/server/src/agent_lab_server/app.py` + `packages/server/src/agent_lab_server/ui/src/api.ts` + `docs/API.md`.
  - The schema: `packages/server/src/agent_lab_server/db.py`, with an `ALTER TABLE` guarded by `PRAGMA table_info` (there's no
    migration tool), + `docs/DATA_MODEL.md`.
  - An env var: `.env.example` + the configuration table in `docs/ARCHITECTURE.md`.
- **Tests** go in the package they test:
  - `packages/core/tests/test_agent.py`: the loop and the LLM adapters. Fake the LLM by passing any
    `async def fake(messages, tools)` as `llm` to `agent.run`, and storage with the test's `Thread`.
  - `packages/core/tests/test_sandbox.py`: the guest agent and the sandbox backends.
  - `packages/server/tests/test_server.py`: routes, SSE, settings and the database. Monkeypatch
    `app.get_llm`, and use an in-memory database.
  - Use a temporary directory for anything on disk.
- **UI colours:** only through the `light-dark()` variables in `packages/server/src/agent_lab_server/ui/src/style.css`, so dark mode
  keeps working.
- **Security:** never pass the host environment or secrets to executed code. The app binds to
  `127.0.0.1`. The local backend has no isolation, so don't treat it as a sandbox.

## Finishing a milestone

1. Meet its **Done when** in `PLAN.md`, and check it by hand where the plan says so.
2. Mark it ✅ in the phases table.
3. Update `docs/` so it describes what's now built, including the "What changes next" section.
4. If you stop partway through, add a short "Progress" list under that milestone in `PLAN.md`: what's
   done and what's left.

## Gotchas

- The Vite dev server listens on `localhost`, which may be IPv6 only. Use `http://localhost:5173`, not
  `127.0.0.1`.
- Run a single uvicorn worker only. The one-run-per-thread guard (`app.running`) lives in memory.
- Firecracker needs Linux with `/dev/kvm`. On macOS the app falls back to the local backend, and the
  KVM tests in `packages/core/tests/test_sandbox.py` skip; CI's `firecracker` job is where VMs actually boot. Run
  `python -m agent_lab.sandbox` (or `make sandbox`) to see which backend a machine gets.
- The guest image copies `packages/core/src/agent_lab/sandbox/local.py` and `packages/core/src/agent_lab/sandbox/guest/agent.py`, which must stay stdlib-only
  and run on the guest's Python (Debian trixie: 3.13). Rebuild the image after changing them.
- After a schema change, an old `runtime/agent-lab.db` needs the `ALTER` guard, or you can delete it.
