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
) -> None:
    """Acquire the exclusive per-application lock before running a mutating operation."""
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
        with lock_ctx:
            completed = subprocess.run(command, check=False)
    except LockContentionError as exc:
        typer.echo(f"Lock contention: {exc}", err=True)
        raise typer.Exit(code=LOCK_CONTENTION_EXIT_CODE) from None
    except LockError as exc:
        typer.echo(f"Lock error: {exc}", err=True)
        raise typer.Exit(code=1) from None

    if completed.returncode != 0:
        raise typer.Exit(code=completed.returncode)
