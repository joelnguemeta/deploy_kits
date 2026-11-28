"""Tests for reproducible acceptance VM scripts and witness release builder (issue #33)."""

from __future__ import annotations

import importlib.util
import subprocess
import tarfile
from pathlib import Path
from typing import Any

from deploykit.artifact import verify_archive

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_witness_builder() -> Any:
    spec = importlib.util.spec_from_file_location(
        "build_witness_releases",
        REPO_ROOT / "acceptance" / "build_witness_releases.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_witness_releases_produces_distinct_verified_a1_a2_and_b1(tmp_path: Path) -> None:
    builder = _load_witness_builder()
    results = builder.build_witness_releases(tmp_path / "releases")

    assert set(results.keys()) == {"a1", "a2", "b1"}
    assert results["a1"]["sha256"] != results["a2"]["sha256"]
    assert results["a1"]["app_name"] == "app_alpha"
    assert results["a2"]["app_name"] == "app_alpha"
    assert results["b1"]["app_name"] == "app_beta"

    for key, expected_app in [("a1", "app_alpha"), ("a2", "app_alpha"), ("b1", "app_beta")]:
        info = results[key]
        validated = verify_archive(
            Path(info["archive_path"]),
            info["sha256"],
            expected_app_name=expected_app,
            expected_release_id=key,
        )
        assert validated.manifest.release_id == key
        with tarfile.open(info["archive_path"], "r:gz") as tf:
            urls = tf.extractfile("backend/config/urls.py")
            index = tf.extractfile("frontend_dist/index.html")
            assert urls is not None and index is not None
            assert info["label"] in urls.read().decode("utf-8")
            assert info["label"] in index.read().decode("utf-8")


def test_acceptance_shell_scripts_have_valid_bash_syntax() -> None:
    for script in ("multipass-up.sh", "provision_and_verify.sh"):
        path = REPO_ROOT / "acceptance" / script
        proc = subprocess.run(
            ["bash", "-n", str(path)], capture_output=True, text=True, check=False
        )
        assert proc.returncode == 0, f"bash -n failed for {script}: {proc.stderr}"


def test_second_user_walkthrough_and_playwright_e2e_cover_issue_34() -> None:
    guide = (REPO_ROOT / "docs" / "acceptance-second-user.md").read_text(encoding="utf-8")
    assert "CD · Deploy Recette" in guide
    assert "SHA-256" in guide
    assert "Interventions manuelles" in guide
    assert "/dashboard/projects/42" in guide
    assert "Playwright" in guide

    e2e_source = (REPO_ROOT / "acceptance" / "test_browser_e2e.py").read_text(encoding="utf-8")
    compile(e2e_source, "acceptance/test_browser_e2e.py", "exec")
    assert "page.reload" in e2e_source
    assert "app_beta" in e2e_source
    assert "/deploykit-release.json" in e2e_source


def test_failure_recovery_drill_broken_release_poller_and_redacted_report(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "failure_recovery_drill",
        REPO_ROOT / "acceptance" / "failure_recovery_drill.py",
    )
    assert spec is not None and spec.loader is not None
    drill = importlib.util.module_from_spec(spec)
    import sys

    sys.modules["failure_recovery_drill"] = drill
    spec.loader.exec_module(drill)

    broken = drill.build_broken_gunicorn_release(tmp_path / "releases")
    validated = verify_archive(
        Path(broken["archive_path"]),
        broken["sha256"],
        expected_app_name="app_alpha",
        expected_release_id="a_broken",
    )
    assert validated.manifest.release_id == "a_broken"
    with tarfile.open(broken["archive_path"], "r:gz") as tf:
        wsgi = tf.extractfile("backend/config/wsgi.py")
        assert wsgi is not None
        assert "Simulated Gunicorn startup failure" in wsgi.read().decode("utf-8")

    poller = drill.WitnessPoller(
        base_url="http://127.0.0.1",
        domain="beta.recette.local",
        http_probe=lambda *_args: ("ok", "b1", None),
    )
    poller.poll_once()
    poller.poll_once()
    assert poller.all_healthy(expected_release="b1")
    assert len(poller.samples) == 2

    sample_val = "alpha-fixture-val"
    json_path, md_path = drill.write_drill_report(
        output_dir=tmp_path / "report",
        app_name="app_alpha",
        broken_release="a_broken",
        restored_release="a2",
        failed_step="activate_release",
        filtered_diagnostic=(
            f"ERROR DJANGO_SECRET_KEY={sample_val}\n"
            "RuntimeError: Simulated Gunicorn startup failure"
        ),
        witness_samples=poller.samples,
        known_secrets={sample_val},
        secret_keys=("DJANGO_SECRET_KEY",),
    )
    md_text = md_path.read_text(encoding="utf-8")
    assert json_path.is_file()
    assert "a_broken" in md_text
    assert "a2" in md_text
    assert "Simulated Gunicorn startup failure" in md_text
    assert sample_val not in md_text
    assert "[REDACTED]" in md_text
