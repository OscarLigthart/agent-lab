"""Guest agent: runs inside each Firecracker VM and executes code for the host.

Listens on vsock port 5000 and speaks NDJSON, one request per line:
    → {"id": "1", "type": "execute", "code": "print(1)", "timeout": 30}
    ← {"id": "1", "type": "result", "stdout": "1\\n", "stderr": "", "exit_code": 0, ...}
    → {"id": "p", "type": "ping"}   ← {"id": "p", "type": "pong"}

Execution is the local backend's (`local.py`, copied next to this file in the guest image), run in
/workspace: same output caps, timeout and process-group kill. Stdlib only; the guest has no packages.

`--unix PATH` listens on a Unix socket instead, for tests on a machine without KVM. It also answers
Firecracker's `CONNECT <port>` handshake, so the host's real client can talk to it.
"""

import argparse
import asyncio
import json
import os
import socket
from pathlib import Path

try:
    from local import LocalSandbox  # in the guest image
except ImportError:
    from agent_lab.sandbox.local import LocalSandbox  # from the package, in tests

PORT = 5000
LIMIT = 16 * 1024 * 1024  # max line: code in, two capped streams (JSON-escaped) out


def handler(root: Path, handshake: bool = False):
    """root/workspace is where code runs: `/` in the VM, a temp dir in tests."""
    sandbox = LocalSandbox(root)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while line := await reader.readline():
                if handshake and line.startswith(b"CONNECT "):
                    writer.write(b"OK 1\n")  # what Firecracker's vsock muxer answers
                    continue
                try:
                    req = json.loads(line)
                    if req["type"] == "ping":
                        reply = {"type": "pong"}
                    elif req["type"] == "execute":
                        reply = {"type": "result", **await sandbox.execute("workspace", req["code"], req["timeout"])}
                        # Flush the guest's page cache to the workspace disk before answering: the
                        # host kills VMs without a shutdown, and ext4 would otherwise lose up to 5 s
                        # of writes. ponytail: a process the code left running can still write after.
                        await asyncio.to_thread(os.sync)
                    else:
                        reply = {"type": "error", "error": f"unknown request type {req['type']!r}"}
                except (ValueError, KeyError, TypeError) as e:
                    reply, req = {"type": "error", "error": f"bad request: {e}"}, {}
                writer.write(json.dumps({"id": req.get("id"), **reply}).encode() + b"\n")
                await writer.drain()
        except ConnectionError:
            pass  # the host went away mid-request; its next connection starts fresh
        finally:
            writer.close()

    return handle


async def serve(unix: str | None, root: Path) -> None:
    if unix:
        server = await asyncio.start_unix_server(handler(root, handshake=True), path=unix, limit=LIMIT)
    else:
        sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        sock.bind((socket.VMADDR_CID_ANY, PORT))
        server = await asyncio.start_server(handler(root), sock=sock, limit=LIMIT)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--unix", help="listen on this Unix socket instead of vsock (tests)")
    parser.add_argument("--root", default="/", help="code runs in ROOT/workspace")
    args = parser.parse_args()
    asyncio.run(serve(args.unix, Path(args.root)))
