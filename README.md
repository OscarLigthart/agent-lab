# agent-lab

Chat with an LLM that can run Python in a sandbox. See [PLAN.md](PLAN.md) for the roadmap,
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/DATA_MODEL.md](docs/DATA_MODEL.md) and [docs/API.md](docs/API.md)
for how it works.

**Status:** phase 1 (M1–M2). Code runs through the *local* backend: a plain subprocess with no
isolation. Run it in Docker, or only on a machine you don't mind the LLM touching.

## Run with make

```sh
cp .env.example .env   # set DEFAULT_MODEL and that provider's key (or use local/ with Ollama)
make all       # Ollama (native, pulls qwen3:8b) + app on :8000 + Vite hot reload on :5173
make app       # just the app on http://127.0.0.1:8000
make stop      # stop it all; make destroy also removes the containers and image
make           # list every command
```

`make` wraps Docker Compose: `docker compose up --build` is the app alone, and `--profile dev` adds
Vite. `LOCAL_MODEL=llama3.1 make all` pulls a different model.

## Run natively

```sh
uv sync
export OPENAI_API_KEY=...   # or DEFAULT_MODEL=anthropic/claude-opus-5-6 + ANTHROPIC_API_KEY, see .env.example
uv run uvicorn app.main:app --reload     # API on :8000
cd frontend && npm install && npm run dev  # UI on http://localhost:5173
```

## Test

```sh
make test      # = uv run pytest && (cd frontend && npm run build)
```
