"""Guest agent + host vsock client (anywhere), and the Firecracker backend (only where KVM works).

Firecracker tests skip when it can't run here; CI sets REQUIRE_FIRECRACKER=1 so they fail instead.
Run them on Linux with KVM: `make firecracker && FIRECRACKER_DIR=runtime/firecracker uv run pytest packages/core/tests/test_sandbox.py`.
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path

import pytest

from agent_lab import sandbox as sandbox_pkg
from agent_lab.sandbox import firecracker
from agent_lab.sandbox.local import MAX_OUTPUT
from agent_lab.sandbox.guest import agent as guest


def with_guest(tmp_path, *requests):
    """Start the guest agent on a Unix socket and send each request through the host's real client."""

    async def go(sockdir):
        uds = Path(sockdir) / "v.sock"  # short: macOS caps Unix socket paths at 104 bytes
        server = await asyncio.start_unix_server(guest.handler(tmp_path, handshake=True), path=uds, limit=guest.LIMIT)
        async with server:
            return [await firecracker.call(uds, r, 30) for r in requests]

    with tempfile.TemporaryDirectory(dir="/tmp") as sockdir:
        return asyncio.run(go(sockdir))


def test_guest_ping_and_execute(tmp_path):
    pong, result, again = with_guest(
        tmp_path,
        {"id": "p", "type": "ping"},
        {"id": "1", "type": "execute", "code": "open('f.txt', 'w').write('hi'); print(6 * 7)", "timeout": 10},
        {"id": "2", "type": "execute", "code": "print(open('f.txt').read())", "timeout": 10},
    )
    assert pong == {"id": "p", "type": "pong"}
    assert result["id"] == "1" and result["type"] == "result"
    assert result["stdout"] == "42\n" and result["exit_code"] == 0
    assert again["stdout"] == "hi\n"
    assert (tmp_path / "workspace" / "f.txt").read_text() == "hi"  # runs in ROOT/workspace


def test_guest_timeout_output_cap_and_bad_requests(tmp_path):
    slow, big, unknown, broken = with_guest(
        tmp_path,
        {"id": "s", "type": "execute", "code": "import time; time.sleep(5)", "timeout": 0.5},
        {"id": "b", "type": "execute", "code": f"print('x' * {MAX_OUTPUT * 2})", "timeout": 10},
        {"id": "u", "type": "reboot"},
        {"id": "k", "type": "execute"},  # no code
    )
    assert slow["timed_out"] and slow["duration_ms"] < 3000
    assert big["truncated"] and len(big["stdout"]) == MAX_OUTPUT
    assert unknown == {"id": "u", "type": "error", "error": "unknown request type 'reboot'"}
    assert broken["type"] == "error" and "bad request" in broken["error"]


def test_backend_selection(tmp_path, monkeypatch):
    monkeypatch.setattr(firecracker, "unavailable", lambda: "no KVM in this test")
    monkeypatch.setenv("SANDBOX_BACKEND", "auto")
    assert sandbox_pkg.get_sandbox(tmp_path).name == "local"
    monkeypatch.setenv("SANDBOX_BACKEND", "firecracker")
    with pytest.raises(RuntimeError, match="no KVM in this test"):
        sandbox_pkg.get_sandbox(tmp_path)
    monkeypatch.setenv("SANDBOX_BACKEND", "nope")
    with pytest.raises(ValueError):
        sandbox_pkg.get_sandbox(tmp_path)


# --- Firecracker: real VMs -------------------------------------------------------------------------

REASON = firecracker.unavailable()
if REASON and os.environ.get("REQUIRE_FIRECRACKER"):
    raise RuntimeError(f"REQUIRE_FIRECRACKER is set, but {REASON}")
needs_kvm = pytest.mark.skipif(bool(REASON), reason=f"Firecracker can't run here: {REASON}")

WRITE = "open('/workspace/note.txt', 'w').write('{}')"
READ = "import os; print(open('note.txt').read() if os.path.exists('note.txt') else 'missing')"


@needs_kvm
def test_firecracker_threads_run_in_separate_vms(tmp_path):
    async def go():
        sb = firecracker.FirecrackerSandbox(tmp_path)
        try:
            # Two threads at once: each boots its own VM.
            a, b = await asyncio.gather(
                sb.execute("a", WRITE.format("from a") + "\nimport os; print(os.uname().sysname)", 30),
                sb.execute("b", "import os; print(os.cpu_count())", 30),
            )
            assert a["exit_code"] == 0, a
            assert a["stdout"] == "Linux\n"
            assert b["stdout"] == "1\n", b  # the VM's single vCPU, not the host's
            assert set(sb.vms) == {"a", "b"} and sb.vms["a"].proc.pid != sb.vms["b"].proc.pid

            # Files persist within a thread and are invisible to the other.
            assert (await sb.execute("a", READ, 30))["stdout"] == "from a\n"
            assert (await sb.execute("b", READ, 30))["stdout"] == "missing\n"

            # No network device in the guest.
            net = await sb.execute("a", "import socket; socket.create_connection(('1.1.1.1', 53), timeout=2)", 30)
            assert net["exit_code"] != 0

            # A dead VM: the call fails, the next one boots a new VM with the same workspace.
            sb.vms["a"].proc.kill()
            await sb.vms["a"].proc.wait()
            with pytest.raises(RuntimeError, match="restarts on the next call"):
                await sb.execute("a", "print(1)", 30)
            assert (await sb.execute("a", READ, 30))["stdout"] == "from a\n"

            # Timeouts are enforced inside the guest.
            slow = await sb.execute("a", "import time; time.sleep(30)", 1)
            assert slow["timed_out"]

            await sb.destroy("b")
            assert "b" not in sb.vms and not (tmp_path / "b").exists()
        finally:
            for t in list(sb.vms):
                await sb.destroy(t)

    asyncio.run(go())


@needs_kvm
def test_firecracker_stale_vms_are_killed_and_workspaces_kept(tmp_path):
    async def go():
        sb = firecracker.FirecrackerSandbox(tmp_path)
        await sb.execute("t", WRITE.format("kept"), 30)
        old = sb.vms["t"].proc
        sb2 = firecracker.FirecrackerSandbox(tmp_path)  # like an app restart
        await asyncio.wait_for(old.wait(), 5)
        try:
            assert (await sb2.execute("t", READ, 30))["stdout"] == "kept\n"
        finally:
            await sb2.destroy("t")

    asyncio.run(go())


def test_firecracker_config_is_valid_json_with_relative_sockets(tmp_path, monkeypatch):
    """Without KVM: check what _boot writes before it starts Firecracker."""
    written = {}

    async def fake_exec(*args, cwd, **kwargs):
        written.update(json.loads((Path(cwd) / "vm.json").read_text()), args=args)
        raise OSError("stop here")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    sb = firecracker.FirecrackerSandbox(tmp_path, assets=Path("/opt/fc"))
    with pytest.raises(OSError, match="stop here"):
        asyncio.run(sb._boot("t"))
    assert written["vsock"]["uds_path"] == "v.sock"
    assert [d["is_read_only"] for d in written["drives"]] == [True, False]
    assert written["boot-source"]["kernel_image_path"] == "/opt/fc/vmlinux"
    assert written["args"][1:] == ("--no-api", "--config-file", "vm.json")
    assert (tmp_path / "t" / "workspace.ext4").stat().st_size == firecracker.WORKSPACE_BYTES
