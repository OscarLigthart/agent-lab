# agent-lab

Chat with an LLM that can run Python in a sandbox. See [PLAN.md](PLAN.md) for the roadmap,
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/DATA_MODEL.md](docs/DATA_MODEL.md) and [docs/API.md](docs/API.md)
for how it works.

**Status:** M1–M2 and M4–M5 done, M3 partly. M6 (snapshots, idle suspension) is next. On Linux with `/dev/kvm`, each
conversation's code runs in its own Firecracker microVM. Elsewhere, such as macOS, it falls back to
the *local* backend: a plain subprocess with **no isolation**, so run it in Docker or only on a machine
you don't mind the LLM touching. The settings menu shows which one you have.

## Run with make

```sh
cp .env.example .env   # set DEFAULT_MODEL and that provider's key (or use local/ with Ollama)
make all       # Ollama (native, pulls gpt-oss:20b) + app on :8000 + Vite hot reload on :5173
make app       # just the app on http://127.0.0.1:8000
make stop      # stop it all; make destroy also removes the containers and image
make           # list every command
```

On Linux with KVM, `make` passes `/dev/kvm` to the container automatically. `make sandbox` boots one
sandbox and runs `print('hello from the VM')`, to check.

`make` wraps Docker Compose: `docker compose up --build` is the app alone, and `--profile dev` adds
Vite. `LOCAL_MODEL=llama3.1 make all` pulls a different model.

## Run natively

Two packages in one uv workspace: `packages/core` (`agent_lab`: the agent loop, LLM adapters and sandboxes) and
`packages/server` (`agent_lab_server`: the API, the database and the UI). `uv sync` installs both.

```sh
uv sync
export OPENAI_API_KEY=...   # or DEFAULT_MODEL=anthropic/claude-opus-5-6 + ANTHROPIC_API_KEY, see .env.example
(cd packages/server/src/agent_lab_server/ui && npm install && npm run build)
uv run agent-lab            # API and UI on http://127.0.0.1:8000
```

For UI work, run `uv run uvicorn agent_lab_server.app:app --reload` and `npm run dev` in `packages/server/src/agent_lab_server/ui`
(hot reload on http://localhost:5173). `make build` builds both wheels, the server's with the UI inside, into `dist/`.

## Test

```sh
make test      # = uv run pytest && (cd packages/server/src/agent_lab_server/ui && npm run build)
```
