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


def _load_script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


setup_ssh_identity = _load_script("setup_ssh_identity")
run_cd_deploy = _load_script("run_cd_deploy")
publish_cd_summary = _load_script("publish_cd_summary")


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


def test_cd_workflow_chains_build_artifact_verification_and_concurrency() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    build_job = workflow["jobs"]["build"]
    deploy_job = workflow["jobs"]["deploy"]

    assert build_job["uses"] == "./.github/workflows/ci-release.yml"
    assert deploy_job["needs"] == ["build"]
    assert deploy_job["concurrency"]["cancel-in-progress"] is False
    assert "target_name" in deploy_job["concurrency"]["group"]
    assert "app_name" in deploy_job["concurrency"]["group"]

    steps = deploy_job["steps"]
    download_idx = next(
        i
        for i, s in enumerate(steps)
        if str(s.get("uses", "")).startswith("actions/download-artifact")
    )
    verify_idx = next(
        i for i, s in enumerate(steps) if "verify_release_artifact.py" in str(s.get("run", ""))
    )
    deploy_idx = next(i for i, s in enumerate(steps) if "run_cd_deploy.py" in str(s.get("run", "")))
    assert download_idx < verify_idx < deploy_idx


def test_run_cd_deploy_rejects_tampered_archive_and_passes_verified_bytes(tmp_path: Path) -> None:
    from deploykit.artifact import ArtifactError, package_release

    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "manage.py").write_text("print('ok')\n", encoding="utf-8")
    frontend = tmp_path / "dist"
    frontend.mkdir()
    (frontend / "index.html").write_text("<html>ok</html>\n", encoding="utf-8")

    pkg = package_release(
        app_name="app_alpha",
        release_id="r42",
        backend_revision="1111111",
        frontend_revision="2222222",
        backend_dir=backend,
        frontend_dir=frontend,
        output_path=tmp_path / "app_alpha-r42.tar.gz",
    )

    recorded: list[tuple[list[str], dict[str, str]]] = []

    def fake_runner(cmd: list[str], env: dict[str, str]) -> int:
        recorded.append((cmd, env))
        return 0

    rc = run_cd_deploy.deploy_verified_archive(
        config_path=REPO_ROOT / "examples" / "deploykit.yml",
        archive_path=pkg.archive_path,
        expected_sha256=pkg.sha256,
        app_name="app_alpha",
        app_domain="alpha.example.com",
        release_id="r42",
        ssh_host="203.0.113.10",
        ssh_port=22,
        ssh_user="deploy",
        ssh_key_path=tmp_path / "id",
        known_hosts_path=tmp_path / "known_hosts",
        runner=fake_runner,
    )
    assert rc == 0
    assert len(recorded) == 1
    cmd, env = recorded[0]
    assert "lock" in cmd
    assert pkg.sha256 in cmd[-1]
    assert str(pkg.archive_path.resolve()) in cmd[-1]
    assert "StrictHostKeyChecking=yes" in env["ANSIBLE_SSH_ARGS"]

    # Tamper with the archive bytes: deployment must be refused BEFORE invoking runner.
    tampered = tmp_path / "tampered.tar.gz"
    tampered.write_bytes(pkg.archive_path.read_bytes() + b"tampered")
    with pytest.raises(ArtifactError, match="SHA-256"):
        run_cd_deploy.deploy_verified_archive(
            config_path=REPO_ROOT / "examples" / "deploykit.yml",
            archive_path=tampered,
            expected_sha256=pkg.sha256,
            app_name="app_alpha",
            app_domain="alpha.example.com",
            release_id="r42",
            ssh_host="203.0.113.10",
            ssh_port=22,
            ssh_user="deploy",
            ssh_key_path=tmp_path / "id",
            known_hosts_path=tmp_path / "known_hosts",
            runner=fake_runner,
        )
    assert len(recorded) == 1


def test_publish_cd_summary_turns_red_on_stale_http_200_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    from deploykit.diagnostics import HttpObservedVersion, MigrationSummary, ReleaseStatusReport

    # 1. Matching backend & frontend releases -> exit 0, clear summary.
    ok_report = ReleaseStatusReport(
        app_name="app_alpha",
        domain="alpha.example.com",
        operation="deploy",
        status="succeeded",
        last_confirmed_step="verify_http",
        current_release="r42",
        migrations=MigrationSummary(status="none", schema_changed=False),
        http_observed=HttpObservedVersion(
            backend_release="r42",
            backend_status="ok",
            frontend_release="r42",
            frontend_status="ok",
        ),
    )
    ok_md, ok_rc = publish_cd_summary.render_cd_summary(
        app_name="app_alpha",
        app_domain="alpha.example.com",
        expected_release_id="r42",
        backend_revision="1111111",
        frontend_revision="2222222",
        sha256="a" * 64,
        deploy_exit_code=0,
        status_report=ok_report,
    )
    assert ok_rc == 0
    assert "SUCCEEDED" in ok_md
    assert "`r42`" in ok_md
    assert "`1111111`" in ok_md
    assert "`2222222`" in ok_md

    # 2. HTTP 200 served by an OLD version (r41) must fail and distinguish expected vs observed.
    stale_report = ok_report.model_copy(
        update={
            "http_observed": HttpObservedVersion(
                backend_release="r41",
                backend_status="ok",
                frontend_release="r42",
                frontend_status="ok",
            )
        }
    )
    stale_md, stale_rc = publish_cd_summary.render_cd_summary(
        app_name="app_alpha",
        app_domain="alpha.example.com",
        expected_release_id="r42",
        backend_revision="1111111",
        frontend_revision="2222222",
        sha256="a" * 64,
        deploy_exit_code=0,
        status_report=stale_report,
    )
    assert stale_rc == 1
    assert "FAILED" in stale_md
    assert "Expected release | `r42`" in stale_md
    assert "Observed HTTP backend | `r41`" in stale_md
    assert "Backend serves `r41` instead of expected `r42`" in stale_md

    # 3. Deploy failure preserves exit code and redacts any fixture secret from logs.
    sample_val = "alpha-fixture-val"
    fail_report = ReleaseStatusReport(
        app_name="app_alpha",
        domain="alpha.example.com",
        operation="deploy",
        status="failed",
        last_confirmed_step="lock_acquired",
        failed_step="activate_release",
        current_release="r41",
        migrations=MigrationSummary(status="blocked", schema_changed=False),
        http_observed=HttpObservedVersion(
            backend_status="unavailable",
            frontend_status="unavailable",
        ),
    )
    fail_md, fail_rc = publish_cd_summary.render_cd_summary(
        app_name="app_alpha",
        app_domain="alpha.example.com",
        expected_release_id="r42",
        backend_revision="1111111",
        frontend_revision="2222222",
        sha256="a" * 64,
        deploy_exit_code=73,
        status_report=fail_report,
        filtered_logs=f"ERROR DJANGO_SECRET_KEY={sample_val}\nCRITICAL Worker boot failed",
        known_secrets={sample_val},
        secret_keys=("DJANGO_SECRET_KEY",),
    )
    assert fail_rc == 73
    assert "`activate_release`" in fail_md
    assert "Worker boot failed" in fail_md
    assert sample_val not in fail_md
    assert "[REDACTED]" in fail_md

    # Verify workflow wires publish_cd_summary.py.
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "publish_cd_summary.py" in workflow_text
    assert "deploykit status" in workflow_text
