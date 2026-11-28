"""Schema-safe application rollback under lock with HTTP version verification (issue #30)."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from deploykit.diagnostics import HttpProbeFn, _probe_http_json_release
from deploykit.locking import LocalLockTarget, LockTarget, acquire_app_lock
from deploykit.logs import gunicorn_unit_name
from deploykit.operation_state import OperationTracker

ROLLBACK_UNSAFE_SCHEMA_EXIT_CODE = 3

REQUIRED_RELEASE_MARKERS: tuple[str, ...] = (
    ".artifact.sha256",
    ".venv.ready",
    ".staticfiles.ready",
)

RestartFn = Callable[[str], None]


class RollbackError(RuntimeError):
    """Base error raised when a rollback cannot be completed."""


class RollbackUnsafeSchemaError(RollbackError):
    """Raised when database schema compatibility is incompatible or unknown."""


class SchemaCompatibility(BaseModel):
    """Result of checking whether rolling back from the current release is schema-safe."""

    model_config = ConfigDict(extra="forbid")

    compatible: bool
    reason: str
    migration_status: str = "unknown"
    schema_changed: bool | None = None


class RollbackPlan(BaseModel):
    """Validated rollback selection and schema compatibility assessment."""

    model_config = ConfigDict(extra="forbid")

    app_name: str
    current_release: str
    target_release: str
    compatibility: SchemaCompatibility


class RollbackResult(BaseModel):
    """Outcome of a verified rollback operation."""

    model_config = ConfigDict(extra="forbid")

    app_name: str
    previous_release: str
    restored_release: str
    http_backend_release: str
    http_frontend_release: str


def _read_json_dict(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def evaluate_schema_compatibility(
    *,
    app_dir: Path,
    current_release: str,
) -> SchemaCompatibility:
    """Fail-closed check determining whether rolling back from ``current_release`` is safe."""
    state_dir = app_dir / "shared" / "state"
    mig_data = _read_json_dict(state_dir / f"migrations-{current_release}.json")
    if mig_data is None:
        last_mig = _read_json_dict(state_dir / "last-migrations.json")
        if last_mig is not None and last_mig.get("release_id") == current_release:
            mig_data = last_mig

    if mig_data is None:
        return SchemaCompatibility(
            compatible=False,
            reason=(
                f"Unknown schema compatibility for active release '{current_release}' "
                "(no recorded migration state); refusing automatic rollback."
            ),
            migration_status="unknown",
            schema_changed=None,
        )

    status = str(mig_data.get("status", "unknown"))
    schema_changed = mig_data.get("schema_changed")
    if not isinstance(schema_changed, bool):
        return SchemaCompatibility(
            compatible=False,
            reason=(
                f"Unknown schema_changed flag for active release '{current_release}' "
                f"(status={status}); refusing automatic rollback."
            ),
            migration_status=status,
            schema_changed=None,
        )

    if schema_changed or status not in {"none", "blocked"}:
        return SchemaCompatibility(
            compatible=False,
            reason=(
                f"Active release '{current_release}' modified or may have modified the database "
                f"schema (status={status}, schema_changed={str(schema_changed).lower()}); "
                "refusing automatic rollback."
            ),
            migration_status=status,
            schema_changed=schema_changed,
        )

    return SchemaCompatibility(
        compatible=True,
        reason=(
            f"Database schema unchanged by active release '{current_release}' "
            f"(status={status}, schema_changed=false)."
        ),
        migration_status=status,
        schema_changed=False,
    )


def _ensure_release_prepared(app_dir: Path, release_id: str) -> Path:
    release_dir = app_dir / "releases" / release_id
    if not release_dir.is_dir():
        raise RollbackError(f"Target rollback release directory does not exist: {release_dir}")
    for marker in REQUIRED_RELEASE_MARKERS:
        if not (release_dir / marker).is_file():
            raise RollbackError(
                f"Target rollback release '{release_id}' is incomplete (missing {marker})."
            )
    return release_dir


def plan_local_rollback(
    *,
    app_name: str,
    apps_root: Path = Path("/opt/apps"),
    target_release: str | None = None,
) -> RollbackPlan:
    """Select the previous release and verify schema compatibility before mutating anything."""
    app_dir = apps_root / app_name
    current_link = app_dir / "current"
    if not current_link.is_symlink():
        raise RollbackError(f"Active release symlink not found: {current_link}")

    current_release = Path(os.readlink(current_link)).name
    if not current_release:
        raise RollbackError(f"Unable to determine current release from {current_link}")

    selected = target_release
    if selected is None:
        activation_path = app_dir / "shared" / "state" / "activation.json"
        activation = _read_json_dict(activation_path)
        prev = activation.get("previous_release") if activation is not None else None
        if not isinstance(prev, str) or not prev.strip():
            raise RollbackError(
                f"No previous_release recorded in {activation_path}; "
                "specify --to-release explicitly after verifying state."
            )
        selected = prev.strip()

    if selected == current_release:
        raise RollbackError(f"Release '{selected}' is already active; nothing to roll back.")

    _ensure_release_prepared(app_dir, selected)
    compatibility = evaluate_schema_compatibility(
        app_dir=app_dir,
        current_release=current_release,
    )
    return RollbackPlan(
        app_name=app_name,
        current_release=current_release,
        target_release=selected,
        compatibility=compatibility,
    )


def _default_restart_service(app_name: str) -> None:
    unit = gunicorn_unit_name(app_name)
    proc = subprocess.run(
        ["systemctl", "restart", unit],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise RollbackError(f"Failed to restart {unit}: {detail}")


def _switch_current_atomically(app_dir: Path, target_release: str) -> None:
    target_path = str(app_dir / "releases" / target_release)
    tmp_link = app_dir / "current.deploykit-rollback"
    if tmp_link.is_symlink() or tmp_link.exists():
        tmp_link.unlink()
    os.symlink(target_path, tmp_link)
    os.replace(tmp_link, app_dir / "current")


def execute_local_rollback(
    *,
    app_name: str,
    domain: str,
    state_dir: Path,
    lock_target: LockTarget,
    apps_root: Path = Path("/opt/apps"),
    target_release: str | None = None,
    healthcheck_path: str = "/healthz/",
    frontend_marker_path: str = "/deploykit-release.json",
    http_base_url: str = "http://127.0.0.1",
    http_timeout: float = 2.0,
    acknowledge_uncertain: bool = False,
    restart_fn: RestartFn = _default_restart_service,
    http_probe: HttpProbeFn = _probe_http_json_release,
) -> RollbackResult:
    """Roll back to a compatible previous release under lock and verify served HTTP versions."""
    tracker = OperationTracker(
        state_dir=state_dir,
        app_name=app_name,
        domain=domain,
        operation="rollback",
        release_id=target_release,
    )
    tracker.check_previous_state(acknowledge_uncertain=acknowledge_uncertain)

    with acquire_app_lock(app_name=app_name, target=lock_target, operation="rollback"):
        tracker.start()
        tracker.confirm_step("lock_acquired")

        plan = plan_local_rollback(
            app_name=app_name,
            apps_root=apps_root,
            target_release=target_release,
        )
        if not plan.compatibility.compatible:
            tracker.mark_failed(plan.compatibility.reason)
            raise RollbackUnsafeSchemaError(plan.compatibility.reason)

        tracker.confirm_step("schema_checked")
        app_dir = apps_root / app_name

        tracker.begin_step("switch_current")
        activation_file = app_dir / "shared" / "state" / "activation.json"
        activation_file.parent.mkdir(parents=True, exist_ok=True)
        activation_payload = {
            "app": app_name,
            "previous_target": str(app_dir / "releases" / plan.current_release),
            "previous_release": plan.current_release,
            "new_target": str(app_dir / "releases" / plan.target_release),
            "new_release": plan.target_release,
            "activated_at": datetime.now(UTC).isoformat(),
            "operation": "rollback",
        }
        tmp_act = activation_file.with_suffix(".json.tmp")
        tmp_act.write_text(json.dumps(activation_payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_act, activation_file)

        _switch_current_atomically(app_dir, plan.target_release)
        tracker.confirm_step("switch_current")

        tracker.begin_step("restart_service")
        try:
            restart_fn(app_name)
        except Exception as exc:
            tracker.mark_failed(str(exc))
            raise
        tracker.confirm_step("restart_service")

        tracker.begin_step("verify_http")
        be_status, be_rel, be_err = http_probe(
            http_base_url, healthcheck_path, domain, http_timeout
        )
        fe_status, fe_rel, fe_err = http_probe(
            http_base_url, frontend_marker_path, domain, http_timeout
        )
        if be_status != "ok" or be_rel != plan.target_release:
            msg = (
                f"Rollback HTTP backend check failed for '{app_name}': "
                f"expected '{plan.target_release}', observed '{be_rel or be_status}'"
                + (f" ({be_err})" if be_err else "")
            )
            tracker.mark_failed(msg)
            raise RollbackError(msg)
        if fe_status != "ok" or fe_rel != plan.target_release:
            msg = (
                f"Rollback HTTP frontend check failed for '{app_name}': "
                f"expected '{plan.target_release}', observed '{fe_rel or fe_status}'"
                + (f" ({fe_err})" if fe_err else "")
            )
            tracker.mark_failed(msg)
            raise RollbackError(msg)

        tracker.confirm_step("verify_http")
        tracker.mark_succeeded()
        return RollbackResult(
            app_name=app_name,
            previous_release=plan.current_release,
            restored_release=plan.target_release,
            http_backend_release=be_rel,
            http_frontend_release=fe_rel,
        )


def default_local_lock_target(lock_dir: Path) -> LocalLockTarget:
    """Helper returning a LocalLockTarget for on-host or test rollback runs."""
    return LocalLockTarget(lock_dir=lock_dir)
