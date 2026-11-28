"""Tests for the offline `deploykit validate` CLI command (issue #10)."""

from __future__ import annotations

import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import yaml
from typer.testing import CliRunner

from deploykit.cli import app

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "examples" / "deploykit.yml"
runner = CliRunner()


def test_validate_succeeds_on_example_file() -> None:
    result = runner.invoke(app, ["validate", str(EXAMPLE_CONFIG_PATH)])

    assert result.exit_code == 0
    assert "Configuration valid" in result.stdout
    assert "app_alpha" in result.stdout


def test_validate_fails_on_missing_field_and_names_field_path(tmp_path: Path) -> None:
    data = deepcopy(yaml.safe_load(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8")))
    del data["app"]["domain"]
    cfg_path = tmp_path / "deploykit.yml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    result = runner.invoke(app, ["validate", str(cfg_path)])

    assert result.exit_code != 0
    assert "app.domain" in result.output


def test_validate_fails_on_unreadable_yaml_without_leaking_secrets(tmp_path: Path) -> None:
    fake_secret = "SUPER_SECRET_TOKEN_987654321"
    cfg_path = tmp_path / "broken.yml"
    cfg_path.write_text(
        f"app:\n  name: [unclosed\n  secret: {fake_secret}\n",
        encoding="utf-8",
    )

    result = runner.invoke(app, ["validate", str(cfg_path)])

    assert result.exit_code != 0
    assert "YAML syntax error" in result.output
    assert fake_secret not in result.output


def test_validate_does_not_echo_inline_secret_values_on_schema_error(tmp_path: Path) -> None:
    fake_secret = "TOP_SECRET_INLINE_VALUE_XYZ"
    data = deepcopy(yaml.safe_load(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8")))
    data["secrets"]["required"] = [f"DJANGO_SECRET_KEY={fake_secret}"]
    cfg_path = tmp_path / "inline_secret.yml"
    cfg_path.write_text(yaml.safe_dump(data), encoding="utf-8")

    result = runner.invoke(app, ["validate", str(cfg_path)])

    assert result.exit_code != 0
    assert "secrets.required" in result.output
    assert fake_secret not in result.output


def test_validate_fails_on_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.yml"

    result = runner.invoke(app, ["validate", str(missing)])

    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_validate_fails_on_non_mapping_yaml(tmp_path: Path) -> None:
    cfg_path = tmp_path / "list.yml"
    cfg_path.write_text("- item1\n- item2\n", encoding="utf-8")

    result = runner.invoke(app, ["validate", str(cfg_path)])

    assert result.exit_code != 0
    assert "mapping" in result.output.lower()


def test_installed_console_entrypoint_works_outside_repo(tmp_path: Path) -> None:
    entrypoint = Path(sys.executable).parent / "deploykit"
    assert entrypoint.is_file(), f"Installed console script not found at {entrypoint}"

    completed = subprocess.run(
        [str(entrypoint), "validate", str(EXAMPLE_CONFIG_PATH)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert "Configuration valid" in completed.stdout
