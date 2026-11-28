"""Tests for CD workflow access restrictions and strict SSH host-key setup (issue #41)."""

from __future__ import annotations

import importlib.util
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "cd-deploy.yml"


def _load_setup_ssh_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "setup_ssh_identity", REPO_ROOT / "scripts" / "setup_ssh_identity.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup_ssh_identity = _load_setup_ssh_module()


def test_cd_workflow_restricts_triggers_environment_and_trusted_refs() -> None:
    raw_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw_text)

    # PyYAML parses bare `on:` as boolean True.
    triggers = workflow.get("on") or workflow.get(True)
    assert isinstance(triggers, dict)
    assert set(triggers.keys()) == {"workflow_dispatch"}
    assert "pull_request" not in triggers
    assert "pull_request_target" not in triggers

    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] is False

    deploy_job = workflow["jobs"]["deploy"]
    assert deploy_job["environment"] == "recette"
    condition = str(deploy_job["if"])
    assert "workflow_dispatch" in condition
    assert "refs/heads/main" in condition

    step_runs = "\n".join(str(s.get("run", "")) for s in deploy_job["steps"])
    assert "StrictHostKeyChecking=yes" in step_runs
    assert "UserKnownHostsFile" in step_runs
    assert "setup_ssh_identity.py" in step_runs

    cleanup_steps = [s for s in deploy_job["steps"] if s.get("if") == "always()"]
    assert cleanup_steps, "SSH private key must be cleaned up with if: always()."


def test_validate_known_hosts_accepts_concrete_host_and_rejects_wildcards_or_mismatch() -> None:
    valid_entry = "203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockHostKeyForUnitTest"
    cleaned = setup_ssh_identity.validate_known_hosts(valid_entry, expected_host="203.0.113.10")
    assert "203.0.113.10" in cleaned

    custom_port = "[203.0.113.10]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockHostKeyForUnitTest"
    cleaned_port = setup_ssh_identity.validate_known_hosts(
        custom_port, expected_host="203.0.113.10", port=2222
    )
    assert "[203.0.113.10]:2222" in cleaned_port

    with pytest.raises(ValueError, match="empty"):
        setup_ssh_identity.validate_known_hosts("  \n# comment\n", expected_host="203.0.113.10")

    with pytest.raises(ValueError, match="Wildcard"):
        setup_ssh_identity.validate_known_hosts(
            "* ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockHostKeyForUnitTest",
            expected_host="203.0.113.10",
        )

    with pytest.raises(ValueError, match="No known_hosts entry matches"):
        setup_ssh_identity.validate_known_hosts(
            "198.51.100.99 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockHostKeyForUnitTest",
            expected_host="203.0.113.10",
        )


def test_write_ssh_files_sets_strict_permissions_and_host_checking(tmp_path: Path) -> None:
    ssh_dir = tmp_path / "ssh"
    key_path, kh_path, cfg_path = setup_ssh_identity.write_ssh_files(
        ssh_dir=ssh_dir,
        private_key="fixture-key-material-line",
        known_hosts="203.0.113.10 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockHostKeyForUnitTest",
        host="203.0.113.10",
        port=22,
        user="deploy",
    )

    assert stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    cfg_text = cfg_path.read_text(encoding="utf-8")
    assert "StrictHostKeyChecking yes" in cfg_text
    assert f"UserKnownHostsFile {kh_path}" in cfg_text
    assert "IdentitiesOnly yes" in cfg_text

    ansible_args = setup_ssh_identity.build_ansible_ssh_args(
        key_path=key_path, known_hosts_path=kh_path
    )
    assert "StrictHostKeyChecking=yes" in ansible_args
    assert f"UserKnownHostsFile={kh_path}" in ansible_args
