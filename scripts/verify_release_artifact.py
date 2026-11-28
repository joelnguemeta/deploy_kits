"""Verify a downloaded release archive against its expected SHA-256 and metadata (issue #40)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from deploykit.artifact import ArtifactError, verify_archive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify a DeployKit release archive digest, manifest, and member safety."
    )
    parser.add_argument("--archive", required=True, type=Path, help="Path to the .tar.gz archive.")
    parser.add_argument("--sha256", required=True, help="Expected 64-character hex SHA-256 digest.")
    parser.add_argument("--app", default=None, help="Expected app_name in manifest.json.")
    parser.add_argument("--release-id", default=None, help="Expected release_id in manifest.json.")
    parser.add_argument(
        "--backend-rev", default=None, help="Expected backend_revision in manifest.json."
    )
    parser.add_argument(
        "--frontend-rev", default=None, help="Expected frontend_revision in manifest.json."
    )
    args = parser.parse_args(argv)

    try:
        validated = verify_archive(
            args.archive,
            args.sha256,
            expected_app_name=args.app,
            expected_release_id=args.release_id,
        )
    except ArtifactError as exc:
        print(f"Release artifact verification failed: {exc}", file=sys.stderr)
        return 1

    if (
        args.backend_rev is not None
        and validated.manifest.backend_revision != args.backend_rev.lower().strip()
    ):
        print(
            f"Backend revision mismatch: manifest={validated.manifest.backend_revision}, "
            f"expected={args.backend_rev}",
            file=sys.stderr,
        )
        return 1

    if (
        args.frontend_rev is not None
        and validated.manifest.frontend_revision != args.frontend_rev.lower().strip()
    ):
        print(
            f"Frontend revision mismatch: manifest={validated.manifest.frontend_revision}, "
            f"expected={args.frontend_rev}",
            file=sys.stderr,
        )
        return 1

    print(
        f"Verified archive {validated.archive_path.name}: "
        f"app={validated.manifest.app_name} "
        f"release={validated.manifest.release_id} "
        f"sha256={validated.sha256}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
