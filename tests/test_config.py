"""Tests for the deploykit.yml Pydantic model (issue #9)."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from deploykit.config import DeployKitConfig, load_config

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = REPO_ROOT / "examples" / "deploykit.example.yml"


def _load_example_raw() -> dict:
    data = yaml.safe_load(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_example_config_loads_successfully() -> None:
    cfg = load_config(EXAMPLE_CONFIG_PATH)

    assert cfg.schema_version == 1
    assert cfg.app.name == "app_alpha"
    assert cfg.app.domain == "alpha.example.test"
    assert cfg.ssh.host == "192.0.2.10"
    assert cfg.ssh.port == 22
    assert cfg.ssh.user == "deploy"
    assert cfg.backend.path == "backend"
    assert cfg.backend.wsgi_module == "config.wsgi:application"
    assert cfg.frontend.build_path == "frontend/dist"
    assert cfg.secrets.required == ("DJANGO_SECRET_KEY", "DATABASE_URL")
    assert cfg.resolved_remote_env_file == "/opt/apps/app_alpha/shared/.env"


def test_missing_domain_reports_exact_field_path() -> None:
    data = deepcopy(_load_example_raw())
    del data["app"]["domain"]

    with pytest.raises(ValidationError) as exc_info:
        DeployKitConfig.model_validate(data)

    error_locs = [err["loc"] for err in exc_info.value.errors()]
    assert ("app", "domain") in error_locs


@pytest.mark.parametrize("bad_port", [0, -1, 65536, "not-a-port"])
def test_invalid_ssh_port_reports_exact_field_path(bad_port: object) -> None:
    data = deepcopy(_load_example_raw())
    data["ssh"]["port"] = bad_port

    with pytest.raises(ValidationError) as exc_info:
        DeployKitConfig.model_validate(data)

    error_locs = [err["loc"] for err in exc_info.value.errors()]
    assert ("ssh", "port") in error_locs


def test_rejects_inline_secret_values_in_secrets_required() -> None:
    data = deepcopy(_load_example_raw())
    data["secrets"]["required"] = ["DJANGO_SECRET_KEY=super-secret-value"]

    with pytest.raises(ValidationError) as exc_info:
        DeployKitConfig.model_validate(data)

    error_locs = [err["loc"] for err in exc_info.value.errors()]
    assert ("secrets", "required") in error_locs


def test_rejects_unknown_fields() -> None:
    data = deepcopy(_load_example_raw())
    data["unexpected_key"] = True

    with pytest.raises(ValidationError) as exc_info:
        DeployKitConfig.model_validate(data)

    error_locs = [err["loc"] for err in exc_info.value.errors()]
    assert ("unexpected_key",) in error_locs


@pytest.mark.parametrize("bad_wsgi", ["config.wsgi", "config:wsgi:app", "123:app", ""])
def test_rejects_invalid_wsgi_module(bad_wsgi: str) -> None:
    data = deepcopy(_load_example_raw())
    data["backend"]["wsgi_module"] = bad_wsgi

    with pytest.raises(ValidationError) as exc_info:
        DeployKitConfig.model_validate(data)

    error_locs = [err["loc"] for err in exc_info.value.errors()]
    assert ("backend", "wsgi_module") in error_locs


@pytest.mark.parametrize("bad_path", ["/abs/path", "../outside", "backend\\sub"])
def test_rejects_unsafe_source_paths(bad_path: str) -> None:
    data = deepcopy(_load_example_raw())
    data["backend"]["path"] = bad_path

    with pytest.raises(ValidationError) as exc_info:
        DeployKitConfig.model_validate(data)

    error_locs = [err["loc"] for err in exc_info.value.errors()]
    assert ("backend", "path") in error_locs


def test_rejects_identical_backend_and_frontend_paths() -> None:
    data = deepcopy(_load_example_raw())
    data["frontend"]["build_path"] = "backend"

    with pytest.raises(ValidationError):
        DeployKitConfig.model_validate(data)


def test_load_config_rejects_non_mapping_yaml(tmp_path: Path) -> None:
    bad_file = tmp_path / "deploykit.yml"
    bad_file.write_text("- not\n- a\n- mapping\n", encoding="utf-8")

    with pytest.raises(TypeError):
        load_config(bad_file)
