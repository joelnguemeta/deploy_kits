"""Post-failure release state collection and diagnostic reporting (issue #28)."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from deploykit.config import DeployKitConfig
from deploykit.operation_state import OperationTracker

HttpStatus = Literal["ok", "unavailable", "unknown"]
HttpProbeFn = Callable[[str, str, str, float], tuple[HttpStatus, str | None, str | None]]


class HttpObservedVersion(BaseModel):
    """Versions currently observable over HTTP through the application virtual host."""

    model_config = ConfigDict(extra="forbid")

    backend_release: str | None = None
    backend_status: HttpStatus = "unknown"
    frontend_release: str | None = None
    frontend_status: HttpStatus = "unknown"
    detail: str | None = None


class MigrationSummary(BaseModel):
    """Summary of the latest recorded Django migration state on the VPS."""

    model_config = ConfigDict(extra="forbid")

    status: str = "unknown"
    release_id: str | None = None
    schema_changed: bool | None = None


class ReleaseStatusReport(BaseModel):
    """Complete release diagnostic snapshot (before or after switch, including HTTP down)."""

    model_config = ConfigDict(extra="forbid")

    app_name: str
    domain: str
    operation: str = "unknown"
    status: str = "unknown"
    target_release: str | None = None
    last_confirmed_step: str | None = None
    failed_step: str | None = None
    switched: bool = False
    current_target: str | None = None
    current_release: str | None = None
    previous_release: str | None = None
    migrations: MigrationSummary = MigrationSummary()
    http_observed: HttpObservedVersion = HttpObservedVersion()


def _probe_http_json_release(
    base_url: str,
    path: str,
    host_header: str,
    timeout: float,
) -> tuple[HttpStatus, str | None, str | None]:
    url = f"{base_url.rstrip('/')}{path}"
    req = urllib.request.Request(url, headers={"Host": host_header})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return "unavailable", None, f"HTTP {resp.status}"
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        return "unavailable", None, f"HTTP {err.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return "unavailable", None, str(exc)

    try:
        data = json.loads(raw)
    except ValueError:
        return "unknown", None, "non-JSON response"

    if isinstance(data, dict):
        rel = data.get("release_id")
        if isinstance(rel, str) and rel.strip():
            return "ok", rel.strip(), None
    return "unknown", None, "missing release_id in response"


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _build_report_from_snapshot(
    *,
    app_name: str,
    domain: str,
    state_dir: Path,
    snapshot: dict[str, Any],
) -> ReleaseStatusReport:
    tracker = OperationTracker(
        state_dir=state_dir,
        app_name=app_name,
        domain=domain,
        operation="status",
    )
    prev_op = tracker.load_previous()

    current_target = snapshot.get("current_target")
    current_release = (
        Path(current_target).name if isinstance(current_target, str) and current_target else None
    )

    activation = snapshot.get("activation")
    previous_release = None
    if isinstance(activation, dict):
        prev_rel = activation.get("previous_release")
        if isinstance(prev_rel, str) and prev_rel:
            previous_release = prev_rel

    mig_raw = snapshot.get("migrations")
    migrations = MigrationSummary()
    if isinstance(mig_raw, dict):
        migrations = MigrationSummary(
            status=str(mig_raw.get("status", "unknown")),
            release_id=str(mig_raw["release_id"]) if mig_raw.get("release_id") else None,
            schema_changed=mig_raw.get("schema_changed")
            if isinstance(mig_raw.get("schema_changed"), bool)
            else None,
        )

    http_raw = snapshot.get("http_observed")
    http_observed = (
        HttpObservedVersion.model_validate(http_raw)
        if isinstance(http_raw, dict)
        else HttpObservedVersion()
    )

    target_release = prev_op.release_id if prev_op is not None else None
    switched = bool(
        (target_release is not None and current_release == target_release)
        or (
            prev_op is not None
            and prev_op.last_confirmed_step in {"activate_release", "switch_current", "verify_http"}
        )
    )

    return ReleaseStatusReport(
        app_name=app_name,
        domain=domain,
        operation=prev_op.operation if prev_op is not None else "unknown",
        status=prev_op.status if prev_op is not None else "unknown",
        target_release=target_release,
        last_confirmed_step=prev_op.last_confirmed_step if prev_op is not None else None,
        failed_step=prev_op.current_step if prev_op is not None else None,
        switched=switched,
        current_target=current_target if isinstance(current_target, str) else None,
        current_release=current_release,
        previous_release=previous_release,
        migrations=migrations,
        http_observed=http_observed,
    )


def collect_local_release_status(
    *,
    app_name: str,
    domain: str,
    state_dir: Path,
    apps_root: Path = Path("/opt/apps"),
    healthcheck_path: str = "/healthz/",
    frontend_marker_path: str = "/deploykit-release.json",
    http_base_url: str = "http://127.0.0.1",
    http_timeout: float = 2.0,
    http_probe: HttpProbeFn = _probe_http_json_release,
) -> ReleaseStatusReport:
    """Collect release state locally (on-host or in deterministic test fixtures)."""
    app_dir = apps_root / app_name
    current_link = app_dir / "current"
    current_target: str | None = None
    if current_link.is_symlink():
        current_target = os.readlink(current_link)

    activation = _read_json_file(app_dir / "shared" / "state" / "activation.json")
    migrations = _read_json_file(app_dir / "shared" / "state" / "last-migrations.json")

    be_status, be_rel, be_err = http_probe(http_base_url, healthcheck_path, domain, http_timeout)
    fe_status, fe_rel, fe_err = http_probe(
        http_base_url, frontend_marker_path, domain, http_timeout
    )
    details = [d for d in (be_err, fe_err) if d]

    snapshot: dict[str, Any] = {
        "current_target": current_target,
        "activation": activation,
        "migrations": migrations,
        "http_observed": {
            "backend_release": be_rel,
            "backend_status": be_status,
            "frontend_release": fe_rel,
            "frontend_status": fe_status,
            "detail": "; ".join(details) if details else None,
        },
    }
    return _build_report_from_snapshot(
        app_name=app_name,
        domain=domain,
        state_dir=state_dir,
        snapshot=snapshot,
    )


_REMOTE_STATUS_SCRIPT = r"""
import json, os, pathlib, sys, urllib.error, urllib.request

app_name, domain, apps_root, health_path, fe_path, base_url = sys.argv[1:7]
app_dir = pathlib.Path(apps_root) / app_name
current_link = app_dir / "current"
current_target = os.readlink(current_link) if current_link.is_symlink() else None

def read_json(p):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None

def probe(path):
    req = urllib.request.Request(base_url.rstrip("/") + path, headers={"Host": domain})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=2.0) as resp:
            if resp.status != 200:
                return "unavailable", None, f"HTTP {resp.status}"
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        return "unavailable", None, f"HTTP {err.code}"
    except Exception as exc:
        return "unavailable", None, str(exc)
    try:
        data = json.loads(raw)
    except ValueError:
        return "unknown", None, "non-JSON response"
    rel = data.get("release_id") if isinstance(data, dict) else None
    if isinstance(rel, str) and rel.strip():
        return "ok", rel.strip(), None
    return "unknown", None, "missing release_id in response"

be_s, be_r, be_e = probe(health_path)
fe_s, fe_r, fe_e = probe(fe_path)
details = [d for d in (be_e, fe_e) if d]
print(json.dumps({
    "current_target": current_target,
    "activation": read_json(app_dir / "shared" / "state" / "activation.json"),
    "migrations": read_json(app_dir / "shared" / "state" / "last-migrations.json"),
    "http_observed": {
        "backend_release": be_r,
        "backend_status": be_s,
        "frontend_release": fe_r,
        "frontend_status": fe_s,
        "detail": "; ".join(details) if details else None,
    },
}))
"""


def collect_remote_release_status(
    config: DeployKitConfig,
    *,
    state_dir: Path,
    apps_root: str = "/opt/apps",
    http_base_url: str = "http://127.0.0.1",
) -> ReleaseStatusReport:
    """Collect release state over SSH (read-only) and merge with local confirmed step state."""
    remote_argv = [
        "python3",
        "-c",
        _REMOTE_STATUS_SCRIPT,
        config.app.name,
        config.app.domain,
        apps_root,
        config.backend.healthcheck_path,
        "/deploykit-release.json",
        http_base_url,
    ]
    cmd = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=10",
        "-p",
        str(config.ssh.port),
    ]
    if config.ssh.known_hosts_path is not None:
        cmd.extend(["-o", f"UserKnownHostsFile={config.ssh.known_hosts_path}"])
    cmd.append(f"{config.ssh.user}@{config.ssh.host}")
    cmd.append(" ".join(shlex.quote(arg) for arg in remote_argv))

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        snapshot: dict[str, Any] = {
            "http_observed": {
                "backend_status": "unavailable",
                "frontend_status": "unavailable",
                "detail": proc.stderr.strip() or f"SSH exited with code {proc.returncode}",
            }
        }
    else:
        try:
            snapshot = json.loads(proc.stdout)
        except ValueError:
            snapshot = {
                "http_observed": {
                    "backend_status": "unknown",
                    "frontend_status": "unknown",
                    "detail": "invalid JSON from remote status probe",
                }
            }
    return _build_report_from_snapshot(
        app_name=config.app.name,
        domain=config.app.domain,
        state_dir=state_dir,
        snapshot=snapshot,
    )


def _format_http_version(status: HttpStatus, release: str | None) -> str:
    if status == "ok" and release is not None:
        return release
    if status == "unavailable":
        return "unknown (service unavailable)"
    return "unknown (unverified HTTP response)"


def format_release_status(report: ReleaseStatusReport) -> str:
    """Format a ReleaseStatusReport into a clear human-readable diagnostic."""
    phase = "after switch" if report.switched else "before switch"
    confirmed = report.last_confirmed_step or "none"
    failed_step = report.failed_step or "none"
    current_desc = (
        f"{report.current_release} ({report.current_target})"
        if report.current_target
        else "not set"
    )
    prev_desc = report.previous_release or "none"
    schema_desc = (
        "unknown"
        if report.migrations.schema_changed is None
        else str(report.migrations.schema_changed).lower()
    )
    be_desc = _format_http_version(
        report.http_observed.backend_status, report.http_observed.backend_release
    )
    fe_desc = _format_http_version(
        report.http_observed.frontend_status, report.http_observed.frontend_release
    )
    lines = [
        f"Release status for '{report.app_name}' ({report.domain}):",
        f"  Operation           : {report.operation} (status={report.status}, phase={phase})",
        f"  Last confirmed step : {confirmed}",
        f"  Interrupted/failed  : {failed_step}",
        f"  Current symlink     : {current_desc}",
        f"  Previous release    : {prev_desc}",
        f"  Migrations          : status={report.migrations.status}, schema_changed={schema_desc}",
        f"  HTTP backend version: {be_desc}",
        f"  HTTP frontend build : {fe_desc}",
    ]
    if report.http_observed.detail:
        lines.append(f"  HTTP detail         : {report.http_observed.detail}")
    return "\n".join(lines)
