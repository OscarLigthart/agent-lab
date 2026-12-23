"""Sandbox interface. The agent only sees execute(); backends own everything else."""

import os
from pathlib import Path
from typing import Protocol


class Sandbox(Protocol):
    async def execute(self, thread_id: str, code: str, timeout: float) -> dict:
        """Run Python code. Returns {stdout, stderr, exit_code, duration_ms, truncated, timed_out}."""
        ...

    async def destroy(self, thread_id: str) -> None: ...


def get_sandbox(runtime_dir: Path) -> Sandbox:
    backend = os.environ.get("SANDBOX_BACKEND", "local")
    if backend == "local":
        from app.sandbox.local import LocalSandbox

        return LocalSandbox(runtime_dir / "local")
    raise ValueError(f"unknown SANDBOX_BACKEND: {backend!r}")
