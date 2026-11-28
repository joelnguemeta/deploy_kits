"""Tests for schema-safe locked rollback and HTTP health verification (issue #30)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from deploykit.cli import app
from deploykit.diagnostics import HttpStatus
from deploykit.locking import LOCK_CONTENTION_EXIT_CODE, LocalLockTarget, acquire_app_lock
from deploykit.rollback import (
    REQUIRED_RELEASE_MARKERS,
    ROLLBACK_UNSAFE_SCHEMA_EXIT_CODE,
    RollbackError,
    RollbackUnsafeSchemaError,
    execute_local_rollback,
)

runner = CliRunner()


def _write_config(tmp_path: Path, app_name: str = "app_alpha") -> Path:
    cfg = tmp_path / f"{app_name}.yml"
    domain_label = app_name.replace("_", "-")
    cfg.write_text(
        f"""\
schema_version: 1
app:
  name: {app_name}
  domain: {domain_label}.example.com
ssh:
  host: 203.0.113.10
  port: 22
  user: deploy
backend:
  path: backend
  wsgi_module: config.wsgi:application
frontend:
  build_path: frontend/dist
secrets:
  required:
    - DJANGO_SECRET_KEY
""",
        encoding="utf-8",
    )
    return cfg


def _setup_two_releases(
    tmp_path: Path,
    *,
    app_name: str = "app_alpha",
    migration_state: dict[str, object] | None = None,
) -> tuple[Path, Path]:
    apps_root = tmp_path / "apps"
    app_dir = apps_root / app_name
    (app_dir / "shared" / "state").mkdir(parents=True)
    for rid in ("r1", "r2"):
        rdir = app_dir / "releases" / rid
        rdir.mkdir(parents=True)
        for marker in REQUIRED_RELEASE_MARKERS:
            (rdir / marker).write_text("ok\n", encoding="utf-8")

    os.symlink(str(app_dir / "releases" / "r2"), app_dir / "current")
    (app_dir / "shared" / "state" / "activation.json").write_text(
        json.dumps({"previous_release": "r1", "new_release": "r2"}) + "\n",
        encoding="utf-8",
    )
    if migration_state is not None:
        (app_dir / "shared" / "state" / "migrations-r2.json").write_text(
            json.dumps(migration_state) + "\n",
            encoding="utf-8",
        )
    return apps_root, app_dir


def test_rollback_restores_a1_on_compatible_schema_and_verifies_http(tmp_path: Path) -> None:
    apps_root, app_dir = _setup_two_releases(
        tmp_path,
        migration_state={"release_id": "r2", "status": "none", "schema_changed": False},
    )
    lock_target = LocalLockTarget(lock_dir=tmp_path / "locks")
    state_dir = tmp_path / "op_state"
    restarted: list[str] = []

    def fake_restart(app_name: str) -> None:
        restarted.append(app_name)

    def fake_probe(
        _base_url: str, path: str, host: str, _timeout: float
    ) -> tuple[HttpStatus, str | None, str | None]:
        assert host == "app-alpha.example.com"
        # After restart, service serves the currently linked release (r1).
        served = Path(os.readlink(app_dir / "current")).name
        if path in {"/healthz/", "/deploykit-release.json"}:
            return "ok", served, None
        return "unavailable", None, "HTTP 404"

    result = execute_local_rollback(
        app_name="app_alpha",
        domain="app-alpha.example.com",
        state_dir=state_dir,
        lock_target=lock_target,
        apps_root=apps_root,
        restart_fn=fake_restart,
        http_probe=fake_probe,
    )

    assert result.previous_release == "r2"
    assert result.restored_release == "r1"
    assert result.http_backend_release == "r1"
    assert result.http_frontend_release == "r1"
    assert Path(os.readlink(app_dir / "current")).name == "r1"
    assert restarted == ["app_alpha"]


def test_rollback_refuses_unknown_schema_compatibility_and_keeps_current_intact(
    tmp_path: Path,
) -> None:
    cfg = _write_config(tmp_path)
    apps_root, app_dir = _setup_two_releases(tmp_path, migration_state=None)
    lock_dir = tmp_path / "locks"
    state_dir = tmp_path / "op_state"

    cli_res = runner.invoke(
        app,
        [
            "rollback",
            "--config",
            str(cfg),
            "--local-apps-root",
            str(apps_root),
            "--local-lock-dir",
            str(lock_dir),
            "--state-dir",
            str(state_dir),
        ],
    )
    assert cli_res.exit_code == ROLLBACK_UNSAFE_SCHEMA_EXIT_CODE
    assert "Unknown schema compatibility" in cli_res.output
    assert Path(os.readlink(app_dir / "current")).name == "r2"


def test_rollback_refuses_when_schema_changed_and_keeps_current_intact(tmp_path: Path) -> None:
    apps_root, app_dir = _setup_two_releases(
        tmp_path,
        migration_state={"release_id": "r2", "status": "applied", "schema_changed": True},
    )
    restarted: list[str] = []

    with pytest.raises(RollbackUnsafeSchemaError, match="modified"):
        execute_local_rollback(
            app_name="app_alpha",
            domain="app-alpha.example.com",
            state_dir=tmp_path / "op_state",
            lock_target=LocalLockTarget(lock_dir=tmp_path / "locks"),
            apps_root=apps_root,
            restart_fn=restarted.append,
        )

    assert Path(os.readlink(app_dir / "current")).name == "r2"
    assert restarted == []


def test_rollback_fails_when_http_serves_wrong_version_and_respects_lock(tmp_path: Path) -> None:
    cfg = _write_config(tmp_path)
    apps_root, app_dir = _setup_two_releases(
        tmp_path,
        migration_state={"release_id": "r2", "status": "none", "schema_changed": False},
    )
    lock_dir = tmp_path / "locks"
    lock_target = LocalLockTarget(lock_dir=lock_dir)

    # Active lock blocks rollback before touching current.
    with acquire_app_lock(app_name="app_alpha", target=lock_target, operation="deploy"):
        locked_res = runner.invoke(
            app,
            [
                "rollback",
                "--config",
                str(cfg),
                "--local-apps-root",
                str(apps_root),
                "--local-lock-dir",
                str(lock_dir),
                "--state-dir",
                str(tmp_path / "op_state"),
            ],
        )
        assert locked_res.exit_code == LOCK_CONTENTION_EXIT_CODE
        assert Path(os.readlink(app_dir / "current")).name == "r2"

    # If HTTP still reports stale r2 after restart, rollback fails explicitly.
    def stale_probe(
        _base_url: str, _path: str, _host: str, _timeout: float
    ) -> tuple[HttpStatus, str | None, str | None]:
        return "ok", "r2", None

    with pytest.raises(RollbackError, match="expected 'r1', observed 'r2'"):
        execute_local_rollback(
            app_name="app_alpha",
            domain="app-alpha.example.com",
            state_dir=tmp_path / "op_state",
            lock_target=lock_target,
            apps_root=apps_root,
            restart_fn=lambda _: None,
            http_probe=stale_probe,
        )
