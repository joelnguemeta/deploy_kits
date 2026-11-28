"""Tests for Django + React release packaging, manifest, and SHA-256 (issues #11, #12)."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from deploykit.artifact import (
    MANIFEST_FILENAME,
    ArtifactError,
    ReleaseManifest,
    compute_sha256,
    extract_verified_archive,
    package_release,
    verify_archive,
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


def _write_synthetic_archive(
    archive_path: Path,
    extra_entries: list[tuple[tarfile.TarInfo, bytes | None]],
    *,
    include_base_valid_entries: bool = True,
) -> str:
    manifest_bytes = json.dumps(
        {
            "schema_version": 1,
            "app_name": "app_alpha",
            "release_id": "20261128-synth",
            "backend_revision": BACKEND_REV,
            "frontend_revision": FRONTEND_REV,
            "packaged_at": "2026-11-28T12:00:00Z",
        }
    ).encode("utf-8")

    with tarfile.open(archive_path, mode="w:gz") as tf:
        if include_base_valid_entries:
            m_info = tarfile.TarInfo(name=MANIFEST_FILENAME)
            m_info.size = len(manifest_bytes)
            m_info.mode = 0o644
            tf.addfile(m_info, io.BytesIO(manifest_bytes))

            b_info = tarfile.TarInfo(name="backend/manage.py")
            b_data = b"print('ok')\n"
            b_info.size = len(b_data)
            b_info.mode = 0o644
            tf.addfile(b_info, io.BytesIO(b_data))

            f_info = tarfile.TarInfo(name="frontend_dist/index.html")
            f_data = b"<html></html>"
            f_info.size = len(f_data)
            f_info.mode = 0o644
            tf.addfile(f_info, io.BytesIO(f_data))

        for info, payload in extra_entries:
            if payload is None:
                tf.addfile(info)
            else:
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))

    return compute_sha256(archive_path)


def test_verify_and_extract_accepts_reference_archive(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    archive_path = tmp_path / "reference.tar.gz"
    packaged = package_release(
        app_name="app_alpha",
        release_id="20261128-ref",
        backend_revision=BACKEND_REV,
        frontend_revision=FRONTEND_REV,
        backend_dir=backend_dir,
        frontend_dir=frontend_dir,
        output_path=archive_path,
    )

    dest = tmp_path / "extracted"
    validated = extract_verified_archive(
        archive_path,
        dest,
        expected_sha256=packaged.sha256,
        expected_app_name="app_alpha",
        expected_release_id="20261128-ref",
    )

    assert validated.sha256 == packaged.sha256
    assert validated.manifest.release_id == "20261128-ref"
    assert (dest / "manifest.json").is_file()
    assert (dest / "backend" / "manage.py").is_file()
    assert (dest / "frontend_dist" / "index.html").is_file()


def test_extract_rejects_tampered_archive_without_creating_files(tmp_path: Path) -> None:
    backend_dir, frontend_dir = _create_separate_checkouts(tmp_path)
    archive_path = tmp_path / "tampered.tar.gz"
    packaged = package_release(
        app_name="app_alpha",
        release_id="20261128-tamper",
        backend_revision=BACKEND_REV,
        frontend_revision=FRONTEND_REV,
        backend_dir=backend_dir,
        frontend_dir=frontend_dir,
        output_path=archive_path,
    )

    # Corrupt one byte of the archive after computing the expected SHA-256.
    raw = bytearray(archive_path.read_bytes())
    raw[-1] ^= 0xFF
    archive_path.write_bytes(bytes(raw))

    dest = tmp_path / "target_empty"
    dest.mkdir()
    with pytest.raises(ArtifactError, match="SHA-256 mismatch"):
        extract_verified_archive(archive_path, dest, expected_sha256=packaged.sha256)

    assert list(dest.iterdir()) == []


@pytest.mark.parametrize(
    ("bad_path", "error_pattern"),
    [
        ("../escape.txt", "Path traversal"),
        ("backend/../../escape.txt", "Path traversal"),
        ("/etc/passwd", "Absolute path"),
    ],
)
def test_extract_rejects_escaping_paths_without_creating_files(
    tmp_path: Path,
    bad_path: str,
    error_pattern: str,
) -> None:
    archive_path = tmp_path / "traversal.tar.gz"
    bad_info = tarfile.TarInfo(name=bad_path)
    bad_info.mode = 0o644
    sha256 = _write_synthetic_archive(archive_path, [(bad_info, b"pwned")])

    dest = tmp_path / "target_clean"
    dest.mkdir()
    with pytest.raises(ArtifactError, match=error_pattern):
        extract_verified_archive(archive_path, dest, expected_sha256=sha256)

    assert list(dest.iterdir()) == []
    assert not (tmp_path / "escape.txt").exists()


def test_extract_rejects_symlink_and_special_bits_without_creating_files(tmp_path: Path) -> None:
    symlink_archive = tmp_path / "symlink.tar.gz"
    link_info = tarfile.TarInfo(name="backend/link")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = "/etc/passwd"
    link_sha = _write_synthetic_archive(symlink_archive, [(link_info, None)])

    dest = tmp_path / "target_symlink"
    dest.mkdir()
    with pytest.raises(ArtifactError, match="Forbidden member type"):
        extract_verified_archive(symlink_archive, dest, expected_sha256=link_sha)
    assert list(dest.iterdir()) == []

    setuid_archive = tmp_path / "setuid.tar.gz"
    suid_info = tarfile.TarInfo(name="backend/suid_bin")
    suid_info.mode = 0o4755
    suid_sha = _write_synthetic_archive(setuid_archive, [(suid_info, b"bin")])

    dest_suid = tmp_path / "target_suid"
    dest_suid.mkdir()
    with pytest.raises(ArtifactError, match="Special permission bits"):
        extract_verified_archive(setuid_archive, dest_suid, expected_sha256=suid_sha)
    assert list(dest_suid.iterdir()) == []


def test_verify_rejects_duplicate_paths_and_app_mismatch(tmp_path: Path) -> None:
    dup_archive = tmp_path / "dup.tar.gz"
    dup_info = tarfile.TarInfo(name="backend/manage.py")
    dup_info.mode = 0o644
    dup_sha = _write_synthetic_archive(dup_archive, [(dup_info, b"override")])

    with pytest.raises(ArtifactError, match="Duplicate member path"):
        verify_archive(dup_archive, dup_sha)

    valid_archive = tmp_path / "valid.tar.gz"
    valid_sha = _write_synthetic_archive(valid_archive, [])
    with pytest.raises(ArtifactError, match="does not match expected"):
        verify_archive(valid_archive, valid_sha, expected_app_name="app_beta")


def test_package_embeds_release_marker_matching_manifest_release_id(tmp_path: Path) -> None:
    backend, frontend = _create_separate_checkouts(tmp_path)
    result = package_release(
        app_name="app_alpha",
        release_id="r42",
        backend_revision=BACKEND_REV[:7],
        frontend_revision=FRONTEND_REV[:7],
        backend_dir=backend,
        frontend_dir=frontend,
        output_path=tmp_path / "out" / "release.tar.gz",
    )

    with tarfile.open(result.archive_path, "r:gz") as tf:
        member = tf.extractfile("frontend_dist/deploykit-release.json")
        assert member is not None
        marker = json.loads(member.read().decode("utf-8"))

    assert marker == {"release_id": "r42"}
    assert verify_archive(result.archive_path, result.sha256).manifest.release_id == "r42"


def test_package_rejects_foreign_release_marker_in_frontend_build(tmp_path: Path) -> None:
    backend, frontend = _create_separate_checkouts(tmp_path)
    (frontend / "deploykit-release.json").write_text('{"release_id": "old"}', encoding="utf-8")

    with pytest.raises(ArtifactError, match="reserved"):
        package_release(
            app_name="app_alpha",
            release_id="r42",
            backend_revision=BACKEND_REV[:7],
            frontend_revision=FRONTEND_REV[:7],
            backend_dir=backend,
            frontend_dir=frontend,
            output_path=tmp_path / "out" / "release.tar.gz",
        )
