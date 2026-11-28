"""Render and publish a verified, secret-free CD deployment summary (issue #43)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable
from pathlib import Path

from deploykit.diagnostics import ReleaseStatusReport
from deploykit.logs import sanitize_log_excerpt


def _format_observed(status: str, release: str | None) -> str:
    if status == "ok" and release:
        return f"`{release}`"
    if status == "unavailable":
        return "`unknown` (service unavailable)"
    return "`unknown` (unverified HTTP response)"


def render_cd_summary(
    *,
    app_name: str,
    app_domain: str,
    expected_release_id: str,
    backend_revision: str,
    frontend_revision: str,
    sha256: str,
    deploy_exit_code: int,
    status_report: ReleaseStatusReport,
    filtered_logs: str | None = None,
    known_secrets: Iterable[str] = (),
    secret_keys: Iterable[str] = (),
) -> tuple[str, int]:
    """Render Markdown summary and return ``(markdown, effective_exit_code)``.

    An HTTP 200 served by an older release forces a non-zero exit code even if
    the preceding deploy step exited 0, while preserving non-zero deploy exit codes.
    """
    be_ok = (
        status_report.http_observed.backend_status == "ok"
        and status_report.http_observed.backend_release == expected_release_id
    )
    fe_ok = (
        status_report.http_observed.frontend_status == "ok"
        and status_report.http_observed.frontend_release == expected_release_id
    )

    mismatch_reasons: list[str] = []
    if not be_ok:
        observed_be = (
            status_report.http_observed.backend_release
            or status_report.http_observed.backend_status
        )
        mismatch_reasons.append(
            f"Backend serves `{observed_be}` instead of expected `{expected_release_id}`."
        )
    if not fe_ok:
        observed_fe = (
            status_report.http_observed.frontend_release
            or status_report.http_observed.frontend_status
        )
        mismatch_reasons.append(
            f"Frontend serves `{observed_fe}` instead of expected `{expected_release_id}`."
        )

    if deploy_exit_code != 0:
        effective_rc = deploy_exit_code
    elif mismatch_reasons:
        effective_rc = 1
    else:
        effective_rc = 0

    outcome_badge = "SUCCEEDED" if effective_rc == 0 else "FAILED"
    current_rel = status_report.current_release or "not set"
    schema_changed = (
        "unknown"
        if status_report.migrations.schema_changed is None
        else str(status_report.migrations.schema_changed).lower()
    )

    be_obs = _format_observed(
        status_report.http_observed.backend_status,
        status_report.http_observed.backend_release,
    )
    fe_obs = _format_observed(
        status_report.http_observed.frontend_status,
        status_report.http_observed.frontend_release,
    )
    mig_status = status_report.migrations.status

    lines = [
        f"## DeployKit Recette Delivery — {outcome_badge}",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Application | `{app_name}` (`{app_domain}`) |",
        f"| Expected release | `{expected_release_id}` |",
        f"| Backend revision | `{backend_revision}` |",
        f"| Frontend revision | `{frontend_revision}` |",
        f"| Archive SHA-256 | `{sha256}` |",
        f"| Current symlink | `{current_rel}` |",
        f"| Migrations | `status={mig_status}`, `schema_changed={schema_changed}` |",
        f"| Observed HTTP backend | {be_obs} |",
        f"| Observed HTTP frontend | {fe_obs} |",
    ]

    if effective_rc != 0:
        confirmed = status_report.last_confirmed_step or "none"
        failed_step = status_report.failed_step or "verify_http"
        lines.extend(
            [
                "",
                "### Failure Diagnostic",
                f"- **Exit code**: `{effective_rc}`",
                f"- **Last confirmed step**: `{confirmed}`",
                f"- **Failed / interrupted step**: `{failed_step}`",
            ]
        )
        for reason in mismatch_reasons:
            lines.append(f"- **Version check**: {reason}")
        if filtered_logs is not None and filtered_logs.strip():
            safe_logs = sanitize_log_excerpt(
                filtered_logs,
                known_secrets=known_secrets,
                secret_keys=secret_keys,
            )
            lines.extend(["", "```text", safe_logs, "```"])

    return "\n".join(lines) + "\n", effective_rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Publish verified CD deployment summary to GITHUB_STEP_SUMMARY."
    )
    parser.add_argument("--app", required=True)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--expected-release", required=True)
    parser.add_argument("--backend-rev", required=True)
    parser.add_argument("--frontend-rev", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--deploy-exit-code", type=int, required=True)
    parser.add_argument("--status-json", type=Path, required=True)
    parser.add_argument("--summary-file", type=Path, default=None)
    args = parser.parse_args(argv)

    raw_payload = json.loads(args.status_json.read_text(encoding="utf-8"))
    filtered_logs = raw_payload.pop("gunicorn_logs", None)
    report = ReleaseStatusReport.model_validate(raw_payload)

    markdown, effective_rc = render_cd_summary(
        app_name=args.app,
        app_domain=args.domain,
        expected_release_id=args.expected_release,
        backend_revision=args.backend_rev,
        frontend_revision=args.frontend_rev,
        sha256=args.sha256,
        deploy_exit_code=args.deploy_exit_code,
        status_report=report,
        filtered_logs=filtered_logs if isinstance(filtered_logs, str) else None,
    )

    summary_target = args.summary_file
    if summary_target is None:
        env_summary = os.environ.get("GITHUB_STEP_SUMMARY", "")
        if env_summary:
            summary_target = Path(env_summary)

    if summary_target is not None:
        summary_target.parent.mkdir(parents=True, exist_ok=True)
        with summary_target.open("a", encoding="utf-8") as fh:
            fh.write(markdown)
    else:
        sys.stdout.write(markdown)

    return effective_rc


if __name__ == "__main__":
    raise SystemExit(main())
