"""Local subprocess backend. DEV ONLY: code runs on this machine (or container) with no isolation."""

import asyncio
import os
import shutil
import signal
import sys
import time
from pathlib import Path

MAX_OUTPUT = 64 * 1024  # bytes per stream


class LocalSandbox:
    name = "local"

    def __init__(self, root: Path):
        self.root = root

    async def execute(self, thread_id: str, code: str, timeout: float) -> dict:
        cwd = self.root / thread_id
        cwd.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code,
            cwd=cwd,
            # Minimal env: never hand the host's API keys to model-written code.
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(cwd), "PYTHONUTF8": "1"},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # own process group, so timeout kills children too
        )
        out, err = bytearray(), bytearray()
        truncated = False

        async def drain(stream: asyncio.StreamReader, buf: bytearray) -> None:
            # Keep reading past the cap so the child never blocks on a full pipe.
            nonlocal truncated
            while chunk := await stream.read(65536):
                room = MAX_OUTPUT - len(buf)
                if len(chunk) > room:
                    truncated = True
                buf += chunk[: max(room, 0)]

        timed_out = False
        try:
            await asyncio.wait_for(
                asyncio.gather(drain(proc.stdout, out), drain(proc.stderr, err), proc.wait()), timeout
            )
        except TimeoutError:
            timed_out = True
        finally:
            # Also reaps grandchildren that outlive the main process.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()

        return {
            "stdout": out.decode(errors="replace"),
            "stderr": err.decode(errors="replace"),
            "exit_code": proc.returncode,
            "duration_ms": int((time.monotonic() - start) * 1000),
            "truncated": truncated,
            "timed_out": timed_out,
        }

    async def destroy(self, thread_id: str) -> None:
        shutil.rmtree(self.root / thread_id, ignore_errors=True)
