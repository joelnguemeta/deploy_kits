"""DeployKit command-line interface."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Annotated, Literal

import typer
import yaml
from pydantic import ValidationError

from deploykit.artifact import ArtifactError, package_release
from deploykit.config import load_config
from deploykit.diagnostics import (
    collect_local_release_status,
    collect_remote_release_status,
    format_release_status,
)
from deploykit.locking import (
    LOCK_CONTENTION_EXIT_CODE,
    LocalLockTarget,
    LockContentionError,
    LockError,
    LockTarget,
    SshLockTarget,
    acquire_app_lock,
    acquire_vps_lock,
)
from deploykit.logs import (
    DEFAULT_LOG_MAX_LINES,
    collect_filtered_gunicorn_logs,
    format_failure_log_block,
)
from deploykit.operation_state import (
    UNCERTAIN_STATE_EXIT_CODE,
    OperationTracker,
    UncertainOperationError,
    detect_ssh_interruption,
    format_recovery_checks,
)
from deploykit.rollback import (
    ROLLBACK_UNSAFE_SCHEMA_EXIT_CODE,
    RollbackError,
    RollbackUnsafeSchemaError,
    execute_local_rollback,
)

app = typer.Typer(
    name="deploykit",
    help="Native Django and React deployment automation on Ubuntu 24.04 VPS.",
    no_args_is_help=True,
    add_completion=False,
)


def _format_loc(loc: tuple[str | int, ...]) -> str:
    if not loc:
        return "<root>"
    return ".".join(str(part) for part in loc)


def _format_yaml_error(exc: yaml.YAMLError) -> str:
    problem = getattr(exc, "problem", None) or "invalid YAML syntax"
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return f"YAML syntax error at line {mark.line + 1}, column {mark.column + 1}: {problem}"
    return f"YAML syntax error: {problem}"


@app.callback()
def main() -> None:
    """DeployKit CLI entry point."""


@app.command()
def validate(
    config_file: Annotated[
        Path,
        typer.Argument(
            help="Path to the deploykit.yml configuration file.",
            exists=False,
            readable=True,
        ),
    ] = Path("deploykit.yml"),
) -> None:
    """Validate a deploykit.yml file offline without network access."""
    try:
        config = load_config(config_file)
    except FileNotFoundError:
        typer.echo(f"Configuration file not found: {config_file}", err=True)
        raise typer.Exit(code=2) from None
    except IsADirectoryError:
        typer.echo(f"Configuration path is a directory, not a file: {config_file}", err=True)
        raise typer.Exit(code=2) from None
    except yaml.YAMLError as exc:
        typer.echo(_format_yaml_error(exc), err=True)
        raise typer.Exit(code=2) from None
    except TypeError as exc:
        typer.echo(f"Configuration error: {exc}", err=True)
        raise typer.Exit(code=2) from None
    except ValidationError as exc:
        typer.echo(f"Invalid configuration in {config_file}:", err=True)
        for error in exc.errors(include_url=False, include_context=False, include_input=False):
            field_path = _format_loc(error["loc"])
            message = error["msg"]
            typer.echo(f"  - {field_path}: {message}", err=True)
        raise typer.Exit(code=2) from None

    typer.echo(
        f"Configuration valid: app={config.app.name} "
        f"domain={config.app.domain} "
        f"target={config.ssh.user}@{config.ssh.host}:{config.ssh.port}"
    )


@app.command()
def package(
    app_name: Annotated[
        str,
        typer.Option(
            "--app",
            help="Target application name matching deploykit.yml app.name.",
        ),
    ],
    release_id: Annotated[
        str,
        typer.Option(
            "--release-id",
            help="Unique identifier for this release (e.g. 20261128-abc1234).",
        ),
    ],
    backend_rev: Annotated[
        str,
        typer.Option(
            "--backend-rev",
            help="Git commit hash (7-40 hex chars) of the Django backend source.",
        ),
    ],
    frontend_rev: Annotated[
        str,
        typer.Option(
            "--frontend-rev",
            help="Git commit hash (7-40 hex chars) of the React frontend source.",
        ),
    ],
    backend_dir: Annotated[
        Path,
        typer.Option(
            "--backend-dir",
            help="Path to the Django backend source directory.",
        ),
    ],
    frontend_dir: Annotated[
        Path,
        typer.Option(
            "--frontend-dir",
            help="Path to the compiled React build directory (must contain index.html).",
        ),
    ],
    output: Annotated[
        Path,
        typer.Option(
            "--output",
            "-o",
            help="Destination path for the generated .tar.gz release archive.",
        ),
    ],
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit packaging output (archive path, SHA-256, manifest) as JSON.",
        ),
    ] = False,
) -> None:
    """Assemble backend/, frontend_dist/, and manifest.json into a release archive."""
    try:
        result = package_release(
            app_name=app_name,
            release_id=release_id,
            backend_revision=backend_rev,
            frontend_revision=frontend_rev,
            backend_dir=backend_dir,
            frontend_dir=frontend_dir,
            output_path=output,
        )
    except ArtifactError as exc:
        typer.echo(f"Packaging error: {exc}", err=True)
        raise typer.Exit(code=2) from None

    if as_json:
        payload = {
            "archive_path": str(result.archive_path),
            "sha256": result.sha256,
            "manifest": result.manifest.model_dump(mode="json"),
        }
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        typer.echo(f"Archive: {result.archive_path}")
        typer.echo(f"App: {result.manifest.app_name}")
        typer.echo(f"Release: {result.manifest.release_id}")
        typer.echo(f"Backend revision: {result.manifest.backend_revision}")
        typer.echo(f"Frontend revision: {result.manifest.frontend_revision}")
        typer.echo(f"SHA-256: {result.sha256}")


@app.command(
    context_settings={"allow_extra_args": True, "ignore_unknown_options": False},
)
def lock(
    command: Annotated[
        list[str],
        typer.Argument(help="Mutating command to execute while holding the application lock."),
    ],
    config_file: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Path to the deploykit.yml configuration file.",
        ),
    ] = Path("deploykit.yml"),
    operation: Annotated[
        str,
        typer.Option(
            "--operation",
            help="Operation label recorded in lock metadata (e.g. deploy, rollback, provision).",
        ),
    ] = "deploy",
    scope: Annotated[
        Literal["app", "vps"],
        typer.Option(
            "--scope",
            help="Lock scope: 'app' (shared VPS + exclusive app) or 'vps' (exclusive VPS).",
        ),
    ] = "app",
    wait_timeout: Annotated[
        float,
        typer.Option(
            "--wait-timeout",
            min=0.0,
            help="Seconds to wait for the application lock before failing (default: 0, fail fast).",
        ),
    ] = 0.0,
    local_lock_dir: Annotated[
        Path | None,
        typer.Option(
            "--local-lock-dir",
            help="Acquire lock on a local directory instead of over SSH (for on-host/test runs).",
        ),
    ] = None,
    state_dir: Annotated[
        Path | None,
        typer.Option(
            "--state-dir",
            help="Directory storing confirmed steps and interrupted-operation state.",
        ),
    ] = None,
    release_id: Annotated[
        str | None,
        typer.Option(
            "--release-id",
            help="Optional release identifier recorded in operation state.",
        ),
    ] = None,
    step: Annotated[
        str,
        typer.Option(
            "--step",
            help="Step name recorded while the wrapped mutating command executes.",
        ),
    ] = "execute",
    acknowledge_uncertain: Annotated[
        bool,
        typer.Option(
            "--acknowledge-uncertain",
            help="Acknowledge that remote VPS state was verified after an SSH interruption.",
        ),
    ] = False,
) -> None:
    """Acquire the required lock before running a mutating operation and track confirmed steps."""
    if not command:
        typer.echo("A command to execute under lock is required.", err=True)
        raise typer.Exit(code=2)

    try:
        config = load_config(config_file)
    except (
        FileNotFoundError,
        IsADirectoryError,
        yaml.YAMLError,
        TypeError,
        ValidationError,
    ) as exc:
        typer.echo(f"Invalid configuration: {exc}", err=True)
        raise typer.Exit(code=2) from None

    resolved_state_dir = state_dir or (config_file.resolve().parent / ".deploykit-state")
    tracker = OperationTracker(
        state_dir=resolved_state_dir,
        app_name=config.app.name,
        domain=config.app.domain,
        operation=operation,
        release_id=release_id,
    )

    try:
        tracker.check_previous_state(acknowledge_uncertain=acknowledge_uncertain)
    except UncertainOperationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=UNCERTAIN_STATE_EXIT_CODE) from None

    target: LockTarget = (
        LocalLockTarget(lock_dir=local_lock_dir)
        if local_lock_dir is not None
        else SshLockTarget(ssh=config.ssh)
    )

    try:
        lock_ctx = (
            acquire_vps_lock(
                target=target,
                operation=operation,
                app_name=config.app.name,
                wait_timeout=wait_timeout,
            )
            if scope == "vps"
            else acquire_app_lock(
                app_name=config.app.name,
                target=target,
                operation=operation,
                wait_timeout=wait_timeout,
            )
        )
        with lock_ctx as session:
            tracker.start()
            tracker.confirm_step("lock_acquired")
            tracker.begin_step(step)
            completed = subprocess.run(command, check=False)
            lock_still_alive = session.alive
    except LockContentionError as exc:
        typer.echo(f"Lock contention: {exc}", err=True)
        raise typer.Exit(code=LOCK_CONTENTION_EXIT_CODE) from None
    except LockError as exc:
        typer.echo(f"Lock error: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if detect_ssh_interruption(exit_code=completed.returncode, lock_alive=lock_still_alive):
        record = tracker.mark_uncertain(
            f"Remote connection interrupted during step '{step}' (exit={completed.returncode}, "
            f"lock_alive={lock_still_alive})."
        )
        typer.echo(format_recovery_checks(record), err=True)
        raise typer.Exit(code=UNCERTAIN_STATE_EXIT_CODE)

    if completed.returncode != 0:
        tracker.mark_failed(f"Step '{step}' failed with exit code {completed.returncode}.")
        raise typer.Exit(code=completed.returncode)

    tracker.confirm_step(step)
    tracker.mark_succeeded()


@app.command()
def status(
    config_file: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Path to the deploykit.yml configuration file.",
        ),
    ] = Path("deploykit.yml"),
    state_dir: Annotated[
        Path | None,
        typer.Option(
            "--state-dir",
            help="Directory storing confirmed steps and interrupted-operation state.",
        ),
    ] = None,
    local_apps_root: Annotated[
        Path | None,
        typer.Option(
            "--local-apps-root",
            help="Inspect a local apps root instead of querying the VPS over SSH.",
        ),
    ] = None,
    http_base_url: Annotated[
        str,
        typer.Option(
            "--http-base-url",
            help="Base URL used to probe Nginx health and frontend release marker.",
        ),
    ] = "http://127.0.0.1",
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit release status report as JSON.",
        ),
    ] = False,
    include_logs: Annotated[
        bool,
        typer.Option(
            "--include-logs",
            help="Append a bounded, secret-redacted Gunicorn log excerpt for this app.",
        ),
    ] = False,
    log_lines: Annotated[
        int,
        typer.Option(
            "--log-lines",
            min=1,
            max=200,
            help="Maximum number of Gunicorn log lines to include.",
        ),
    ] = DEFAULT_LOG_MAX_LINES,
    local_log_file: Annotated[
        Path | None,
        typer.Option(
            "--local-log-file",
            help="Read Gunicorn logs from a local file instead of remote journalctl.",
        ),
    ] = None,
    local_env_file: Annotated[
        Path | None,
        typer.Option(
            "--local-env-file",
            help="Optional local .env file whose secret values are redacted from logs.",
        ),
    ] = None,
) -> None:
    """Display last confirmed step, migrations, current target, and observed HTTP versions."""
    try:
        config = load_config(config_file)
    except (
        FileNotFoundError,
        IsADirectoryError,
        yaml.YAMLError,
        TypeError,
        ValidationError,
    ) as exc:
        typer.echo(f"Invalid configuration: {exc}", err=True)
        raise typer.Exit(code=2) from None

    resolved_state_dir = state_dir or (config_file.resolve().parent / ".deploykit-state")

    if local_apps_root is not None:
        report = collect_local_release_status(
            app_name=config.app.name,
            domain=config.app.domain,
            state_dir=resolved_state_dir,
            apps_root=local_apps_root,
            healthcheck_path=config.backend.healthcheck_path,
            http_base_url=http_base_url,
        )
    else:
        report = collect_remote_release_status(
            config,
            state_dir=resolved_state_dir,
            http_base_url=http_base_url,
        )

    excerpt: str | None = None
    if include_logs:
        excerpt = collect_filtered_gunicorn_logs(
            config,
            max_lines=log_lines,
            local_log_file=local_log_file,
            local_env_file=local_env_file,
        )

    if as_json:
        payload = report.model_dump(mode="json")
        if excerpt is not None:
            payload["gunicorn_logs"] = excerpt
        typer.echo(json.dumps(payload, indent=2, sort_keys=True))
    else:
        typer.echo(format_release_status(report))
        if excerpt is not None:
            typer.echo("")
            typer.echo(
                format_failure_log_block(
                    app_name=config.app.name,
                    step=report.failed_step or report.last_confirmed_step,
                    cause=report.http_observed.detail,
                    log_excerpt=excerpt,
                )
            )


@app.command()
def logs(
    config_file: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Path to the deploykit.yml configuration file.",
        ),
    ] = Path("deploykit.yml"),
    lines: Annotated[
        int,
        typer.Option(
            "--lines",
            "-n",
            min=1,
            max=200,
            help="Maximum number of Gunicorn log lines to display.",
        ),
    ] = DEFAULT_LOG_MAX_LINES,
    step: Annotated[
        str | None,
        typer.Option(
            "--step",
            help="Optional failed step label to display above the log excerpt.",
        ),
    ] = None,
    cause: Annotated[
        str | None,
        typer.Option(
            "--cause",
            help="Optional root-cause summary to display above the log excerpt.",
        ),
    ] = None,
    local_log_file: Annotated[
        Path | None,
        typer.Option(
            "--local-log-file",
            help="Read Gunicorn logs from a local file instead of remote journalctl.",
        ),
    ] = None,
    local_env_file: Annotated[
        Path | None,
        typer.Option(
            "--local-env-file",
            help="Optional local .env file whose secret values are redacted from logs.",
        ),
    ] = None,
) -> None:
    """Display a bounded, secret-redacted Gunicorn log excerpt for this application only."""
    try:
        config = load_config(config_file)
    except (
        FileNotFoundError,
        IsADirectoryError,
        yaml.YAMLError,
        TypeError,
        ValidationError,
    ) as exc:
        typer.echo(f"Invalid configuration: {exc}", err=True)
        raise typer.Exit(code=2) from None

    excerpt = collect_filtered_gunicorn_logs(
        config,
        max_lines=lines,
        local_log_file=local_log_file,
        local_env_file=local_env_file,
    )
    typer.echo(
        format_failure_log_block(
            app_name=config.app.name,
            step=step,
            cause=cause,
            log_excerpt=excerpt,
        )
    )


@app.command()
def rollback(
    config_file: Annotated[
        Path,
        typer.Option(
            "--config",
            "-c",
            help="Path to the deploykit.yml configuration file.",
        ),
    ] = Path("deploykit.yml"),
    to_release: Annotated[
        str | None,
        typer.Option(
            "--to-release",
            help="Target release ID to restore (defaults to previous_release in activation.json).",
        ),
    ] = None,
    state_dir: Annotated[
        Path | None,
        typer.Option(
            "--state-dir",
            help="Directory storing confirmed steps and interrupted-operation state.",
        ),
    ] = None,
    local_apps_root: Annotated[
        Path,
        typer.Option(
            "--local-apps-root",
            help="Applications root directory (default: /opt/apps).",
        ),
    ] = Path("/opt/apps"),
    local_lock_dir: Annotated[
        Path | None,
        typer.Option(
            "--local-lock-dir",
            help="Acquire lock on a local directory instead of over SSH.",
        ),
    ] = None,
    http_base_url: Annotated[
        str,
        typer.Option(
            "--http-base-url",
            help="Base URL used to verify restored backend and frontend versions over HTTP.",
        ),
    ] = "http://127.0.0.1",
    acknowledge_uncertain: Annotated[
        bool,
        typer.Option(
            "--acknowledge-uncertain",
            help="Acknowledge that remote VPS state was verified after an SSH interruption.",
        ),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option(
            "--json",
            help="Emit rollback result as JSON.",
        ),
    ] = False,
) -> None:
    """Restore a schema-compatible previous release under lock and verify HTTP health."""
    try:
        config = load_config(config_file)
    except (
        FileNotFoundError,
        IsADirectoryError,
        yaml.YAMLError,
        TypeError,
        ValidationError,
    ) as exc:
        typer.echo(f"Invalid configuration: {exc}", err=True)
        raise typer.Exit(code=2) from None

    resolved_state_dir = state_dir or (config_file.resolve().parent / ".deploykit-state")
    lock_target: LockTarget = (
        LocalLockTarget(lock_dir=local_lock_dir)
        if local_lock_dir is not None
        else SshLockTarget(ssh=config.ssh)
    )

    try:
        result = execute_local_rollback(
            app_name=config.app.name,
            domain=config.app.domain,
            state_dir=resolved_state_dir,
            lock_target=lock_target,
            apps_root=local_apps_root,
            target_release=to_release,
            healthcheck_path=config.backend.healthcheck_path,
            http_base_url=http_base_url,
            acknowledge_uncertain=acknowledge_uncertain,
        )
    except UncertainOperationError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=UNCERTAIN_STATE_EXIT_CODE) from None
    except LockContentionError as exc:
        typer.echo(f"Lock contention: {exc}", err=True)
        raise typer.Exit(code=LOCK_CONTENTION_EXIT_CODE) from None
    except LockError as exc:
        typer.echo(f"Lock error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    except RollbackUnsafeSchemaError as exc:
        typer.echo(f"Rollback refused (unsafe or unknown schema): {exc}", err=True)
        raise typer.Exit(code=ROLLBACK_UNSAFE_SCHEMA_EXIT_CODE) from None
    except RollbackError as exc:
        typer.echo(f"Rollback failed: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if as_json:
        typer.echo(json.dumps(result.model_dump(mode="json"), indent=2, sort_keys=True))
    else:
        typer.echo(
            f"Rollback succeeded for '{result.app_name}': "
            f"{result.previous_release} -> {result.restored_release} "
            f"(HTTP backend={result.http_backend_release}, "
            f"frontend={result.http_frontend_release})"
        )
