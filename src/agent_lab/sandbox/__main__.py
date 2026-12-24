"""Run code once in the configured backend, e.g. to check Firecracker works on this machine:

    python -m app.sandbox                               # print('hello from the VM')
    SANDBOX_BACKEND=firecracker python -m app.sandbox 'import platform; print(platform.uname())'
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

from agent_lab.sandbox import get_sandbox


async def main(code: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:  # never touches RUNTIME_DIR: safe next to a running app
        sandbox = get_sandbox(Path(tmp))
        print(f"backend: {sandbox.name}", file=sys.stderr)
        try:
            print(json.dumps(await sandbox.execute("manual-check", code, 30), indent=2))
        finally:
            await sandbox.destroy("manual-check")


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "print('hello from the VM')"))
