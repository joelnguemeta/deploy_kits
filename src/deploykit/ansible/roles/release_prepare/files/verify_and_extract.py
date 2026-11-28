#!/usr/bin/env python3
"""Remote pre-extraction verifier and extractor for DeployKit release archives (issue #18).

Runs on the Ubuntu 24.04 target using only the Python standard library so no extra
packages are needed on the VPS. Enforces the same safety invariants as deploykit.artifact.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import posixpath
import shutil
import stat
import sys
import tarfile
import zlib
from pathlib import Path

MANIFEST_FILENAME = "manifest.json"
MAX_ARCHIVE_FILES = 50_000
MAX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_SINGLE_FILE_BYTES = 100 * 1024 * 1024
SPECIAL_MODE_BITS = stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX


class VerifyExtractError(ValueError):
    """Raised when an archive fails integrity or security checks."""


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_member_path(raw_name: str) -> str:
    if not raw_name or "\x00" in raw_name or "\\" in raw_name:
        raise VerifyExtractError(f"Invalid member path: {raw_name!r}")
    if raw_name.startswith("/"):
        raise VerifyExtractError(f"Absolute path forbidden: {raw_name!r}")
    cleaned = raw_name[2:] if raw_name.startswith("./") else raw_name
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        raise VerifyExtractError(f"Empty root entry forbidden: {raw_name!r}")
    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise VerifyExtractError(f"Path traversal forbidden: {raw_name!r}")
    normalized = posixpath.normpath(cleaned)
    if normalized.startswith("/") or normalized == ".." or normalized.startswith("../"):
        raise VerifyExtractError(f"Unsafe normalized path: {raw_name!r}")
    return normalized


def verify_and_extract(
    *,
    archive_path: Path,
    dest_dir: Path,
    expected_sha256: str,
    expected_app_name: str,
    expected_release_id: str,
) -> None:
    expected_sha = expected_sha256.lower().strip()
    if len(expected_sha) != 64 or any(c not in "0123456789abcdef" for c in expected_sha):
        raise VerifyExtractError("expected_sha256 must be a 64-character lowercase hex string.")
    if not archive_path.is_file():
        raise VerifyExtractError(f"Archive not found: {archive_path}")

    actual_sha = compute_sha256(archive_path)
    if not hmac.compare_digest(actual_sha, expected_sha):
        raise VerifyExtractError(f"SHA-256 mismatch: expected={expected_sha}, actual={actual_sha}.")

    seen_paths: set[str] = set()
    member_count = 0
    total_bytes = 0
    manifest_bytes: bytes | None = None
    has_backend_file = False
    has_frontend_index = False

    try:
        with tarfile.open(archive_path, mode="r:gz") as tf:
            for member in tf:
                member_count += 1
                if member_count > MAX_ARCHIVE_FILES:
                    raise VerifyExtractError("Archive exceeds maximum member count.")
                if not (member.isreg() or member.isdir()):
                    raise VerifyExtractError(
                        f"Forbidden member type for {member.name!r}: regular files/dirs only."
                    )
                if member.mode & SPECIAL_MODE_BITS:
                    raise VerifyExtractError(f"Special mode bits forbidden on {member.name!r}.")

                norm_path = normalize_member_path(member.name)
                if norm_path in seen_paths:
                    raise VerifyExtractError(f"Duplicate member path forbidden: {norm_path!r}")
                seen_paths.add(norm_path)

                if member.isreg():
                    if member.size < 0 or member.size > MAX_SINGLE_FILE_BYTES:
                        raise VerifyExtractError(f"File size out of bounds for {norm_path!r}.")
                    total_bytes += member.size
                    if total_bytes > MAX_UNCOMPRESSED_BYTES:
                        raise VerifyExtractError("Archive exceeds maximum uncompressed size.")

                    extracted = tf.extractfile(member)
                    if extracted is None:
                        raise VerifyExtractError(f"Unable to read regular member {norm_path!r}.")
                    if norm_path == MANIFEST_FILENAME:
                        manifest_bytes = extracted.read()
                        if len(manifest_bytes) != member.size:
                            raise VerifyExtractError("Truncated manifest.json in archive.")
                    else:
                        read_len = 0
                        while chunk := extracted.read(65536):
                            read_len += len(chunk)
                        if read_len != member.size:
                            raise VerifyExtractError(f"Truncated member {norm_path!r}.")

                    if norm_path.startswith("backend/"):
                        has_backend_file = True
                    if norm_path == "frontend_dist/index.html":
                        has_frontend_index = True
    except VerifyExtractError:
        raise
    except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
        raise VerifyExtractError(f"Corrupted tar.gz archive: {exc}") from exc

    if manifest_bytes is None:
        raise VerifyExtractError("Missing manifest.json at archive root.")
    if not has_backend_file:
        raise VerifyExtractError("Archive missing regular files under 'backend/'.")
    if not has_frontend_index:
        raise VerifyExtractError("Archive missing 'frontend_dist/index.html'.")

    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except Exception as exc:
        raise VerifyExtractError(f"Invalid manifest.json: {exc}") from exc

    if not isinstance(manifest, dict):
        raise VerifyExtractError("manifest.json must be a JSON object.")
    if manifest.get("app_name") != expected_app_name:
        raise VerifyExtractError(
            f"Archive app_name {manifest.get('app_name')!r} != expected {expected_app_name!r}."
        )
    if manifest.get("release_id") != expected_release_id:
        raise VerifyExtractError(
            f"Archive release_id {manifest.get('release_id')!r} "
            f"!= expected {expected_release_id!r}."
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()

    with tarfile.open(archive_path, mode="r:gz") as tf:
        for member in tf:
            rel_path = normalize_member_path(member.name)
            target_path = (resolved_dest / rel_path).resolve()
            if target_path != resolved_dest and resolved_dest not in target_path.parents:
                raise VerifyExtractError(f"Entry escapes destination: {member.name!r}")

            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
                target_path.chmod(0o750)
            elif member.isreg():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise VerifyExtractError(f"Unable to extract {rel_path!r}.")
                with target_path.open("wb") as dst:
                    shutil.copyfileobj(extracted, dst)
                target_path.chmod(0o750 if (member.mode & stat.S_IXUSR) else 0o640)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify and extract a DeployKit release archive.")
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--dest", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--app", required=True)
    parser.add_argument("--release-id", required=True)
    args = parser.parse_args(argv)

    try:
        verify_and_extract(
            archive_path=args.archive,
            dest_dir=args.dest,
            expected_sha256=args.sha256,
            expected_app_name=args.app,
            expected_release_id=args.release_id,
        )
    except VerifyExtractError as exc:
        print(f"Archive verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
