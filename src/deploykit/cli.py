"""DeployKit command-line interface."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer
import yaml
from pydantic import ValidationError

from deploykit.artifact import ArtifactError, package_release
from deploykit.config import load_config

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
