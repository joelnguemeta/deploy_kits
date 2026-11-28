"""Release archive packaging utilities (issue #11)."""

from __future__ import annotations

import fnmatch
import os
import posixpath
import stat
import tarfile
from pathlib import Path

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
    backend_dir: Path,
    frontend_dir: Path,
    output_path: Path,
) -> Path:
    """Package Django backend and pre-built React frontend into a ``.tar.gz`` archive."""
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

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = output_path.with_suffix(f"{output_path.suffix}.tmp")
    try:
        with tarfile.open(tmp_output, mode="w:gz") as tf:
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

    return output_path
