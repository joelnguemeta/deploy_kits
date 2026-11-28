"""Failure & recovery acceptance drill: broken Gunicorn release + witness B poller (#35)."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from deploykit.artifact import package_release
from deploykit.diagnostics import HttpProbeFn, _probe_http_json_release
from deploykit.logs import sanitize_log_excerpt

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_BACKEND = REPO_ROOT / "examples" / "sample_app" / "backend"


def build_broken_gunicorn_release(
    output_dir: Path,
    *,
    app_name: str = "app_alpha",
    release_id: str = "a_broken",
) -> dict[str, str]:
    """Package a valid archive whose Gunicorn WSGI entrypoint fails deterministically at boot."""
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="deploykit-broken-") as tmpdir:
        work = Path(tmpdir)
        be_dir = work / "backend"
        fe_dir = work / "dist"
        shutil.copytree(SAMPLE_BACKEND, be_dir)
        (be_dir / "config" / "wsgi.py").write_text(
            (
                '"""Intentionally broken WSGI entrypoint for acceptance drill (#35)."""\n\n'
                'raise RuntimeError("Simulated Gunicorn startup failure for acceptance drill")\n'
            ),
            encoding="utf-8",
        )
        fe_dir.mkdir(parents=True)
        (fe_dir / "index.html").write_text(
            f"<!doctype html><div id='root'>{app_name}-{release_id}</div>\n",
            encoding="utf-8",
        )

        pkg = package_release(
            app_name=app_name,
            release_id=release_id,
            backend_revision="deadbee",
            frontend_revision="deadbee",
            backend_dir=be_dir,
            frontend_dir=fe_dir,
            output_path=output_dir / f"{app_name}-{release_id}.tar.gz",
        )

    return {
        "app_name": app_name,
        "release_id": release_id,
        "archive_path": str(pkg.archive_path.resolve()),
        "sha256": pkg.sha256,
    }


@dataclass(frozen=True)
class WitnessSample:
    """Single timestamped health observation of witness app B."""

    timestamp: str
    status: str
    release_id: str | None
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "status": self.status,
            "release_id": self.release_id,
            "detail": self.detail,
        }


class WitnessPoller:
    """Continuously poll witness app B during failure delivery and rollback recovery."""

    def __init__(
        self,
        *,
        base_url: str,
        domain: str,
        healthcheck_path: str = "/healthz/",
        interval: float = 0.5,
        timeout: float = 2.0,
        http_probe: HttpProbeFn = _probe_http_json_release,
    ) -> None:
        self.base_url = base_url
        self.domain = domain
        self.healthcheck_path = healthcheck_path
        self.interval = interval
        self.timeout = timeout
        self.http_probe = http_probe
        self.samples: list[WitnessSample] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def poll_once(self) -> WitnessSample:
        status, rel, detail = self.http_probe(
            self.base_url, self.healthcheck_path, self.domain, self.timeout
        )
        sample = WitnessSample(
            timestamp=datetime.now(UTC).isoformat(),
            status=status,
            release_id=rel,
            detail=detail,
        )
        self.samples.append(sample)
        return sample

    def _run(self) -> None:
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(self.interval)

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> list[WitnessSample]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        return list(self.samples)

    def all_healthy(self, *, expected_release: str | None = None) -> bool:
        if not self.samples:
            return False
        for sample in self.samples:
            if sample.status != "ok":
                return False
            if expected_release is not None and sample.release_id != expected_release:
                return False
        return True


def write_drill_report(
    *,
    output_dir: Path,
    app_name: str,
    broken_release: str,
    restored_release: str,
    failed_step: str,
    filtered_diagnostic: str,
    witness_samples: list[WitnessSample],
    known_secrets: Iterable[str] = (),
    secret_keys: Iterable[str] = (),
) -> tuple[Path, Path]:
    """Persist JSON and Markdown drill evidence with sanitized diagnostic and witness timeline."""
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_diag = sanitize_log_excerpt(
        filtered_diagnostic,
        known_secrets=known_secrets,
        secret_keys=secret_keys,
    )
    payload = {
        "recorded_at": datetime.now(UTC).isoformat(),
        "app_name": app_name,
        "broken_release": broken_release,
        "restored_release": restored_release,
        "failed_step": failed_step,
        "filtered_diagnostic": safe_diag,
        "witness_samples": [s.to_dict() for s in witness_samples],
        "witness_all_ok": bool(witness_samples) and all(s.status == "ok" for s in witness_samples),
    }

    json_path = output_dir / "drill-report.json"
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    all_ok = payload["witness_all_ok"]
    md_lines = [
        "# Compte rendu de recette : panne Gunicorn et récupération",
        "",
        f"- **Application** : `{app_name}`",
        f"- **Release défaillante** : `{broken_release}`",
        f"- **Étape en défaut** : `{failed_step}`",
        f"- **Release restaurée** : `{restored_release}`",
        f"- **Sondes témoin B** : `{len(witness_samples)}` mesures (`all_ok={all_ok}`)",
        "",
        "## Diagnostic filtré",
        "```text",
        safe_diag,
        "```",
        "",
        "## Réponses horodatées du témoin B",
        "| Horodatage (UTC) | Statut | Release observée |",
        "| --- | --- | --- |",
    ]
    for s in witness_samples:
        md_lines.append(f"| `{s.timestamp}` | `{s.status}` | `{s.release_id or 'unknown'}` |")

    md_path = output_dir / "drill-report.md"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return json_path, md_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build broken Gunicorn witness release or poll witness app B during drill."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build-broken", help="Build a release whose Gunicorn fails to boot.")
    p_build.add_argument("--output-dir", type=Path, default=Path("acceptance/.generated/releases"))
    p_build.add_argument("--app", default="app_alpha")
    p_build.add_argument("--release-id", default="a_broken")

    p_poll = sub.add_parser("poll-witness", help="Poll witness app B for a fixed duration.")
    p_poll.add_argument("--base-url", default="http://127.0.0.1")
    p_poll.add_argument("--domain", default="beta.recette.local")
    p_poll.add_argument("--duration", type=float, default=5.0)
    p_poll.add_argument("--interval", type=float, default=0.5)

    args = parser.parse_args(argv)
    if args.cmd == "build-broken":
        info = build_broken_gunicorn_release(
            args.output_dir, app_name=args.app, release_id=args.release_id
        )
        print(json.dumps(info, indent=2, sort_keys=True))
        return 0

    poller = WitnessPoller(
        base_url=args.base_url,
        domain=args.domain,
        interval=args.interval,
    )
    poller.start()
    time.sleep(args.duration)
    samples = poller.stop()
    print(json.dumps([s.to_dict() for s in samples], indent=2))
    return 0 if poller.all_healthy() else 1


if __name__ == "__main__":
    raise SystemExit(main())
