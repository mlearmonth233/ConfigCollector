"""SCP server mode: a standing, read-only SCP/SFTP server an engineer can
copy firmware from by hand at a device's CLI ("copy scp://packrat@10.0.0.5/
image.bin flash:"), for when a push job isn't the right fit - a device that
isn't in the inventory, a console-only session, an install that needs
watching step by step.

Unlike the per-job servers in transfer_servers.py (single file, any login,
gone when the job ends), this one is started by a person and stays up for
a chosen time, so it is tightened accordingly:

- a username + random password are required (generated per start, shown
  only to the organisation that started it)
- read-only (transfer_servers.ReadOnlySFTPServer): download only
- bound only to the one interface address picked, never 0.0.0.0
- serves only the images picked, from a throwaway directory of hardlinks
- stops itself at its expiry time, and when the API shuts down
- one at a time per Packrat install (it holds a port), owned by one org

It runs inside the API process's own event loop (not the Celery worker),
since it has to outlive any one request and be stoppable from the next.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import secrets
import shutil
import tempfile
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncssh

from app.services.firmware_push import direct_push_filename
from app.services.transfer_servers import ReadOnlySFTPServer

log = logging.getLogger(__name__)

SERVE_USERNAME = "packrat"
MIN_DURATION_MINUTES = 5
MAX_DURATION_MINUTES = 8 * 60
_MAX_EVENTS = 100


class ServeError(Exception):
    """Couldn't start (port in use, already running for another org...)."""


@dataclass
class ServedFile:
    image_id: uuid.UUID
    name: str
    size_bytes: int


@dataclass
class ServeSession:
    org_id: uuid.UUID
    started_by: str
    host: str
    port: int
    username: str
    password: str
    files: list[ServedFile]
    started_at: datetime
    expires_at: datetime
    events: deque = field(default_factory=lambda: deque(maxlen=_MAX_EVENTS))
    server: asyncssh.SSHAcceptor | None = None
    serve_dir: Path | None = None
    expiry_task: asyncio.Task | None = None

    def log_event(self, message: str) -> None:
        self.events.appendleft({"at": datetime.now(timezone.utc), "message": message})
        log.info("SCP server mode: %s", message)

    def url_for(self, name: str) -> str:
        authority = self.host if self.port == 22 else f"{self.host}:{self.port}"
        return f"scp://{self.username}@{authority}/{name}"


def _make_server_class(session: ServeSession):
    class _PasswordServer(asyncssh.SSHServer):
        def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
            self._peer = (conn.get_extra_info("peername") or ("?",))[0]
            session.log_event(f"Connection from {self._peer}")

        def begin_auth(self, username: str) -> bool:
            return True

        def password_auth_supported(self) -> bool:
            return True

        def validate_password(self, username: str, password: str) -> bool:
            ok = hmac.compare_digest(username.encode(), session.username.encode()) & hmac.compare_digest(
                password.encode(), session.password.encode()
            )
            if not ok:
                session.log_event(f"Rejected login as '{username}' from {self._peer}")
            return ok

    return _PasswordServer


def _build_serve_dir(files: list[tuple[Path, str]]) -> Path:
    serve_dir = Path(tempfile.mkdtemp(prefix="packrat_scp_serve_"))
    for source, name in files:
        target = serve_dir / name
        try:
            os.link(source, target)
        except OSError:
            shutil.copy2(source, target)
    return serve_dir


def unique_served_names(original_names: list[str]) -> list[str]:
    """Device-safe file names, de-duplicated (a.bin, a_2.bin, ...)."""
    used: set[str] = set()
    result = []
    for original in original_names:
        name = direct_push_filename(original)
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        candidate, n = name, 2
        while candidate in used:
            candidate = f"{stem}_{n}.{ext}" if dot else f"{stem}_{n}"
            n += 1
        used.add(candidate)
        result.append(candidate)
    return result


class ScpServeManager:
    def __init__(self) -> None:
        self._session: ServeSession | None = None
        self._lock = asyncio.Lock()

    def current(self) -> ServeSession | None:
        return self._session

    def session_for(self, org_id: uuid.UUID) -> ServeSession | None:
        return self._session if self._session and self._session.org_id == org_id else None

    async def start(
        self,
        *,
        org_id: uuid.UUID,
        started_by: str,
        host: str,
        port: int,
        duration_minutes: int,
        images: list[tuple[uuid.UUID, Path, str, int]],
    ) -> ServeSession:
        """`images`: (image_id, path on disk, original filename, size)."""
        async with self._lock:
            if self._session is not None:
                if self._session.org_id != org_id:
                    raise ServeError("An SCP server is already running on this Packrat install for another organisation.")
                await self._stop_locked("restarted with new settings")

            names = unique_served_names([original for _, _, original, _ in images])
            now = datetime.now(timezone.utc)
            session = ServeSession(
                org_id=org_id,
                started_by=started_by,
                host=host,
                port=port,
                username=SERVE_USERNAME,
                password=secrets.token_urlsafe(12),
                files=[ServedFile(image_id, name, size) for (image_id, _, _, size), name in zip(images, names)],
                started_at=now,
                expires_at=now + timedelta(minutes=duration_minutes),
            )
            session.serve_dir = _build_serve_dir([(path, name) for (_, path, _, _), name in zip(images, names)])
            try:
                session.server = await asyncssh.create_server(
                    _make_server_class(session),
                    host=host,
                    port=port,
                    server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
                    sftp_factory=lambda chan: ReadOnlySFTPServer(
                        chan,
                        root=str(session.serve_dir),
                        on_open=lambda name: session.log_event(
                            f"{(chan.get_extra_info('peername') or ('?',))[0]} downloading {name}"
                        ),
                    ),
                    allow_scp=True,
                )
            except OSError as exc:
                shutil.rmtree(session.serve_dir, ignore_errors=True)
                hint = (
                    " Port 22 may need Packrat to run as administrator, or another SSH server is using it - try 2222."
                    if port < 1024
                    else " Another program may be using that port - pick a different one."
                )
                raise ServeError(f"Couldn't start the SCP server on {host}:{port}: {exc.strerror or exc}.{hint}") from exc

            session.expiry_task = asyncio.create_task(self._expire_after(session, duration_minutes * 60))
            session.log_event(
                f"Started by {started_by} on {host}:{port} serving {', '.join(f.name for f in session.files)}"
            )
            self._session = session
            return session

    async def _expire_after(self, session: ServeSession, seconds: float) -> None:
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            return
        async with self._lock:
            if self._session is session:
                await self._stop_locked("time limit reached", from_expiry=True)

    async def stop(self, reason: str, org_id: uuid.UUID | None = None) -> bool:
        async with self._lock:
            if self._session is None or (org_id is not None and self._session.org_id != org_id):
                return False
            await self._stop_locked(reason)
            return True

    async def _stop_locked(self, reason: str, from_expiry: bool = False) -> None:
        session, self._session = self._session, None
        if session is None:
            return
        if session.expiry_task is not None and not from_expiry:
            session.expiry_task.cancel()
        if session.server is not None:
            session.server.close()
            try:
                await asyncio.wait_for(session.server.wait_closed(), timeout=5)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                pass
        if session.serve_dir is not None:
            shutil.rmtree(session.serve_dir, ignore_errors=True)
        log.info("SCP server mode stopped: %s", reason)


scp_serve_manager = ScpServeManager()
