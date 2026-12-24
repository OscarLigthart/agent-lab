"""Firecracker backend: one microVM per thread, booted on the thread's first execute.

Each VM gets a shared read-only root disk (Python + the guest agent) and its own workspace disk,
runtime/sandboxes/<thread>/workspace.ext4, mounted at /workspace. No network device. The host talks
to the guest agent (guest/agent.py) over vsock: Firecracker exposes it as a Unix socket, v.sock.

VMs run until the thread is deleted or the app stops. A dead or hung VM is killed and booted again
on the next call, with the same workspace disk, so files survive. They survive an app restart too.
"""

import asyncio
import json
import os
import shutil
import signal
from dataclasses import dataclass, field
from pathlib import Path

ASSETS = Path(os.environ.get("FIRECRACKER_DIR", "/opt/firecracker"))  # firecracker, vmlinux, rootfs.ext4
GUEST_PORT = 5000
LIMIT = 16 * 1024 * 1024  # max NDJSON line, as in the guest
BOOT_TIMEOUT = 10.0
WORKSPACE_BYTES = 1 << 30  # sparse: only what's written takes space
BOOT_ARGS = "console=ttyS0 reboot=k panic=1 quiet init=/sbin/agent-init"


def unavailable(assets: Path = ASSETS) -> str | None:
    """Why this backend can't run here, or None if it can."""
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        return "/dev/kvm is missing or not readable and writable"
    for name in ("firecracker", "vmlinux", "rootfs.ext4"):
        if not (assets / name).is_file():
            return f"{assets / name} not found (see `make firecracker`)"
    return None


async def call(uds: Path, request: dict, timeout: float) -> dict:
    """One request to the guest agent over Firecracker's vsock-over-Unix-socket."""
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.open_unix_connection(uds, limit=LIMIT)
        try:
            writer.write(f"CONNECT {GUEST_PORT}\n".encode())
            ack = await reader.readline()
            if not ack.startswith(b"OK "):
                raise ConnectionError(f"vsock handshake failed: {ack!r}")
            writer.write(json.dumps(request).encode() + b"\n")
            line = await reader.readline()
            if not line:
                raise ConnectionError("the guest closed the connection")
            return json.loads(line)
        finally:
            writer.close()


@dataclass
class VM:
    proc: asyncio.subprocess.Process
    dir: Path
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class FirecrackerSandbox:
    name = "firecracker"

    def __init__(self, root: Path, assets: Path = ASSETS):
        # Absolute: each Firecracker process runs with its sandbox dir as cwd.
        self.root, self.assets = root.absolute(), assets.absolute()
        self.vms: dict[str, VM] = {}
        self.root.mkdir(parents=True, exist_ok=True)
        _kill_stale(self.root)

    async def execute(self, thread_id: str, code: str, timeout: float) -> dict:
        # One run per thread at a time (the server's guard), so two boots of the same thread can't race.
        vm = self.vms.get(thread_id) or await self._boot(thread_id)
        async with vm.lock:
            try:
                reply = await call(vm.dir / "v.sock", {"type": "execute", "code": code, "timeout": timeout}, timeout + 10)
            except (OSError, TimeoutError, ValueError) as e:  # dead or hung guest
                await self._stop(thread_id)
                raise RuntimeError(f"VM failed ({e or type(e).__name__}); it restarts on the next call") from e
        if reply.get("type") != "result":
            raise RuntimeError(f"guest agent: {reply.get('error', reply)}")
        return {k: v for k, v in reply.items() if k not in ("id", "type")}

    async def destroy(self, thread_id: str) -> None:
        await self._stop(thread_id)
        shutil.rmtree(self.root / thread_id, ignore_errors=True)

    async def _boot(self, thread_id: str) -> VM:
        d = self.root / thread_id
        d.mkdir(parents=True, exist_ok=True)
        workspace = d / "workspace.ext4"
        if not workspace.exists():
            with open(workspace, "wb") as f:
                f.truncate(WORKSPACE_BYTES)  # the guest formats it on first boot
        (d / "v.sock").unlink(missing_ok=True)
        config = {
            "boot-source": {"kernel_image_path": str(self.assets / "vmlinux"), "boot_args": BOOT_ARGS},
            "drives": [
                {"drive_id": "rootfs", "path_on_host": str(self.assets / "rootfs.ext4"),
                 "is_root_device": True, "is_read_only": True},
                {"drive_id": "workspace", "path_on_host": "workspace.ext4",
                 "is_root_device": False, "is_read_only": False},
            ],
            "machine-config": {"vcpu_count": 1, "mem_size_mib": 512},
            "vsock": {"guest_cid": 3, "uds_path": "v.sock"},  # relative: Unix socket paths max out at 108 bytes
            "entropy": {},  # virtio-rng, so mkfs and Python don't wait for randomness at boot
        }
        (d / "vm.json").write_text(json.dumps(config, indent=2))
        with open(d / "console.log", "ab") as console:
            proc = await asyncio.create_subprocess_exec(
                str(self.assets / "firecracker"), "--no-api", "--config-file", "vm.json",
                cwd=d, stdin=asyncio.subprocess.DEVNULL, stdout=console, stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        (d / "pid").write_text(str(proc.pid))
        vm = self.vms[thread_id] = VM(proc, d)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOOT_TIMEOUT
        while loop.time() < deadline and proc.returncode is None:
            try:
                if (await call(d / "v.sock", {"type": "ping"}, 1))["type"] == "pong":
                    return vm
            except (OSError, TimeoutError, ValueError):
                await asyncio.sleep(0.05)  # socket not there yet, or the agent isn't listening yet
        await self._stop(thread_id)
        tail = (d / "console.log").read_text(errors="replace")[-2000:]
        raise RuntimeError(f"VM did not boot within {BOOT_TIMEOUT:.0f} s. Console:\n{tail}")

    async def _stop(self, thread_id: str) -> None:
        vm = self.vms.pop(thread_id, None)
        if vm and vm.proc.returncode is None:
            try:
                os.killpg(vm.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await vm.proc.wait()
        (self.root / thread_id / "pid").unlink(missing_ok=True)


def _kill_stale(root: Path) -> None:
    """VMs left by a previous app process (crash, restart). Their workspaces stay."""
    for pidfile in root.glob("*/pid"):
        try:
            pid = int(pidfile.read_text())
            if b"firecracker" in Path(f"/proc/{pid}/cmdline").read_bytes():  # not a reused pid
                os.kill(pid, signal.SIGKILL)
        except (ValueError, OSError):
            pass
        pidfile.unlink(missing_ok=True)
