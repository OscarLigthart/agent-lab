"""`agent-lab` or `python -m agent_lab`: serve the API and the UI on http://127.0.0.1:8000."""

import uvicorn


def main() -> None:
    # One worker only: the one-run-per-thread guard (app.running) lives in memory.
    uvicorn.run("agent_lab_server.app:app", host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
