"""Release archive packaging, manifest, and integrity utilities (issues #11, #12)."""

from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import os
import posixpath
import re
import stat
import tarfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from deploykit.config import APP_NAME_RE

MANIFEST_FILENAME = "manifest.json"
RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,62}$")
REVISION_RE = re.compile(r"^[a-f0-9]{7,40}$")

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
        tmp_output.replace(output_path)
    except Exception:
        tmp_output.unlink(missing_ok=True)
        raise

    sha256 = compute_sha256(output_path)
    return PackageResult(archive_path=output_path, sha256=sha256, manifest=manifest)
