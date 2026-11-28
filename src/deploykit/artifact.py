"""Release archive packaging, manifest, verification, and safe extraction (issues #11-#13)."""

from __future__ import annotations

import fnmatch
import hashlib
import hmac
import io
import json
import os
import posixpath
import re
import shutil
import stat
import tarfile
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from deploykit.config import APP_NAME_RE

MANIFEST_FILENAME = "manifest.json"
FRONTEND_RELEASE_MARKER = "deploykit-release.json"
RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,62}$")
REVISION_RE = re.compile(r"^[a-f0-9]{7,40}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

MAX_ARCHIVE_FILES = 50_000
MAX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB
MAX_SINGLE_FILE_BYTES = 100 * 1024 * 1024  # 100 MiB
SPECIAL_MODE_BITS = stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
    }
)

EXCLUDED_FILE_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "db.sqlite3",
    "*.sqlite3",
    "*.pyc",
    "*.pyo",
    ".DS_Store",
)

ALLOWED_ENV_TEMPLATE_NAMES: frozenset[str] = frozenset({".env.example", ".env.sample"})


class ArtifactError(ValueError):
    """Raised when packaging inputs or archives violate DeployKit rules."""


class ReleaseManifest(BaseModel):
    """Metadata embedded in ``manifest.json`` inside every release archive."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    schema_version: Literal[1] = 1
    app_name: str
    release_id: str
    backend_revision: str
    frontend_revision: str
    packaged_at: datetime

    @field_validator("app_name")
    @classmethod
    def validate_app_name(cls, value: str) -> str:
        if not APP_NAME_RE.match(value):
            raise ValueError(
                "app_name must match ^[a-z][a-z0-9_]{1,29}$ "
                "(lowercase letters, digits, underscores; starting with a letter)."
            )
        return value

    @field_validator("release_id")
    @classmethod
    def validate_release_id(cls, value: str) -> str:
        if not RELEASE_ID_RE.match(value):
            raise ValueError(
                f"Invalid release_id {value!r}: expected 2-63 chars matching [A-Za-z0-9._-]."
            )
        return value

    @field_validator("backend_revision", "frontend_revision")
    @classmethod
    def validate_revision(cls, value: str) -> str:
        lowered = value.lower()
        if not REVISION_RE.match(lowered):
            raise ValueError(
                f"Invalid Git revision {value!r}: expected 7 to 40 lowercase hex characters."
            )
        return lowered


@dataclass(frozen=True)
class PackageResult:
    """Output produced by packaging a Django + React release."""

    archive_path: Path
    sha256: str
    manifest: ReleaseManifest


@dataclass(frozen=True)
class ValidatedArchive:
    """Summary returned after full pre-extraction verification of a release archive."""

    archive_path: Path
    sha256: str
    manifest: ReleaseManifest
    member_count: int
    total_uncompressed_bytes: int


def compute_sha256(path: Path) -> str:
    """Compute the lowercase hexadecimal SHA-256 digest of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_excluded_file(filename: str) -> bool:
    """Return True if a local file must never be included in a release archive."""
    if filename in ALLOWED_ENV_TEMPLATE_NAMES:
        return False
    return any(fnmatch.fnmatch(filename, pattern) for pattern in EXCLUDED_FILE_PATTERNS)


def _normalize_member_path(raw_name: str) -> str:
    """Validate and normalize a tar member path, rejecting traversal or absolute paths."""
    if not raw_name or "\x00" in raw_name or "\\" in raw_name:
        raise ArtifactError(f"Invalid archive member path: {raw_name!r}")
    if raw_name.startswith("/"):
        raise ArtifactError(f"Absolute path forbidden in archive: {raw_name!r}")

    cleaned = raw_name[2:] if raw_name.startswith("./") else raw_name
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        raise ArtifactError(f"Empty root entry forbidden in archive: {raw_name!r}")

    parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ArtifactError(f"Path traversal forbidden in archive: {raw_name!r}")

    normalized = posixpath.normpath(cleaned)
    if normalized.startswith("/") or normalized == ".." or normalized.startswith("../"):
        raise ArtifactError(f"Unsafe normalized path in archive: {raw_name!r}")
    return normalized


def _add_directory_tree(tf: tarfile.TarFile, source_dir: Path, *, arc_prefix: str) -> int:
    """Add ``source_dir`` recursively under ``arc_prefix`` with strict exclusions."""
    root_info = tarfile.TarInfo(name=arc_prefix)
    root_info.type = tarfile.DIRTYPE
    root_info.mode = 0o755
    tf.addfile(root_info)

    file_count = 0
    for current_root, dirs, files in os.walk(source_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIR_NAMES)
        files = sorted(files)
        rel_root = Path(current_root).relative_to(source_dir)

        for dirname in dirs:
            full_dir = Path(current_root) / dirname
            if full_dir.is_symlink():
                raise ArtifactError(f"Symlink directories are not allowed in sources: {full_dir}")
            arcname = posixpath.join(arc_prefix, *(rel_root / dirname).parts)
            dir_info = tarfile.TarInfo(name=arcname)
            dir_info.type = tarfile.DIRTYPE
            dir_info.mode = 0o755
            tf.addfile(dir_info)

        for filename in files:
            if is_excluded_file(filename):
                continue
            full_file = Path(current_root) / filename
            if full_file.is_symlink() or not full_file.is_file():
                raise ArtifactError(
                    f"Symlinks and non-regular files are not allowed in sources: {full_file}"
                )
            arcname = posixpath.join(arc_prefix, *(rel_root / filename).parts)
            st = full_file.stat()
            file_info = tarfile.TarInfo(name=arcname)
            file_info.size = st.st_size
            file_info.mode = 0o755 if (st.st_mode & stat.S_IXUSR) else 0o644
            with full_file.open("rb") as fh:
                tf.addfile(file_info, fh)
            file_count += 1

    return file_count


def package_release(
    *,
    app_name: str,
    release_id: str,
    backend_revision: str,
    frontend_revision: str,
    backend_dir: Path,
    frontend_dir: Path,
    output_path: Path,
) -> PackageResult:
    """Package Django backend, pre-built React frontend, and manifest into a ``.tar.gz``."""
    try:
        manifest = ReleaseManifest(
            app_name=app_name,
            release_id=release_id,
            backend_revision=backend_revision,
            frontend_revision=frontend_revision,
            packaged_at=datetime.now(UTC),
        )
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
            for err in exc.errors(include_url=False, include_context=False, include_input=False)
        )
        raise ArtifactError(f"Invalid release metadata: {details}") from None

    resolved_backend = backend_dir.resolve()
    resolved_frontend = frontend_dir.resolve()

    if not resolved_backend.is_dir():
        raise ArtifactError(f"Backend directory not found: {backend_dir}")
    if not resolved_frontend.is_dir():
        raise ArtifactError(f"Frontend build directory not found: {frontend_dir}")

    index_html = resolved_frontend / "index.html"
    if not index_html.is_file() or index_html.is_symlink():
        raise ArtifactError(
            f"Incomplete React build in {frontend_dir}: missing regular 'index.html'."
        )

    manifest_bytes = (
        json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")

    if (resolved_frontend / FRONTEND_RELEASE_MARKER).exists():
        raise ArtifactError(
            f"Frontend build must not contain '{FRONTEND_RELEASE_MARKER}': "
            "this file is reserved for the release marker written by DeployKit."
        )
    marker_bytes = (json.dumps({"release_id": release_id}, sort_keys=True) + "\n").encode("utf-8")
    marker_info = tarfile.TarInfo(name=f"frontend_dist/{FRONTEND_RELEASE_MARKER}")
    marker_info.size = len(marker_bytes)
    marker_info.mode = 0o644

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = output_path.with_suffix(f"{output_path.suffix}.tmp")
    try:
        with tarfile.open(tmp_output, mode="w:gz") as tf:
            manifest_info = tarfile.TarInfo(name=MANIFEST_FILENAME)
            manifest_info.size = len(manifest_bytes)
            manifest_info.mode = 0o644
            tf.addfile(manifest_info, io.BytesIO(manifest_bytes))

            backend_files = _add_directory_tree(tf, resolved_backend, arc_prefix="backend")
            if backend_files == 0:
                raise ArtifactError(
                    f"Backend directory contains no packageable files: {backend_dir}"
                )
            _add_directory_tree(tf, resolved_frontend, arc_prefix="frontend_dist")
            tf.addfile(marker_info, io.BytesIO(marker_bytes))
        tmp_output.replace(output_path)
    except Exception:
        tmp_output.unlink(missing_ok=True)
        raise

    sha256 = compute_sha256(output_path)
    return PackageResult(archive_path=output_path, sha256=sha256, manifest=manifest)


def verify_archive(
    archive_path: Path,
    expected_sha256: str,
    *,
    expected_app_name: str | None = None,
    expected_release_id: str | None = None,
) -> ValidatedArchive:
    """Validate digest, member types, paths, bounds, and manifest without writing anything."""
    normalized_expected_sha = expected_sha256.lower().strip()
    if not SHA256_RE.match(normalized_expected_sha):
        raise ArtifactError("expected_sha256 must be a 64-character lowercase hex digest.")

    if not archive_path.is_file():
        raise ArtifactError(f"Archive file not found: {archive_path}")

    actual_sha = compute_sha256(archive_path)
    if not hmac.compare_digest(actual_sha, normalized_expected_sha):
        raise ArtifactError(
            f"SHA-256 mismatch for {archive_path.name}: "
            f"expected={normalized_expected_sha}, actual={actual_sha}."
        )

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
                    raise ArtifactError(
                        f"Archive exceeds maximum member limit ({MAX_ARCHIVE_FILES})."
                    )

                if not (member.isreg() or member.isdir()):
                    raise ArtifactError(
                        f"Forbidden member type for {member.name!r}: "
                        "only regular files and directories are allowed."
                    )

                if member.mode & SPECIAL_MODE_BITS:
                    raise ArtifactError(
                        f"Special permission bits (setuid/setgid/sticky) forbidden on "
                        f"{member.name!r}."
                    )

                norm_path = _normalize_member_path(member.name)
                if norm_path in seen_paths:
                    raise ArtifactError(
                        f"Duplicate member path forbidden in archive: {norm_path!r}"
                    )
                seen_paths.add(norm_path)

                if member.isreg():
                    if member.size < 0 or member.size > MAX_SINGLE_FILE_BYTES:
                        raise ArtifactError(
                            f"File size out of bounds for {norm_path!r} ({member.size} bytes)."
                        )
                    total_bytes += member.size
                    if total_bytes > MAX_UNCOMPRESSED_BYTES:
                        raise ArtifactError(
                            f"Archive exceeds maximum uncompressed size ({MAX_UNCOMPRESSED_BYTES})."
                        )

                    extracted = tf.extractfile(member)
                    if extracted is None:
                        raise ArtifactError(f"Could not read regular member {norm_path!r}.")

                    if norm_path == MANIFEST_FILENAME:
                        manifest_bytes = extracted.read()
                        if len(manifest_bytes) != member.size:
                            raise ArtifactError("Truncated archive while reading manifest.json.")
                    else:
                        bytes_read = 0
                        while chunk := extracted.read(65536):
                            bytes_read += len(chunk)
                        if bytes_read != member.size:
                            raise ArtifactError(
                                f"Truncated archive member {norm_path!r} "
                                f"({bytes_read}/{member.size} bytes)."
                            )

                    if norm_path.startswith("backend/"):
                        has_backend_file = True
                    if norm_path == "frontend_dist/index.html":
                        has_frontend_index = True
    except ArtifactError:
        raise
    except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
        raise ArtifactError(f"Corrupted or unreadable tar.gz archive: {exc}") from exc

    if manifest_bytes is None:
        raise ArtifactError(f"Required {MANIFEST_FILENAME!r} missing from archive root.")
    if not has_backend_file:
        raise ArtifactError("Archive is missing regular files under 'backend/'.")
    if not has_frontend_index:
        raise ArtifactError("Archive is missing 'frontend_dist/index.html'.")

    try:
        manifest_data = json.loads(manifest_bytes.decode("utf-8"))
        manifest = ReleaseManifest.model_validate(manifest_data)
    except Exception as exc:
        raise ArtifactError(f"Invalid {MANIFEST_FILENAME}: {exc}") from exc

    if expected_app_name is not None and manifest.app_name != expected_app_name:
        raise ArtifactError(
            f"Archive app_name {manifest.app_name!r} does not match expected {expected_app_name!r}."
        )
    if expected_release_id is not None and manifest.release_id != expected_release_id:
        raise ArtifactError(
            f"Archive release_id {manifest.release_id!r} does not match expected "
            f"{expected_release_id!r}."
        )

    return ValidatedArchive(
        archive_path=archive_path,
        sha256=actual_sha,
        manifest=manifest,
        member_count=member_count,
        total_uncompressed_bytes=total_bytes,
    )


def extract_verified_archive(
    archive_path: Path,
    destination_dir: Path,
    *,
    expected_sha256: str,
    expected_app_name: str | None = None,
    expected_release_id: str | None = None,
) -> ValidatedArchive:
    """Verify ``archive_path`` completely first, then extract it safely into ``destination_dir``."""
    validated = verify_archive(
        archive_path,
        expected_sha256,
        expected_app_name=expected_app_name,
        expected_release_id=expected_release_id,
    )

    destination_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = destination_dir.resolve()

    with tarfile.open(archive_path, mode="r:gz") as tf:
        for member in tf:
            rel_path = _normalize_member_path(member.name)
            target_path = (resolved_dest / rel_path).resolve()
            if target_path != resolved_dest and resolved_dest not in target_path.parents:
                raise ArtifactError(f"Archive entry escapes destination directory: {member.name!r}")

            if member.isdir():
                target_path.mkdir(parents=True, exist_ok=True)
            elif member.isreg():
                target_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise ArtifactError(f"Could not extract regular member {rel_path!r}.")
                with target_path.open("wb") as dst:
                    shutil.copyfileobj(extracted, dst)
                safe_mode = 0o755 if (member.mode & stat.S_IXUSR) else 0o644
                target_path.chmod(safe_mode)

    return validated
