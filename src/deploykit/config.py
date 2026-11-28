"""Pydantic v2 schema and loader for ``deploykit.yml`` (issue #9)."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

APP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,29}$")
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
ENV_VAR_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
WSGI_MODULE_RE = re.compile(
    r"^[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*:[a-zA-Z_][a-zA-Z0-9_]*$"
)
PYTHON_MODULE_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*$")
SHELL_UNSAFE_CHARS = frozenset(";|&$`'\"\\\n\r\t")


def _validate_safe_token(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_label} must not be empty.")
    if any(ch.isspace() or ch in SHELL_UNSAFE_CHARS for ch in cleaned):
        raise ValueError(f"{field_label} contains disallowed whitespace or shell characters.")
    return cleaned


def _validate_relative_source_path(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError(f"{field_label} must be a non-empty path.")
    if "\\" in cleaned:
        raise ValueError(f"{field_label} must use POSIX '/' path separators.")
    if cleaned.startswith("/"):
        raise ValueError(f"{field_label} must be a relative path, not an absolute path.")
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"{field_label} must not traverse parent directories ('..').")
    return cleaned


def _validate_remote_posix_path(value: str, field_label: str) -> str:
    cleaned = value.strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError(f"{field_label} must be a non-empty POSIX path.")
    if not cleaned.startswith("/"):
        raise ValueError(f"{field_label} must be an absolute POSIX path starting with '/'.")
    if any(ch in SHELL_UNSAFE_CHARS for ch in cleaned) or ".." in PurePosixPath(cleaned).parts:
        raise ValueError(f"{field_label} contains disallowed characters or parent traversal.")
    return cleaned


class StrictConfigModel(BaseModel):
    """Base model forbidding unknown keys and keeping configuration immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class AppConfig(StrictConfigModel):
    """Application identity and public domain."""

    name: str = Field(
        description="Unique application identifier used for Linux user, DB, systemd, and paths.",
    )
    domain: str = Field(
        description="Primary domain served by Nginx for this application.",
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not APP_NAME_RE.match(value):
            raise ValueError(
                "app.name must match ^[a-z][a-z0-9_]{1,29}$ "
                "(lowercase letters, digits, underscores; starting with a letter)."
            )
        return value

    @field_validator("domain")
    @classmethod
    def validate_domain(cls, value: str) -> str:
        lowered = value.lower()
        if not DOMAIN_RE.match(lowered):
            raise ValueError(f"Invalid domain name: {value!r}")
        return lowered


class SshConfig(StrictConfigModel):
    """Remote SSH target configuration."""

    host: str = Field(min_length=1, description="VPS hostname or IP address.")
    port: int = Field(default=22, ge=1, le=65535, description="SSH TCP port.")
    user: str = Field(min_length=1, description="SSH username used by DeployKit.")
    known_hosts_path: str | None = Field(
        default=None,
        description="Optional path to a known_hosts file used to verify the VPS host key.",
    )

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        return _validate_safe_token(value, "ssh.host")

    @field_validator("user")
    @classmethod
    def validate_user(cls, value: str) -> str:
        return _validate_safe_token(value, "ssh.user")

    @field_validator("known_hosts_path")
    @classmethod
    def validate_known_hosts_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value or "\x00" in value or any(ch in SHELL_UNSAFE_CHARS for ch in value):
            raise ValueError("ssh.known_hosts_path contains disallowed characters.")
        return value


class BackendConfig(StrictConfigModel):
    """Django backend source path and WSGI execution settings."""

    path: str = Field(description="Relative path to the Django backend directory.")
    wsgi_module: str = Field(
        description=(
            "WSGI callable in 'module.path:application' format (e.g. config.wsgi:application)."
        ),
    )
    settings_module: str | None = Field(
        default=None,
        description="Optional Django settings module (e.g. config.settings.prod).",
    )
    python_version: Literal["3.11", "3.12", "3.13"] = Field(
        default="3.12",
        description="Target Python version for the release virtualenv on the VPS.",
    )
    healthcheck_path: str = Field(
        default="/healthz/",
        description="HTTP path checked on the backend after activation.",
    )
    workers: int = Field(default=2, ge=1, le=32, description="Gunicorn worker count.")

    @field_validator("path")
    @classmethod
    def validate_path(cls, value: str) -> str:
        return _validate_relative_source_path(value, "backend.path")

    @field_validator("wsgi_module")
    @classmethod
    def validate_wsgi_module(cls, value: str) -> str:
        if not WSGI_MODULE_RE.match(value):
            raise ValueError("backend.wsgi_module must be in 'module.path:application' format.")
        return value

    @field_validator("settings_module")
    @classmethod
    def validate_settings_module(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not PYTHON_MODULE_RE.match(value):
            raise ValueError(f"Invalid Django settings module: {value!r}")
        return value

    @field_validator("healthcheck_path")
    @classmethod
    def validate_healthcheck_path(cls, value: str) -> str:
        if not value.startswith("/") or ".." in value or any(ch.isspace() for ch in value):
            raise ValueError(
                "backend.healthcheck_path must start with '/' and contain no spaces or '..'."
            )
        return value


class FrontendConfig(StrictConfigModel):
    """Compiled React frontend build directory."""

    build_path: str = Field(
        description="Relative path to the pre-built React output directory (e.g. frontend/dist).",
    )

    @field_validator("build_path")
    @classmethod
    def validate_build_path(cls, value: str) -> str:
        return _validate_relative_source_path(value, "frontend.build_path")


class SecretsConfig(StrictConfigModel):
    """Non-secret references describing where runtime secrets live and which keys are required."""

    env_file: str | None = Field(
        default=None,
        description=(
            "Optional absolute path to the remote .env file on the VPS "
            "(defaults to /opt/apps/<app>/shared/.env)."
        ),
    )
    required: tuple[str, ...] = Field(
        min_length=1,
        description="Environment variable names expected to be provided outside deploykit.yml.",
    )

    @field_validator("env_file")
    @classmethod
    def validate_env_file(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_remote_posix_path(value, "secrets.env_file")

    @field_validator("required")
    @classmethod
    def validate_required_keys(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        seen: set[str] = set()
        for name in values:
            if "=" in name:
                raise ValueError(
                    "secrets.required must list variable names only, "
                    "never inline 'KEY=value' secrets."
                )
            if not ENV_VAR_NAME_RE.match(name):
                raise ValueError(
                    f"Invalid secret variable name {name!r}: "
                    "expected uppercase identifier (e.g. DJANGO_SECRET_KEY)."
                )
            if name in seen:
                raise ValueError(f"Duplicate secret reference: {name!r}")
            seen.add(name)
        return values


class DeployKitConfig(StrictConfigModel):
    """Root configuration model for ``deploykit.yml``."""

    schema_version: Literal[1] = 1
    app: AppConfig
    ssh: SshConfig
    backend: BackendConfig
    frontend: FrontendConfig
    secrets: SecretsConfig

    @model_validator(mode="after")
    def ensure_distinct_source_paths(self) -> DeployKitConfig:
        backend_norm = PurePosixPath(self.backend.path)
        frontend_norm = PurePosixPath(self.frontend.build_path)
        if backend_norm == frontend_norm:
            raise ValueError("backend.path and frontend.build_path must not be identical.")
        return self

    @property
    def resolved_remote_env_file(self) -> str:
        if self.secrets.env_file is not None:
            return self.secrets.env_file
        return f"/opt/apps/{self.app.name}/shared/.env"


def load_config(path: Path | str) -> DeployKitConfig:
    """Load and validate a ``deploykit.yml`` file offline."""
    config_path = Path(path)
    raw_text = config_path.read_text(encoding="utf-8")
    data: Any = yaml.safe_load(raw_text)
    if not isinstance(data, dict):
        raise TypeError("deploykit.yml must contain a YAML mapping at the root.")
    return DeployKitConfig.model_validate(data)
