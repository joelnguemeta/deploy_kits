"""Build identifiable witness release archives for acceptance (A v1/v2, B witness) (#33)."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from pathlib import Path

from deploykit.artifact import package_release

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_BACKEND = REPO_ROOT / "examples" / "sample_app" / "backend"


def _write_witness_frontend(dist_dir: Path, *, app_name: str, label: str) -> None:
    (dist_dir / "assets").mkdir(parents=True, exist_ok=True)
    (dist_dir / "assets" / "app.js").write_text(
        (
            "async function boot() {\n"
            "  const el = document.getElementById('api-version');\n"
            "  try {\n"
            "    const res = await fetch('/api/version/');\n"
            "    const data = await res.json();\n"
            "    if (el) el.textContent = `${data.app}:${data.release_id}:${data.label || ''}`;\n"
            "  } catch (err) {\n"
            "    if (el) el.textContent = 'api-error';\n"
            "  }\n"
            "}\n"
            "boot();\n"
        ),
        encoding="utf-8",
    )
    (dist_dir / "index.html").write_text(
        (
            "<!doctype html>\n"
            '<html lang="en">\n'
            f'<head><meta charset="utf-8"><title>{app_name} ({label})</title></head>\n'
            "<body>\n"
            f'  <div id="root" data-app="{app_name}" data-label="{label}">\n'
            f"    <h1>{label}</h1>\n"
            '    <p id="api-version">loading</p>\n'
            "  </div>\n"
            '  <script src="/assets/app.js"></script>\n'
            "</body>\n"
            "</html>\n"
        ),
        encoding="utf-8",
    )


def _write_witness_backend(backend_dir: Path, *, label: str) -> None:
    shutil.copytree(SAMPLE_BACKEND, backend_dir)
    urls_path = backend_dir / "config" / "urls.py"
    urls_text = urls_path.read_text(encoding="utf-8")
    needle = (
        '"release_id": os.environ.get("DEPLOYKIT_RELEASE_ID", "unknown"),\n'
        "        }\n    )\n\n\nurlpatterns"
    )
    urls_text = urls_text.replace(
        needle,
        f'"release_id": os.environ.get("DEPLOYKIT_RELEASE_ID", "unknown"),\n'
        f'            "label": {label!r},\n'
        "        }\n    )\n\n\nurlpatterns",
    )
    urls_path.write_text(urls_text, encoding="utf-8")


def build_witness_releases(output_dir: Path) -> dict[str, dict[str, str]]:
    """Package two identifiable versions of A (a1, a2) and one witness release of B (b1)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    specs = [
        ("a1", "app_alpha", "Alpha v1", "1111111", "aaaaaaa"),
        ("a2", "app_alpha", "Alpha v2", "2222222", "bbbbbbb"),
        ("b1", "app_beta", "Beta witness", "3333333", "ccccccc"),
    ]
    results: dict[str, dict[str, str]] = {}

    with tempfile.TemporaryDirectory(prefix="deploykit-witness-") as tmpdir:
        tmp_root = Path(tmpdir)
        for release_id, app_name, label, be_rev, fe_rev in specs:
            work = tmp_root / f"{app_name}-{release_id}"
            be_dir = work / "backend"
            fe_dir = work / "dist"
            _write_witness_backend(be_dir, label=label)
            _write_witness_frontend(fe_dir, app_name=app_name, label=label)

            pkg = package_release(
                app_name=app_name,
                release_id=release_id,
                backend_revision=be_rev,
                frontend_revision=fe_rev,
                backend_dir=be_dir,
                frontend_dir=fe_dir,
                output_path=output_dir / f"{app_name}-{release_id}.tar.gz",
            )
            results[release_id] = {
                "app_name": app_name,
                "release_id": release_id,
                "label": label,
                "archive_path": str(pkg.archive_path.resolve()),
                "sha256": pkg.sha256,
            }

    manifest_file = output_dir / "witness-releases.json"
    manifest_file.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build identifiable witness release archives for acceptance (a1, a2, b1)."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("acceptance/.generated/releases"),
    )
    args = parser.parse_args(argv)
    results = build_witness_releases(args.output_dir)
    print(json.dumps(results, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
