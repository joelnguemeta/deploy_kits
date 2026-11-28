"""Tests for the CI release build workflow and artifact handoff (issue #40)."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

from deploykit.artifact import package_release

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci-release.yml"
SAMPLE_BACKEND = REPO_ROOT / "examples" / "sample_app" / "backend"
SAMPLE_FRONTEND = REPO_ROOT / "examples" / "sample_app" / "frontend"
VERIFY_RELEASE_SCRIPT = REPO_ROOT / "scripts" / "verify_release_artifact.py"


def _load_verify_release_module() -> Any:
    spec = importlib.util.spec_from_file_location("verify_release_artifact", VERIFY_RELEASE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ci_release_workflow_enforces_checks_gate_and_outputs() -> None:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    data = yaml.safe_load(raw)

    assert data["permissions"] == {"contents": "read"}
    assert "secrets." not in raw

    jobs = data["jobs"]
    assert jobs["build-release"]["needs"] == ["checks"]
    assert jobs["verify-artifact"]["needs"] == ["build-release"]

    expected_outputs = {
        "artifact_name",
        "archive_filename",
        "app_name",
        "release_id",
        "backend_revision",
        "frontend_revision",
        "sha256",
    }
    assert expected_outputs.issubset(set(jobs["build-release"]["outputs"].keys()))


def test_sample_app_frontend_build_package_and_verify_roundtrip(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to test the sample frontend build"

    frontend_copy = tmp_path / "frontend"
    shutil.copytree(SAMPLE_FRONTEND, frontend_copy)

    build_proc = subprocess.run(
        [node_bin, "build.mjs"],
        cwd=frontend_copy,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_proc.returncode == 0, build_proc.stderr
    dist_dir = frontend_copy / "dist"
    assert (dist_dir / "index.html").is_file()

    backend_rev = "aaaaaaa1111111bbbbbbb2222222ccccccc33333"
    frontend_rev = "ddddddd4444444eeeeeee5555555fffffff66666"
    archive_path = tmp_path / "app_alpha-ci-test.tar.gz"
    packaged = package_release(
        app_name="app_alpha",
        release_id="ci-test-1",
        backend_revision=backend_rev,
        frontend_revision=frontend_rev,
        backend_dir=SAMPLE_BACKEND,
        frontend_dir=dist_dir,
        output_path=archive_path,
    )

    assert packaged.sha256 == hashlib.sha256(archive_path.read_bytes()).hexdigest()

    verify_mod = _load_verify_release_module()
    rc_ok = verify_mod.main(
        [
            "--archive",
            str(archive_path),
            "--sha256",
            packaged.sha256,
            "--app",
            "app_alpha",
            "--release-id",
            "ci-test-1",
            "--backend-rev",
            backend_rev,
            "--frontend-rev",
            frontend_rev,
        ]
    )
    assert rc_ok == 0

    rc_bad_sha = verify_mod.main(
        [
            "--archive",
            str(archive_path),
            "--sha256",
            "0" * 64,
        ]
    )
    assert rc_bad_sha != 0

    rc_bad_rev = verify_mod.main(
        [
            "--archive",
            str(archive_path),
            "--sha256",
            packaged.sha256,
            "--frontend-rev",
            "1234567",
        ]
    )
    assert rc_bad_rev != 0


def test_broken_frontend_build_fails_before_packaging(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    assert node_bin is not None

    frontend_copy = tmp_path / "broken_frontend"
    shutil.copytree(SAMPLE_FRONTEND, frontend_copy)
    (frontend_copy / "src" / "app.js").unlink()

    build_proc = subprocess.run(
        [node_bin, "build.mjs"],
        cwd=frontend_copy,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build_proc.returncode != 0
    assert not (frontend_copy / "dist" / "index.html").exists()
