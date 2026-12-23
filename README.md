# agent-lab

Chat with an LLM that can run Python in a sandbox. See [PLAN.md](PLAN.md) for the roadmap,
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/DATA_MODEL.md](docs/DATA_MODEL.md) and [docs/API.md](docs/API.md)
for how it works.

**Status:** phase 1 (M1–M2). Code runs through the *local* backend: a plain subprocess with no
isolation. Run it in Docker, or only on a machine you don't mind the LLM touching.

## Run with Docker Compose

```sh
cp .env.example .env        # set DEFAULT_MODEL and that provider's key
docker compose up --build   # http://127.0.0.1:8000
docker compose --profile dev up --build   # + Vite hot reload on http://127.0.0.1:5173
```

## Run natively

```sh
uv sync
export OPENAI_API_KEY=...   # or DEFAULT_MODEL=anthropic/claude-opus-5-6 + ANTHROPIC_API_KEY, see .env.example
uv run uvicorn app.main:app --reload     # API on :8000
cd frontend && npm install && npm run dev  # UI on http://localhost:5173
```

## Test

```sh
uv run pytest
cd frontend && npm run build   # type-checks
```
