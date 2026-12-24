"""Sandbox interface. The agent only sees execute(); backends own everything else."""

import logging
import os
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)


class Sandbox(Protocol):
    name: str  # "firecracker" or "local", shown in the UI

    async def execute(self, thread_id: str, code: str, timeout: float) -> dict:
        """Run Python code. Returns {stdout, stderr, exit_code, duration_ms, truncated, timed_out}."""
        ...

    async def destroy(self, thread_id: str) -> None: ...


def get_sandbox(runtime_dir: Path) -> Sandbox:
    """SANDBOX_BACKEND=auto (default) uses Firecracker when it can run here, else the local backend.
    `firecracker` or `local` is strict: no fallback, so a server that should isolate never silently doesn't."""
    backend = os.environ.get("SANDBOX_BACKEND", "auto")
    if backend not in ("auto", "firecracker", "local"):
        raise ValueError(f"unknown SANDBOX_BACKEND: {backend!r}")
    if backend != "local":
        from agent_lab.sandbox.firecracker import FirecrackerSandbox, unavailable

        if not (reason := unavailable()):
            return FirecrackerSandbox(runtime_dir / "sandboxes")
        if backend == "firecracker":
            raise RuntimeError(f"SANDBOX_BACKEND=firecracker, but {reason}")
        log.warning("Firecracker unavailable (%s). Falling back to the LOCAL backend: code is NOT isolated.", reason)
    from agent_lab.sandbox.local import LocalSandbox

    return LocalSandbox(runtime_dir / "local")
