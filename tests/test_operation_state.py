"""Tests for interrupted SSH operation tracking and recovery guidance (issue #27)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from deploykit.operation_state import (
    UNCERTAIN_STATE_EXIT_CODE,
    OperationTracker,
    UncertainOperationError,
    detect_ssh_interruption,
    format_recovery_checks,
)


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


def test_detect_ssh_interruption_flags_exit_255_dropped_lock_and_ssh_disconnect_errors() -> None:
    assert detect_ssh_interruption(exit_code=255) is True
    assert detect_ssh_interruption(exit_code=-15) is True
    assert detect_ssh_interruption(exit_code=0, lock_alive=False) is True
    assert detect_ssh_interruption(exit_code=1, stderr="ssh: Connection reset by peer") is True
    assert detect_ssh_interruption(exit_code=1, stderr="client_loop: send disconnect") is True
    assert detect_ssh_interruption(exit_code=0, lock_alive=True) is False
    assert detect_ssh_interruption(exit_code=2, stderr="normal validation failure") is False


def test_tracker_preserves_last_confirmed_step_and_blocks_blind_retry(tmp_path: Path) -> None:
    tracker = OperationTracker(
        state_dir=tmp_path / "state",
        app_name="app_alpha",
        domain="app-alpha.example.com",
        operation="deploy",
        release_id="r42",
    )
    tracker.start()
    tracker.confirm_step("prepare_release")
    tracker.begin_step("migrate")
    record = tracker.mark_uncertain("SSH connection lost during migrate")

    assert record.status == "uncertain"
    assert record.last_confirmed_step == "prepare_release"
    assert record.current_step == "migrate"

    checklist = format_recovery_checks(record)
    assert "prepare_release" in checklist
    assert "migrate" in checklist
    assert "readlink -f /opt/apps/app_alpha/current" in checklist
    assert "last-migrations.json" in checklist
    assert "app-alpha.example.com" in checklist

    with pytest.raises(UncertainOperationError) as exc_info:
        tracker.check_previous_state(acknowledge_uncertain=False)
    assert "UNCERTAIN" in str(exc_info.value)

    # Explicit acknowledgment after verifying remote state allows retry.
    tracker.check_previous_state(acknowledge_uncertain=True)


def test_cli_reports_uncertain_state_on_ssh_drop_and_guides_retry(tmp_path: Path) -> None:
    cfg = _write_config(tmp_path, "app_alpha")
    lock_dir = tmp_path / "locks"
    state_dir = tmp_path / "state"
    retry_mutation = tmp_path / "retry_mutated.marker"

    # Simulate a slow remote operation whose SSH connection drops (OpenSSH exit code 255).
    interrupted = subprocess.run(
        [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(cfg),
            "--operation",
            "deploy",
            "--release-id",
            "r99",
            "--step",
            "activate_release",
            "--local-lock-dir",
            str(lock_dir),
            "--state-dir",
            str(state_dir),
            "--",
            sys.executable,
            "-c",
            "import sys; sys.exit(255)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert interrupted.returncode == UNCERTAIN_STATE_EXIT_CODE
    assert "UNCERTAIN" in interrupted.stderr
    assert "lock_acquired" in interrupted.stderr
    assert "activate_release" in interrupted.stderr
    assert "readlink -f /opt/apps/app_alpha/current" in interrupted.stderr

    saved = json.loads((state_dir / "app_alpha-last-operation.json").read_text(encoding="utf-8"))
    assert saved["status"] == "uncertain"
    assert saved["last_confirmed_step"] == "lock_acquired"
    assert saved["current_step"] == "activate_release"
    assert saved["release_id"] == "r99"

    # Re-running without acknowledging uncertain state must refuse before any mutation
    # and tell the operator how to verify remote state.
    blind_retry = subprocess.run(
        [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(cfg),
            "--operation",
            "deploy",
            "--local-lock-dir",
            str(lock_dir),
            "--state-dir",
            str(state_dir),
            "--",
            sys.executable,
            "-c",
            f"import pathlib; pathlib.Path({str(retry_mutation)!r}).write_text('mutated\\n')",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert blind_retry.returncode == UNCERTAIN_STATE_EXIT_CODE
    assert "Verify remote VPS state" in blind_retry.stderr
    assert "--acknowledge-uncertain" in blind_retry.stderr
    assert not retry_mutation.exists()

    # After verifying remote state, retrying with --acknowledge-uncertain succeeds.
    acknowledged_retry = subprocess.run(
        [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(cfg),
            "--operation",
            "deploy",
            "--release-id",
            "r100",
            "--step",
            "activate_release",
            "--acknowledge-uncertain",
            "--local-lock-dir",
            str(lock_dir),
            "--state-dir",
            str(state_dir),
            "--",
            sys.executable,
            "-c",
            f"import pathlib; pathlib.Path({str(retry_mutation)!r}).write_text('ok\\n')",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert acknowledged_retry.returncode == 0
    assert retry_mutation.exists()

    final_state = json.loads(
        (state_dir / "app_alpha-last-operation.json").read_text(encoding="utf-8")
    )
    assert final_state["status"] == "succeeded"
    assert final_state["last_confirmed_step"] == "activate_release"
