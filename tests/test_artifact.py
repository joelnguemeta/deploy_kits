"""Tests for assembling Django backend and compiled React frontend archives (issue #11)."""

from __future__ import annotations

import tarfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from deploykit.artifact import ArtifactError, package_release
from deploykit.cli import app

runner = CliRunner()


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
        backend_dir=backend_dir,
        frontend_dir=frontend_dir,
        output_path=out_archive,
    )

    assert result == out_archive
    assert out_archive.is_file()

    with tarfile.open(out_archive, "r:gz") as tf:
        members = set(tf.getnames())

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


def test_package_rejects_frontend_build_without_index_html(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    (frontend_dir / "index.html").unlink()
    out_archive = tmp_path / "release.tar.gz"

    with pytest.raises(ArtifactError, match="index.html"):
        package_release(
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
            backend_dir=backend_dir,
            frontend_dir=frontend_dir,
            output_path=out_archive,
        )

    assert not out_archive.exists()


def test_cli_package_command_succeeds_and_rejects_incomplete_frontend(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    out_archive = tmp_path / "cli_release.tar.gz"

    ok = runner.invoke(
        app,
        [
            "package",
            "--backend-dir",
            str(backend_dir),
            "--frontend-dir",
            str(frontend_dir),
            "--output",
            str(out_archive),
        ],
    )
    assert ok.exit_code == 0, ok.output
    assert out_archive.is_file()

    (frontend_dir / "index.html").unlink()
    bad_archive = tmp_path / "bad_release.tar.gz"
    bad = runner.invoke(
        app,
        [
            "package",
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
