"""Kernel-enforced VPS and application locking over SSH or local transport (issues #25, #26).

Canonical lock acquisition order (deadlock-free):
1. ``<lock_dir>/vps.lock`` (shared for app deploy/rollback, exclusive for VPS provisioning)
2. ``<lock_dir>/app-<app_name>.lock`` (exclusive for app deploy/rollback)
"""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from deploykit.config import APP_NAME_RE, SshConfig

DEFAULT_LOCK_DIR = "/run/deploykit/locks"
LOCK_CONTENTION_EXIT_CODE = 73

LockMode = Literal["exclusive", "shared"]


class LockError(RuntimeError):
    """Base error raised when acquiring or managing a DeployKit lock fails."""


class LockContentionError(LockError):
    """Raised when a required lock is already held by another active operation."""

    def __init__(self, message: str, *, holder: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.holder = holder


@dataclass(frozen=True)
class LockSpec:
    """Single lock file path and requested mode."""

    path: str
    mode: LockMode = "exclusive"


@dataclass(frozen=True)
class LocalLockTarget:
    """Acquire locks directly on the local filesystem (used on-host and in tests)."""

    lock_dir: Path = Path(DEFAULT_LOCK_DIR)


@dataclass(frozen=True)
class SshLockTarget:
    """Acquire locks on a remote VPS over a persistent SSH session."""

    ssh: SshConfig
    lock_dir: str = DEFAULT_LOCK_DIR
    connect_timeout: int = 10


LockTarget = LocalLockTarget | SshLockTarget

# Self-contained stdlib script executed on the target host (or locally).
# Holding the flock inside this child process guarantees the kernel releases all
# locks automatically if the CLI exits, crashes, or the SSH connection drops.
_LOCK_HOLDER_SCRIPT = r"""
import fcntl, json, os, sys, time

specs = json.loads(sys.argv[1])
meta_json = sys.argv[2]
timeout = float(sys.argv[3])
deadline = time.monotonic() + max(timeout, 0.0)
fds = []

try:
    for spec in specs:
        path = spec["path"]
        mode = spec["mode"]
        os.makedirs(os.path.dirname(path), mode=0o750, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(path, flags, 0o640)
        flock_op = fcntl.LOCK_EX if mode == "exclusive" else fcntl.LOCK_SH
        while True:
            try:
                fcntl.flock(fd, flock_op | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    holder = {}
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        raw = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
                        if raw:
                            holder = json.loads(raw)
                    except Exception:
                        holder = {}
                    os.close(fd)
                    msg = json.dumps({"path": path, "holder": holder})
                    sys.stdout.write("LOCKED:" + msg + "\n")
                    sys.stdout.flush()
                    sys.exit(73)
                time.sleep(0.05)
        if mode == "exclusive":
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, (meta_json + "\n").encode("utf-8"))
            os.fsync(fd)
        fds.append(fd)

    sys.stdout.write("ACQUIRED\n")
    sys.stdout.flush()
    for line in sys.stdin:
        if line.strip() == "RELEASE":
            break
finally:
    for fd in reversed(fds):
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
"""


def vps_lock_path(*, lock_dir: str | Path = DEFAULT_LOCK_DIR) -> str:
    """Return the canonical POSIX lock file path for VPS-wide shared resources."""
    base = str(lock_dir).rstrip("/")
    return f"{base}/vps.lock"


def app_lock_path(app_name: str, *, lock_dir: str | Path = DEFAULT_LOCK_DIR) -> str:
    """Return the canonical POSIX lock file path for an application."""
    if not APP_NAME_RE.match(app_name):
        raise ValueError(f"Invalid application name for lock: {app_name!r}")
    base = str(lock_dir).rstrip("/")
    return f"{base}/app-{app_name}.lock"


def lock_specs_for_app_operation(
    app_name: str,
    *,
    lock_dir: str | Path = DEFAULT_LOCK_DIR,
) -> list[LockSpec]:
    """Return ordered lock specs for an app deploy/rollback: VPS (shared) -> app (exclusive)."""
    return [
        LockSpec(path=vps_lock_path(lock_dir=lock_dir), mode="shared"),
        LockSpec(path=app_lock_path(app_name, lock_dir=lock_dir), mode="exclusive"),
    ]


def lock_specs_for_vps_operation(*, lock_dir: str | Path = DEFAULT_LOCK_DIR) -> list[LockSpec]:
    """Return ordered lock specs for exclusive VPS provisioning: VPS (exclusive)."""
    return [LockSpec(path=vps_lock_path(lock_dir=lock_dir), mode="exclusive")]


def build_ssh_lock_command(
    target: SshLockTarget,
    specs: list[LockSpec],
    metadata_json: str,
    *,
    wait_timeout: float,
) -> list[str]:
    """Build the SSH command that runs the kernel lock-holder script on the VPS."""
    remote_argv = [
        "python3",
        "-c",
        _LOCK_HOLDER_SCRIPT,
        json.dumps([{"path": s.path, "mode": s.mode} for s in specs]),
        metadata_json,
        str(wait_timeout),
    ]
    remote_cmd = " ".join(shlex.quote(arg) for arg in remote_argv)

    cmd = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"ConnectTimeout={target.connect_timeout}",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-p",
        str(target.ssh.port),
    ]
    if target.ssh.known_hosts_path is not None:
        cmd.extend(["-o", f"UserKnownHostsFile={target.ssh.known_hosts_path}"])
    cmd.append(f"{target.ssh.user}@{target.ssh.host}")
    cmd.append(remote_cmd)
    return cmd


def _build_local_lock_command(
    specs: list[LockSpec],
    metadata_json: str,
    *,
    wait_timeout: float,
) -> list[str]:
    import sys

    return [
        sys.executable,
        "-c",
        _LOCK_HOLDER_SCRIPT,
        json.dumps([{"path": s.path, "mode": s.mode} for s in specs]),
        metadata_json,
        str(wait_timeout),
    ]


def _default_holder_metadata(*, operation: str, app_name: str | None) -> dict[str, object]:
    return {
        "operation": operation,
        "app": app_name or "",
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "acquired_at": datetime.now(UTC).isoformat(),
    }


@dataclass
class HeldLockSession:
    """Active lock session held by a live subprocess."""

    specs: tuple[LockSpec, ...]
    metadata: dict[str, object]
    _proc: subprocess.Popen[str]

    @property
    def alive(self) -> bool:
        """Return True while the lock-holder process is still alive."""
        return self._proc.poll() is None

    def release(self) -> None:
        """Release all held locks and wait for the lock-holder process to exit."""
        if self._proc.poll() is not None:
            return
        try:
            if self._proc.stdin is not None and not self._proc.stdin.closed:
                self._proc.stdin.write("RELEASE\n")
                self._proc.stdin.flush()
                self._proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            self._proc.wait(timeout=5)


@contextmanager
def acquire_locks(
    *,
    target: LockTarget,
    specs: list[LockSpec],
    operation: str,
    app_name: str | None = None,
    wait_timeout: float = 0.0,
) -> Generator[HeldLockSession, None, None]:
    """Acquire one or more locks in order and hold them for the entire block."""
    if not specs:
        raise ValueError("At least one LockSpec is required.")

    metadata = _default_holder_metadata(operation=operation, app_name=app_name)
    metadata_json = json.dumps(metadata, sort_keys=True)

    if isinstance(target, LocalLockTarget):
        cmd = _build_local_lock_command(specs, metadata_json, wait_timeout=wait_timeout)
    else:
        cmd = build_ssh_lock_command(target, specs, metadata_json, wait_timeout=wait_timeout)

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    assert proc.stdout is not None
    status_line = proc.stdout.readline().strip()
    if status_line != "ACQUIRED":
        stderr_output = proc.stderr.read().strip() if proc.stderr is not None else ""
        exit_code = proc.wait(timeout=5)
        if status_line.startswith("LOCKED:"):
            payload = json.loads(status_line.removeprefix("LOCKED:"))
            holder = payload.get("holder") if isinstance(payload, dict) else None
            lock_path = payload.get("path", specs[0].path) if isinstance(payload, dict) else ""
            holder_desc = _format_holder(holder)
            raise LockContentionError(
                f"Lock '{lock_path}' is already held by another active operation ({holder_desc}). "
                "Refusing to start before any mutation.",
                holder=holder if isinstance(holder, dict) else None,
            )
        detail = stderr_output or status_line or f"exit code {exit_code}"
        raise LockError(f"Failed to acquire lock for {operation}: {detail}")

    session = HeldLockSession(specs=tuple(specs), metadata=metadata, _proc=proc)
    try:
        yield session
    finally:
        session.release()


def _format_holder(holder: object) -> str:
    if not isinstance(holder, dict) or not holder:
        return "unknown holder"
    parts: list[str] = []
    for key in ("operation", "app", "pid", "host", "acquired_at"):
        val = holder.get(key)
        if val not in (None, ""):
            parts.append(f"{key}={val}")
    return ", ".join(parts) if parts else "unknown holder"


@contextmanager
def acquire_app_lock(
    *,
    app_name: str,
    target: LockTarget,
    operation: str = "deploy",
    wait_timeout: float = 0.0,
) -> Generator[HeldLockSession, None, None]:
    """Acquire shared VPS lock then exclusive per-application lock before any mutation."""
    specs = lock_specs_for_app_operation(app_name, lock_dir=target.lock_dir)
    with acquire_locks(
        target=target,
        specs=specs,
        operation=operation,
        app_name=app_name,
        wait_timeout=wait_timeout,
    ) as session:
        yield session


@contextmanager
def acquire_vps_lock(
    *,
    target: LockTarget,
    operation: str = "provision",
    app_name: str | None = None,
    wait_timeout: float = 0.0,
) -> Generator[HeldLockSession, None, None]:
    """Acquire the exclusive VPS-wide lock protecting shared host resources."""
    specs = lock_specs_for_vps_operation(lock_dir=target.lock_dir)
    with acquire_locks(
        target=target,
        specs=specs,
        operation=operation,
        app_name=app_name,
        wait_timeout=wait_timeout,
    ) as session:
        yield session
