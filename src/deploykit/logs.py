"""Collect, bound, and redact per-application Gunicorn logs after failure (issue #29)."""

from __future__ import annotations

import re
import shlex
import subprocess
from collections.abc import Iterable
from pathlib import Path

from deploykit.config import APP_NAME_RE, DeployKitConfig

DEFAULT_LOG_MAX_LINES = 40
DEFAULT_LOG_MAX_CHARS = 4096
REDACTED = "[REDACTED]"

_SENSITIVE_KEY_RE = re.compile(
    r"(SECRET|PASSWORD|PASSWD|TOKEN|API_KEY|PRIVATE_KEY|ACCESS_KEY|DATABASE_URL|DSN)",
    re.IGNORECASE,
)
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)")
_BEARER_TOKEN_RE = re.compile(r"(Authorization\s*[:=]\s*Bearer\s+)(\S+)", re.IGNORECASE)


def gunicorn_unit_name(app_name: str) -> str:
    """Return the systemd unit name strictly scoped to a single DeployKit application."""
    if not APP_NAME_RE.match(app_name):
        raise ValueError(f"Invalid application name for Gunicorn logs: {app_name!r}")
    return f"deploykit-{app_name}-web.service"


def parse_env_secret_values(
    env_text: str,
    *,
    secret_keys: Iterable[str] = (),
) -> set[str]:
    """Extract secret values from a ``.env`` payload for redaction."""
    tracked_keys = {k.strip() for k in secret_keys if k.strip()}
    values: set[str] = set()
    for raw_line in env_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key.removeprefix("export ").strip()
        val = raw_val.strip().strip("\"'")
        if not val:
            continue
        if key in tracked_keys or _SENSITIVE_KEY_RE.search(key):
            values.add(val)
    return values


def _redact_key_assignments(text: str, secret_keys: Iterable[str]) -> str:
    keys = [re.escape(k.strip()) for k in secret_keys if k.strip()]
    if not keys:
        return text
    pattern = re.compile(
        r"\b(" + "|".join(keys) + r")(\s*[:=]\s*)(['\"]?)([^\s'\";,]+)(\3)",
    )
    return pattern.sub(rf"\1\2\3{REDACTED}\5", text)


def sanitize_log_excerpt(
    raw_logs: str,
    *,
    known_secrets: Iterable[str] = (),
    secret_keys: Iterable[str] = (),
    max_lines: int = DEFAULT_LOG_MAX_LINES,
    max_chars: int = DEFAULT_LOG_MAX_CHARS,
) -> str:
    """Keep the trailing relevant lines, bound length, and redact all known/pattern secrets."""
    lines = [line for line in raw_logs.splitlines() if line.strip()]
    if max_lines > 0 and len(lines) > max_lines:
        lines = lines[-max_lines:]
    text = "\n".join(lines)

    # Redact exact known secret values (longest first to avoid partial leaks).
    unique_secrets = sorted(
        {s for s in known_secrets if isinstance(s, str) and len(s) >= 4},
        key=len,
        reverse=True,
    )
    for secret in unique_secrets:
        text = text.replace(secret, REDACTED)

    # Redact assignments for declared secret keys and common credential formats.
    text = _redact_key_assignments(text, secret_keys)
    text = _URL_CREDENTIALS_RE.sub(rf"\1{REDACTED}\3", text)
    text = _BEARER_TOKEN_RE.sub(rf"\1{REDACTED}", text)

    if max_chars > 0 and len(text) > max_chars:
        marker = "[truncated]\n"
        keep = max(max_chars - len(marker), 0)
        text = marker + text[-keep:]
    return text


def build_remote_journal_command(
    config: DeployKitConfig,
    *,
    max_lines: int = DEFAULT_LOG_MAX_LINES,
) -> list[str]:
    """Build a read-only SSH command fetching only the target app's Gunicorn journal lines."""
    unit = gunicorn_unit_name(config.app.name)
    remote_argv = [
        "journalctl",
        "-u",
        unit,
        "-n",
        str(max_lines),
        "--no-pager",
        "--output=short-iso",
    ]
    cmd = [
        "ssh",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=10",
        "-p",
        str(config.ssh.port),
    ]
    if config.ssh.known_hosts_path is not None:
        cmd.extend(["-o", f"UserKnownHostsFile={config.ssh.known_hosts_path}"])
    cmd.append(f"{config.ssh.user}@{config.ssh.host}")
    cmd.append(" ".join(shlex.quote(arg) for arg in remote_argv))
    return cmd


def collect_filtered_gunicorn_logs(
    config: DeployKitConfig,
    *,
    max_lines: int = DEFAULT_LOG_MAX_LINES,
    max_chars: int = DEFAULT_LOG_MAX_CHARS,
    local_log_file: Path | None = None,
    local_env_file: Path | None = None,
    extra_secrets: Iterable[str] = (),
) -> str:
    """Collect and sanitize the latest Gunicorn log lines for ``config.app.name`` only."""
    known_secrets = set(extra_secrets)
    if local_env_file is not None and local_env_file.is_file():
        known_secrets.update(
            parse_env_secret_values(
                local_env_file.read_text(encoding="utf-8", errors="replace"),
                secret_keys=config.secrets.required,
            )
        )

    if local_log_file is not None:
        if not local_log_file.is_file():
            return f"(no Gunicorn log file found at {local_log_file})"
        raw_logs = local_log_file.read_text(encoding="utf-8", errors="replace")
    else:
        cmd = build_remote_journal_command(config, max_lines=max_lines)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            err = proc.stderr.strip() or f"exit code {proc.returncode}"
            return (
                f"(unable to fetch Gunicorn logs for {gunicorn_unit_name(config.app.name)}: {err})"
            )
        raw_logs = proc.stdout

    return sanitize_log_excerpt(
        raw_logs,
        known_secrets=known_secrets,
        secret_keys=config.secrets.required,
        max_lines=max_lines,
        max_chars=max_chars,
    )


def format_failure_log_block(
    *,
    app_name: str,
    log_excerpt: str,
    step: str | None = None,
    cause: str | None = None,
) -> str:
    """Format a post-failure diagnostic block preserving step, cause, and filtered logs."""
    unit = gunicorn_unit_name(app_name)
    lines = [f"Gunicorn diagnostic excerpt ({unit}):"]
    if step:
        lines.append(f"  Step  : {step}")
    if cause:
        lines.append(f"  Cause : {cause}")
    lines.append("  Logs  :")
    if log_excerpt.strip():
        for log_line in log_excerpt.splitlines():
            lines.append(f"    {log_line}")
    else:
        lines.append("    (no recent log entries)")
    return "\n".join(lines)
