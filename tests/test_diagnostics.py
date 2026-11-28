"""Tests for post-failure release status reporting (issue #28)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from typer.testing import CliRunner

from deploykit.cli import app
from deploykit.diagnostics import HttpStatus, collect_local_release_status, format_release_status
from deploykit.operation_state import OperationTracker

runner = CliRunner()


def _write_config(tmp_path: Path, app_name: str = "app_alpha") -> Path:
    cfg = tmp_path / f"{app_name}.yml"
    cfg.write_text(
        f"""\
schema_version: 1
app:
  name: {app_name}
  domain: app-alpha.example.com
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


def _fake_probe(backend_release: str, frontend_release: str):
    def _probe(
        _base_url: str, path: str, host: str, _timeout: float
    ) -> tuple[HttpStatus, str | None, str | None]:
        assert host == "app-alpha.example.com"
        if path == "/healthz/":
            return "ok", backend_release, None
        if path == "/deploykit-release.json":
            return "ok", frontend_release, None
        return "unavailable", None, "HTTP 404"

    return _probe


def test_status_distinguishes_failure_before_switch_vs_after_switch(tmp_path: Path) -> None:
    apps_root = tmp_path / "apps"
    app_dir = apps_root / "app_alpha"
    state_dir = tmp_path / "op_state"
    (app_dir / "releases" / "r1").mkdir(parents=True)
    (app_dir / "releases" / "r2").mkdir(parents=True)
    (app_dir / "shared" / "state").mkdir(parents=True)
    os.symlink(str(app_dir / "releases" / "r1"), app_dir / "current")

    # Case 1: Failure BEFORE switch (e.g. migrations blocked for r2; current still points to r1).
    (app_dir / "shared" / "state" / "last-migrations.json").write_text(
        json.dumps({"release_id": "r2", "status": "blocked", "schema_changed": False}),
        encoding="utf-8",
    )
    tracker = OperationTracker(
        state_dir=state_dir,
        app_name="app_alpha",
        domain="app-alpha.example.com",
        operation="deploy",
        release_id="r2",
    )
    tracker.start()
    tracker.confirm_step("collectstatic")
    tracker.begin_step("migrate")
    tracker.mark_failed("Pending migrations require --allow-migrations")

    before_report = collect_local_release_status(
        app_name="app_alpha",
        domain="app-alpha.example.com",
        state_dir=state_dir,
        apps_root=apps_root,
        http_probe=_fake_probe("r1", "r1"),
    )

    before_text = format_release_status(before_report)
    assert before_report.switched is False
    assert before_report.current_release == "r1"
    assert before_report.migrations.status == "blocked"
    assert before_report.migrations.schema_changed is False
    assert before_report.http_observed.backend_release == "r1"
    assert before_report.http_observed.frontend_release == "r1"
    assert "phase=before switch" in before_text
    assert "Last confirmed step : collectstatic" in before_text

    # Case 2: Failure AFTER switch (current moved to r2, migrations applied, verify_http failed).
    os.unlink(app_dir / "current")
    os.symlink(str(app_dir / "releases" / "r2"), app_dir / "current")
    (app_dir / "shared" / "state" / "activation.json").write_text(
        json.dumps({"previous_release": "r1", "new_release": "r2"}),
        encoding="utf-8",
    )
    (app_dir / "shared" / "state" / "last-migrations.json").write_text(
        json.dumps({"release_id": "r2", "status": "applied", "schema_changed": True}),
        encoding="utf-8",
    )
    tracker.confirm_step("activate_release")
    tracker.begin_step("verify_http")
    tracker.mark_failed("Stale frontend build detected")

    after_report = collect_local_release_status(
        app_name="app_alpha",
        domain="app-alpha.example.com",
        state_dir=state_dir,
        apps_root=apps_root,
        http_probe=_fake_probe("r2", "r1"),
    )

    after_text = format_release_status(after_report)
    assert after_report.switched is True
    assert after_report.current_release == "r2"
    assert after_report.previous_release == "r1"
    assert after_report.migrations.status == "applied"
    assert after_report.migrations.schema_changed is True
    assert after_report.http_observed.backend_release == "r2"
    assert after_report.http_observed.frontend_release == "r1"
    assert "phase=after switch" in after_text
    assert "Previous release    : r1" in after_text


def test_cli_status_explicitly_reports_unknown_http_when_service_unavailable(
    tmp_path: Path,
) -> None:
    cfg = _write_config(tmp_path)
    apps_root = tmp_path / "apps"
    app_dir = apps_root / "app_alpha"
    state_dir = tmp_path / "op_state"
    (app_dir / "releases" / "r2").mkdir(parents=True)
    (app_dir / "shared" / "state").mkdir(parents=True)
    os.symlink(str(app_dir / "releases" / "r2"), app_dir / "current")

    dead_url = "http://127.0.0.1:1"

    text_result = runner.invoke(
        app,
        [
            "status",
            "--config",
            str(cfg),
            "--state-dir",
            str(state_dir),
            "--local-apps-root",
            str(apps_root),
            "--http-base-url",
            dead_url,
        ],
    )
    assert text_result.exit_code == 0, text_result.output
    assert "HTTP backend version: unknown (service unavailable)" in text_result.stdout
    assert "HTTP frontend build : unknown (service unavailable)" in text_result.stdout

    json_result = runner.invoke(
        app,
        [
            "status",
            "--config",
            str(cfg),
            "--state-dir",
            str(state_dir),
            "--local-apps-root",
            str(apps_root),
            "--http-base-url",
            dead_url,
            "--json",
        ],
    )
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.stdout)
    assert payload["current_release"] == "r2"
    assert payload["http_observed"]["backend_status"] == "unavailable"
    assert payload["http_observed"]["backend_release"] is None
    assert payload["http_observed"]["frontend_status"] == "unavailable"
    assert payload["http_observed"]["frontend_release"] is None
