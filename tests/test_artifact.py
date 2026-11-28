"""Tests for Django + React release packaging, manifest, and SHA-256 (issues #11, #12)."""

from __future__ import annotations

import hashlib
import json
import tarfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from deploykit.artifact import (
    MANIFEST_FILENAME,
    ArtifactError,
    ReleaseManifest,
    package_release,
)
from deploykit.cli import app

runner = CliRunner()

BACKEND_REV = "1111111aaaaaaa2222222bbbbbbb3333333ccccc"
FRONTEND_REV = "9999999fffffff8888888eeeeeee7777777ddddd"


def _create_separate_checkouts(tmp_path: Path) -> tuple[Path, Path]:
    backend_repo = tmp_path / "repo_backend" / "backend"
    (backend_repo / "config").mkdir(parents=True)
    (backend_repo / "manage.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (backend_repo / "config" / "wsgi.py").write_text("application = None\n", encoding="utf-8")
    (backend_repo / "requirements.txt").write_text("django>=5.1\n", encoding="utf-8")
    (backend_repo / ".env.example").write_text("DJANGO_SECRET_KEY=changeme\n", encoding="utf-8")

    # Sensitive local files and build/dev directories that must be excluded.
    (backend_repo / ".env").write_text("DJANGO_SECRET_KEY=real-secret\n", encoding="utf-8")
    (backend_repo / ".env.local").write_text("DB_PASS=secret\n", encoding="utf-8")
    (backend_repo / "config" / ".env.prod").write_text("API_KEY=secret\n", encoding="utf-8")
    (backend_repo / "tls.key").write_text("PRIVATE KEY\n", encoding="utf-8")
    (backend_repo / "db.sqlite3").write_bytes(b"sqlite")
    (backend_repo / ".git").mkdir()
    (backend_repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (backend_repo / ".venv").mkdir()
    (backend_repo / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (backend_repo / "__pycache__").mkdir()
    (backend_repo / "__pycache__" / "manage.cpython-312.pyc").write_bytes(b"pyc")

    frontend_repo_dist = tmp_path / "repo_frontend" / "dist"
    (frontend_repo_dist / "assets").mkdir(parents=True)
    (frontend_repo_dist / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
    (frontend_repo_dist / "assets" / "app-abc123.js").write_text(
        "console.log(1);", encoding="utf-8"
    )
    (frontend_repo_dist / ".env").write_text("VITE_SECRET=nope\n", encoding="utf-8")

    return backend_repo, frontend_repo_dist


def test_package_from_two_separate_checkouts_excludes_secrets_and_dev_dirs(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    out_archive = tmp_path / "out" / "release.tar.gz"

    result = package_release(
        app_name="app_alpha",
        release_id="20261128-r1",
        backend_revision=BACKEND_REV,
        frontend_revision=FRONTEND_REV,
        backend_dir=backend_dir,
        frontend_dir=frontend_dir,
        output_path=out_archive,
    )

    assert result.archive_path == out_archive
    assert out_archive.is_file()

    with tarfile.open(out_archive, "r:gz") as tf:
        members = set(tf.getnames())

    assert MANIFEST_FILENAME in members
    assert "backend/manage.py" in members
    assert "backend/config/wsgi.py" in members
    assert "backend/requirements.txt" in members
    assert "backend/.env.example" in members
    assert "frontend_dist/index.html" in members
    assert "frontend_dist/assets/app-abc123.js" in members

    for forbidden in (
        "backend/.env",
        "backend/.env.local",
        "backend/config/.env.prod",
        "backend/tls.key",
        "backend/db.sqlite3",
        "backend/.git/config",
        "backend/.venv/pyvenv.cfg",
        "backend/__pycache__/manage.cpython-312.pyc",
        "frontend_dist/.env",
    ):
        assert forbidden not in members


def test_manifest_records_two_distinct_revisions_and_matches_independent_sha256(
    tmp_path: Path,
) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    out_archive = tmp_path / "app_alpha-20261128-r2.tar.gz"

    result = package_release(
        app_name="app_alpha",
        release_id="20261128-r2",
        backend_revision=BACKEND_REV,
        frontend_revision=FRONTEND_REV,
        backend_dir=backend_dir,
        frontend_dir=frontend_dir,
        output_path=out_archive,
    )

    independent_sha256 = hashlib.sha256(out_archive.read_bytes()).hexdigest()
    assert result.sha256 == independent_sha256

    with tarfile.open(out_archive, "r:gz") as tf:
        extracted = tf.extractfile(MANIFEST_FILENAME)
        assert extracted is not None
        manifest_raw = json.loads(extracted.read().decode("utf-8"))

    manifest = ReleaseManifest.model_validate(manifest_raw)
    assert manifest.app_name == "app_alpha"
    assert manifest.release_id == "20261128-r2"
    assert manifest.backend_revision == BACKEND_REV
    assert manifest.frontend_revision == FRONTEND_REV
    assert manifest.backend_revision != manifest.frontend_revision


def test_package_rejects_frontend_build_without_index_html(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    (frontend_dir / "index.html").unlink()
    out_archive = tmp_path / "release.tar.gz"

    with pytest.raises(ArtifactError, match="index.html"):
        package_release(
            app_name="app_alpha",
            release_id="20261128-r1",
            backend_revision=BACKEND_REV,
            frontend_revision=FRONTEND_REV,
            backend_dir=backend_dir,
            frontend_dir=frontend_dir,
            output_path=out_archive,
        )

    assert not out_archive.exists()


def test_package_rejects_symlinks_in_sources(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    (backend_dir / "evil_link").symlink_to("/etc/passwd")
    out_archive = tmp_path / "release.tar.gz"

    with pytest.raises(ArtifactError, match="[Ss]ymlink"):
        package_release(
            app_name="app_alpha",
            release_id="20261128-r1",
            backend_revision=BACKEND_REV,
            frontend_revision=FRONTEND_REV,
            backend_dir=backend_dir,
            frontend_dir=frontend_dir,
            output_path=out_archive,
        )

    assert not out_archive.exists()


def test_package_rejects_invalid_revision_hash(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    out_archive = tmp_path / "release.tar.gz"

    with pytest.raises(ArtifactError, match="backend_revision"):
        package_release(
            app_name="app_alpha",
            release_id="20261128-r1",
            backend_revision="not-a-hex-sha",
            frontend_revision=FRONTEND_REV,
            backend_dir=backend_dir,
            frontend_dir=frontend_dir,
            output_path=out_archive,
        )

    assert not out_archive.exists()


def test_cli_package_emits_matching_sha256_and_manifest_in_text_and_json(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    out_archive = tmp_path / "cli_release.tar.gz"

    ok = runner.invoke(
        app,
        [
            "package",
            "--app",
            "app_alpha",
            "--release-id",
            "20261128-r3",
            "--backend-rev",
            BACKEND_REV,
            "--frontend-rev",
            FRONTEND_REV,
            "--backend-dir",
            str(backend_dir),
            "--frontend-dir",
            str(frontend_dir),
            "--output",
            str(out_archive),
            "--json",
        ],
    )
    assert ok.exit_code == 0, ok.output
    payload = json.loads(ok.stdout)
    expected_sha = hashlib.sha256(out_archive.read_bytes()).hexdigest()
    assert payload["sha256"] == expected_sha
    assert payload["manifest"]["app_name"] == "app_alpha"
    assert payload["manifest"]["release_id"] == "20261128-r3"
    assert payload["manifest"]["backend_revision"] == BACKEND_REV
    assert payload["manifest"]["frontend_revision"] == FRONTEND_REV

    # Verify plain text output also prints the exact SHA-256.
    text_archive = tmp_path / "cli_release_text.tar.gz"
    ok_text = runner.invoke(
        app,
        [
            "package",
            "--app",
            "app_alpha",
            "--release-id",
            "20261128-r4",
            "--backend-rev",
            BACKEND_REV,
            "--frontend-rev",
            FRONTEND_REV,
            "--backend-dir",
            str(backend_dir),
            "--frontend-dir",
            str(frontend_dir),
            "--output",
            str(text_archive),
        ],
    )
    assert ok_text.exit_code == 0, ok_text.output
    text_sha = hashlib.sha256(text_archive.read_bytes()).hexdigest()
    assert f"SHA-256: {text_sha}" in ok_text.stdout

    # Verify CLI rejects an incomplete frontend build.
    (frontend_dir / "index.html").unlink()
    bad_archive = tmp_path / "bad_release.tar.gz"
    bad = runner.invoke(
        app,
        [
            "package",
            "--app",
            "app_alpha",
            "--release-id",
            "20261128-r5",
            "--backend-rev",
            BACKEND_REV,
            "--frontend-rev",
            FRONTEND_REV,
            "--backend-dir",
            str(backend_dir),
            "--frontend-dir",
            str(frontend_dir),
            "--output",
            str(bad_archive),
        ],
    )
    assert bad.exit_code != 0
    assert "index.html" in bad.output
    assert not bad_archive.exists()
