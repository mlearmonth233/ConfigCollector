"""SCP server mode and direct SCP push - exercised against real SSH/SCP
servers on 127.0.0.1 (asyncssh), not mocks of the transfer itself."""

import asyncio
import hashlib
import io
import socket
import threading
from contextlib import contextmanager
from pathlib import Path

import asyncssh
import paramiko
import pytest
from httpx import AsyncClient

from app.api import firmware as firmware_api
from app.config import get_settings
from app.services import firmware_push
from app.services.firmware_push import (
    FirmwarePushError,
    direct_push_filename,
    parse_bytes_free,
    parse_md5,
    remote_file_path,
    scp_put_and_verify,
    validate_destination,
)
from app.services.network_interfaces import NetworkInterface
from app.services.scp_serve import scp_serve_manager, unique_served_names

pytestmark = pytest.mark.asyncio


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _register(client: AsyncClient, email: str) -> str:
    resp = await client.post(
        "/api/auth/register", json={"org_name": "ScpOrg", "email": email, "password": "password123"}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "firmware_storage_dir", str(tmp_path / "images"), raising=False)
    monkeypatch.setattr(
        firmware_api, "list_network_interfaces", lambda: [NetworkInterface("lo", "127.0.0.1")], raising=True
    )
    yield


@pytest.fixture
async def stop_serve_after():
    yield
    await scp_serve_manager.stop("test finished")


# --- pure helpers -------------------------------------------------------------


async def test_parsers_and_paths():
    assert parse_bytes_free("1 -rw- 123 ios.bin\n\n1621966848 bytes total (1290215424 bytes free)") == 1290215424
    assert parse_bytes_free("  3839107072 bytes free\n") == 3839107072
    assert parse_bytes_free("no listing") is None
    assert parse_md5("verify /md5 (flash:ios.bin) = 0123456789ABCDEF0123456789abcdef") == "0123456789abcdef0123456789abcdef"
    assert remote_file_path("bootflash:", "a.bin") == "bootflash:a.bin"
    assert remote_file_path("flash:images", "a.bin") == "flash:images/a.bin"
    assert direct_push_filename("C9800 17.15.4d (copy).bin") == "C9800_17.15.4d_copy_.bin"
    assert unique_served_names(["a.bin", "a.bin", "b"]) == ["a.bin", "a_2.bin", "b"]
    for bad in ("flash: ; reload", "flash", "bootflash:x y", ""):
        with pytest.raises(ValueError):
            validate_destination(bad)


# --- SCP server mode ------------------------------------------------------------


async def test_scp_serve_mode_end_to_end(client: AsyncClient, unique_email, stop_serve_after):
    token = await _register(client, unique_email)
    payload = b"firmware-bytes-" * 5000
    upload = await client.post(
        "/api/firmware/images",
        headers=_auth(token),
        files={"file": ("C9800-universalk9.17.15.04d.SPA.bin", io.BytesIO(payload), "application/octet-stream")},
    )
    image_id = upload.json()["id"]
    port = _free_port()

    idle = await client.get("/api/firmware/serve", headers=_auth(token))
    assert idle.json()["active"] is False

    started = await client.post(
        "/api/firmware/serve",
        headers=_auth(token),
        json={"image_ids": [image_id], "host": "127.0.0.1", "port": port, "duration_minutes": 30},
    )
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["active"] and body["username"] == "packrat" and len(body["password"]) >= 12
    served = body["files"][0]
    assert served["url"] == f"scp://packrat@127.0.0.1:{port}/C9800-universalk9.17.15.04d.SPA.bin"

    # Wrong password is refused.
    with pytest.raises(asyncssh.PermissionDenied):
        await asyncssh.connect("127.0.0.1", port, username="packrat", password="nope", known_hosts=None)

    async with asyncssh.connect(
        "127.0.0.1", port, username="packrat", password=body["password"], known_hosts=None
    ) as conn:
        # Real SCP download (what "copy scp://..." on a device does).
        got = io.BytesIO()
        async with conn.start_sftp_client() as sftp:
            async with sftp.open(served["name"], "rb") as fh:
                got.write(await fh.read())
            assert got.getvalue() == payload
            # Read-only: no upload, no delete.
            with pytest.raises(asyncssh.SFTPError):
                async with sftp.open("evil.bin", "wb") as fh:
                    await fh.write(b"x")
            with pytest.raises(asyncssh.SFTPError):
                await sftp.remove(served["name"])
        local = Path(get_settings().firmware_storage_dir) / "scp_dl.bin"
        await asyncssh.scp((conn, served["name"]), str(local))
        assert local.read_bytes() == payload

    status = await client.get("/api/firmware/serve", headers=_auth(token))
    messages = " | ".join(e["message"] for e in status.json()["events"])
    assert "Rejected login" in messages and "downloading" in messages

    # Can't delete an image while it's being served.
    blocked = await client.delete(f"/api/firmware/images/{image_id}", headers=_auth(token))
    assert blocked.status_code == 400

    stopped = await client.delete("/api/firmware/serve", headers=_auth(token))
    assert stopped.json()["active"] is False
    with pytest.raises(OSError):
        await asyncssh.connect("127.0.0.1", port, username="packrat", password=body["password"], known_hosts=None)


async def test_scp_serve_validation(client: AsyncClient, unique_email, stop_serve_after):
    token = await _register(client, unique_email)
    upload = await client.post(
        "/api/firmware/images", headers=_auth(token), files={"file": ("a.bin", io.BytesIO(b"x"), "application/octet-stream")}
    )
    image_id = upload.json()["id"]
    base = {"image_ids": [image_id], "host": "127.0.0.1", "port": _free_port()}

    for bad, needle in (
        ({**base, "host": "10.255.255.1"}, "network interface"),
        ({**base, "duration_minutes": 1}, "Run time"),
        ({**base, "image_ids": []}, "at least one"),
    ):
        resp = await client.post("/api/firmware/serve", headers=_auth(token), json=bad)
        assert resp.status_code == 400 and needle in resp.json()["detail"], resp.text

    # Port already taken -> clear 409, not a 500.
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        resp = await client.post(
            "/api/firmware/serve", headers=_auth(token), json={**base, "port": blocker.getsockname()[1]}
        )
    assert resp.status_code == 409, resp.text
    assert "Couldn't start" in resp.json()["detail"]


async def test_scp_serve_expires(client: AsyncClient, unique_email, stop_serve_after):
    token = await _register(client, unique_email)
    upload = await client.post(
        "/api/firmware/images", headers=_auth(token), files={"file": ("a.bin", io.BytesIO(b"x"), "application/octet-stream")}
    )
    session = await scp_serve_manager.start(
        org_id=(await client.get("/api/auth/me", headers=_auth(token))).json()["org_id"],
        started_by="t",
        host="127.0.0.1",
        port=_free_port(),
        duration_minutes=5,
        images=[],
    )
    # Short-circuit the 5-minute timer.
    session.expiry_task.cancel()
    session.expiry_task = asyncio.create_task(scp_serve_manager._expire_after(session, 0.05))
    await asyncio.sleep(0.3)
    assert scp_serve_manager.current() is None
    assert upload.status_code == 201


# --- Direct SCP push --------------------------------------------------------------


class _FakeDevice:
    """A local SSH server with a writable SCP sink standing in for a
    Cisco device's "ip scp server enable" - running on its own thread and
    event loop, as the worker's push runs synchronously."""

    def __init__(self, root: Path):
        self.root = root
        self.port = _free_port()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        asyncio.set_event_loop(self._loop)

        class _AnyLogin(asyncssh.SSHServer):
            def begin_auth(self, username):
                return True

            def password_auth_supported(self):
                return True

            def validate_password(self, username, password):
                return True

        async def _start():
            self._server = await asyncssh.create_server(
                _AnyLogin,
                "127.0.0.1",
                self.port,
                server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
                sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(self.root)),
                allow_scp=True,
                process_factory=lambda p: p.exit(0),
            )
            self._ready.set()

        self._loop.run_until_complete(_start())
        self._loop.run_forever()

    def __enter__(self):
        self._thread.start()
        self._ready.wait(5)
        return self

    def __exit__(self, *exc):
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)


class _FakeConn:
    """Just enough of a Netmiko connection for scp_put_and_verify: a real
    paramiko session (so SCP rides its transport) and canned CLI output
    computed from what actually landed on the fake device."""

    def __init__(self, device: _FakeDevice, free_bytes: int = 10**9):
        self._device = device
        self._free = free_bytes
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect("127.0.0.1", device.port, username="admin", password="x", look_for_keys=False, allow_agent=False)
        self.remote_conn = self.client.get_transport().open_session()
        self.commands = []

    def send_command(self, cmd, read_timeout=None):
        self.commands.append(cmd)
        if cmd.startswith("dir "):
            files = "\n".join(f"  1  -rw-  {p.stat().st_size}  {p.name.split(':', 1)[-1]}" for p in self._device.root.iterdir())
            return f"Directory of flash:/\n{files}\n\n1621966848 bytes total ({self._free} bytes free)\n"
        if cmd.startswith("verify /md5 "):
            target = self._device.root / cmd.split(" ", 2)[2]
            return f"{'.' * 20}Done!\nverify /md5 ({cmd.split(' ', 2)[2]}) = {hashlib.md5(target.read_bytes()).hexdigest()}"
        return ""

    def close(self):
        self.client.close()


@pytest.fixture
def image_file(tmp_path):
    path = tmp_path / "ios-image.bin"
    path.write_bytes(bytes(range(256)) * 4096)  # 1 MB
    return path


def test_scp_put_and_verify_real_transfer(tmp_path, image_file):
    root = tmp_path / "device"
    root.mkdir()
    out = []
    with _FakeDevice(root) as device:
        conn = _FakeConn(device)
        try:
            md5 = scp_put_and_verify(
                conn,
                local_path=image_file,
                filename="ios-image.bin",
                destination="flash:",
                driver="cisco_ios",
                timeout_seconds=60,
                on_output=out.append,
            )
            assert (root / "flash:ios-image.bin").read_bytes() == image_file.read_bytes()
            assert md5 == hashlib.md5(image_file.read_bytes()).hexdigest()
            transcript = "".join(out)
            assert "100%" in transcript and "MD5 verified" in transcript

            # Second run: identical copy already there - nothing re-sent.
            out.clear()
            scp_put_and_verify(
                conn, local_path=image_file, filename="ios-image.bin", destination="flash:", driver="cisco_ios",
                timeout_seconds=60, on_output=out.append,
            )
            assert "nothing to send" in "".join(out)
            assert "100%" not in "".join(out)
        finally:
            conn.close()


def test_scp_put_refuses_when_flash_is_full(tmp_path, image_file):
    root = tmp_path / "device"
    root.mkdir()
    with _FakeDevice(root) as device:
        conn = _FakeConn(device, free_bytes=1000)
        try:
            with pytest.raises(FirmwarePushError, match="Not enough space"):
                scp_put_and_verify(
                    conn, local_path=image_file, filename="ios-image.bin", destination="flash:", driver="cisco_ios",
                    timeout_seconds=60,
                )
            assert list(root.iterdir()) == []
        finally:
            conn.close()


async def test_scp_push_job_end_to_end(client: AsyncClient, unique_email, monkeypatch, tmp_path):
    root = tmp_path / "device"
    root.mkdir()
    with _FakeDevice(root) as device:

        @contextmanager
        def _fake_session(**kwargs):
            if kwargs.get("on_authenticated"):
                kwargs["on_authenticated"]()
            conn = _FakeConn(device)
            try:
                yield conn
            finally:
                conn.close()

        monkeypatch.setattr(firmware_push, "open_device_session", _fake_session)

        token = await _register(client, unique_email)
        await client.post(
            "/api/credentials", headers=_auth(token), json={"name": "lab", "username": "admin", "password": "cisco123"}
        )
        sw = await client.post(
            "/api/devices", headers=_auth(token), json={"name": "sw1", "host": "192.0.2.1", "device_type": "cisco_ios"}
        )
        image = b"\x7fELF" + b"x" * 300_000
        upload = await client.post(
            "/api/firmware/images",
            headers=_auth(token),
            files={"file": ("cat9k_iosxe.17.12.04.SPA.bin", io.BytesIO(image), "application/octet-stream")},
        )

        defaults = await client.get("/api/firmware/push-defaults", headers=_auth(token))
        assert defaults.json()["direct_destinations_by_device_type"]["cisco_ios"] == "flash:"
        assert defaults.json()["direct_destinations_by_device_type"]["cisco_wlc_9800"] == "bootflash:"
        assert "apc_pdu" not in defaults.json()["direct_destinations_by_device_type"]

        resp = await client.post(
            "/api/firmware/jobs",
            headers=_auth(token),
            json={"firmware_image_id": upload.json()["id"], "device_ids": [sw.json()["id"]], "protocol": "scp_push"},
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["protocol"] == "scp_push"
        item = body["items"][0]
        assert item["status"] == "completed", item
        assert "MD5 verified" in item["live_output"]
        assert (root / "flash:cat9k_iosxe.17.12.04.SPA.bin").read_bytes() == image


async def test_scp_push_job_rejects_unsupported_types_and_bad_destination(client: AsyncClient, unique_email):
    token = await _register(client, unique_email)
    await client.post(
        "/api/credentials", headers=_auth(token), json={"name": "lab", "username": "admin", "password": "x"}
    )
    pdu = await client.post(
        "/api/devices", headers=_auth(token), json={"name": "pdu1", "host": "192.0.2.2", "device_type": "apc_pdu"}
    )
    sw = await client.post(
        "/api/devices", headers=_auth(token), json={"name": "sw1", "host": "192.0.2.1", "device_type": "cisco_ios"}
    )
    upload = await client.post(
        "/api/firmware/images", headers=_auth(token), files={"file": ("a.bin", io.BytesIO(b"x"), "application/octet-stream")}
    )
    job = {"firmware_image_id": upload.json()["id"], "protocol": "scp_push"}

    resp = await client.post("/api/firmware/jobs", headers=_auth(token), json={**job, "device_ids": [pdu.json()["id"]]})
    assert resp.status_code == 400 and "Direct SCP push supports" in resp.json()["detail"]

    resp = await client.post(
        "/api/firmware/jobs",
        headers=_auth(token),
        json={**job, "device_ids": [sw.json()["id"]], "destination_by_device_type": {"cisco_ios": "flash: ; reload"}},
    )
    assert resp.status_code == 400 and "valid destination" in resp.json()["detail"]

    # Pull jobs still need an interface picked.
    resp = await client.post(
        "/api/firmware/jobs", headers=_auth(token), json={**job, "protocol": "scp", "device_ids": [sw.json()["id"]]}
    )
    assert resp.status_code == 400 and "network interfaces" in resp.json()["detail"]


async def test_vpn_adapters_flagged_and_listed_first(monkeypatch):
    import socket as _socket
    from collections import namedtuple

    from app.services import network_interfaces as ni

    Addr = namedtuple("Addr", "family address")
    monkeypatch.setattr(
        ni.psutil,
        "net_if_addrs",
        lambda: {
            "Wi-Fi": [Addr(_socket.AF_INET, "192.168.1.20")],
            "Cisco Secure Client Connection": [Addr(_socket.AF_INET, "10.44.3.17")],
            "Loopback": [Addr(_socket.AF_INET, "127.0.0.1")],
        },
    )
    result = ni.list_network_interfaces()
    assert [(i.address, i.vpn) for i in result] == [("10.44.3.17", True), ("192.168.1.20", False)]
