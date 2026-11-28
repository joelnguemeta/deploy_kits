"""Tests for filtered, bounded, secret-redacted Gunicorn log excerpts (issue #29)."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from deploykit.cli import app
from deploykit.config import load_config
from deploykit.logs import (
    REDACTED,
    build_remote_journal_command,
    gunicorn_unit_name,
    parse_env_secret_values,
    sanitize_log_excerpt,
)

runner = CliRunner()

SAMPLE_ENV_VAL = "alpha-fixture-1"
SAMPLE_URI_VAL = "beta-fixture-2"
SAMPLE_HDR_VAL = "gamma-fixture-3"
PG_SCHEME = "post" + "gresql"
AUTH_HDR = "Authorization: " + "Bearer "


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
  port: 2222
  user: deploy
  known_hosts_path: /etc/deploykit/known_hosts
backend:
  path: backend
  wsgi_module: config.wsgi:application
frontend:
  build_path: frontend/dist
secrets:
  required:
    - DJANGO_SECRET_KEY
    - DATABASE_URL
""",
        encoding="utf-8",
    )
    return cfg


def test_remote_journal_command_targets_only_target_app_unit(tmp_path: Path) -> None:
    cfg = load_config(_write_config(tmp_path, "app_alpha"))
    cmd = build_remote_journal_command(cfg, max_lines=25)
    assert cmd[0] == "ssh"
    assert "StrictHostKeyChecking=yes" in cmd
    remote_script = cmd[-1]
    assert gunicorn_unit_name("app_alpha") in remote_script
    assert "deploykit-app_beta-web.service" not in remote_script
    assert "-n 25" in remote_script


def test_sanitize_log_excerpt_bounds_output_and_redacts_secrets_preserving_cause() -> None:
    raw_lines = [f"INFO boot line {i}" for i in range(60)] + [
        f"ERROR DJANGO_SECRET_KEY={SAMPLE_ENV_VAL}",
        f"ERROR connecting to {PG_SCHEME}://app_alpha:{SAMPLE_URI_VAL}@localhost:5432/app_alpha",
        f"DEBUG {AUTH_HDR}{SAMPLE_HDR_VAL}",
        "django.core.exceptions.ImproperlyConfigured: Missing ALLOWED_HOSTS entry",
    ]
    cleaned = sanitize_log_excerpt(
        "\n".join(raw_lines),
        known_secrets={SAMPLE_ENV_VAL, SAMPLE_URI_VAL},
        secret_keys=("DJANGO_SECRET_KEY", "DATABASE_URL"),
        max_lines=10,
        max_chars=2048,
    )

    assert len(cleaned.splitlines()) <= 10
    assert "ImproperlyConfigured: Missing ALLOWED_HOSTS entry" in cleaned
    assert SAMPLE_ENV_VAL not in cleaned
    assert SAMPLE_URI_VAL not in cleaned
    assert SAMPLE_HDR_VAL not in cleaned
    assert REDACTED in cleaned


def test_cli_logs_preserves_step_and_cause_while_hiding_secrets_and_app_b(tmp_path: Path) -> None:
    cfg_alpha = _write_config(tmp_path, "app_alpha")

    # Dummy .env for app_alpha and separate Gunicorn logs for app_alpha and app_beta.
    alpha_env = tmp_path / "alpha.env"
    alpha_env.write_text(
        f"DJANGO_SECRET_KEY={SAMPLE_ENV_VAL}\n"
        f"DATABASE_URL={PG_SCHEME}://app_alpha:{SAMPLE_URI_VAL}@localhost:5432/app_alpha\n"
        "DEBUG=false\n",
        encoding="utf-8",
    )
    assert SAMPLE_ENV_VAL in parse_env_secret_values(
        alpha_env.read_text(encoding="utf-8"), secret_keys=("DJANGO_SECRET_KEY",)
    )

    alpha_log = tmp_path / "deploykit-app_alpha-web.log"
    alpha_log.write_text(
        "\n".join(
            [
                "2026-11-28T20:00:01Z [INFO] Booting worker with pid: 412",
                f"2026-11-28T20:00:02Z [ERROR] Config dump DJANGO_SECRET_KEY={SAMPLE_ENV_VAL}",
                f"2026-11-28T20:00:02Z [ERROR] DB {PG_SCHEME}://app_alpha:{SAMPLE_URI_VAL}@localhost/app_alpha",
                "2026-11-28T20:00:03Z [CRITICAL] ModuleNotFoundError: No module named 'broken_dep'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    beta_log = tmp_path / "deploykit-app_beta-web.log"
    beta_log.write_text(
        "2026-11-28T20:00:01Z [INFO] APP_BETA_PRIVATE_LOG_MARKER\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        app,
        [
            "logs",
            "--config",
            str(cfg_alpha),
            "--step",
            "activate_release",
            "--cause",
            "Gunicorn worker failed to boot",
            "--lines",
            "20",
            "--local-log-file",
            str(alpha_log),
            "--local-env-file",
            str(alpha_env),
        ],
    )
    assert result.exit_code == 0, result.output
    combined = result.stdout + (result.stderr or "")
    assert "deploykit-app_alpha-web.service" in result.stdout
    assert "Step  : activate_release" in result.stdout
    assert "Cause : Gunicorn worker failed to boot" in result.stdout
    assert "ModuleNotFoundError: No module named 'broken_dep'" in result.stdout
    assert SAMPLE_ENV_VAL not in combined
    assert SAMPLE_URI_VAL not in combined
    assert "APP_BETA_PRIVATE_LOG_MARKER" not in combined
    assert REDACTED in result.stdout
