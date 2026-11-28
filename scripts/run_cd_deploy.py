"""Verify a downloaded release archive and run locked Ansible delivery (issue #42)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from deploykit.ansible_resources import ansible_root, get_playbook
from deploykit.artifact import ArtifactError, verify_archive

CommandRunner = Callable[[list[str], dict[str, str]], int]


def _default_runner(cmd: list[str], env: dict[str, str]) -> int:
    proc = subprocess.run(cmd, env=env, check=False)
    return proc.returncode


def deploy_verified_archive(
    *,
    config_path: Path,
    archive_path: Path,
    expected_sha256: str,
    app_name: str,
    app_domain: str,
    release_id: str,
    ssh_host: str,
    ssh_port: int,
    ssh_user: str,
    ssh_key_path: Path,
    known_hosts_path: Path,
    allow_migrations: bool = False,
    healthcheck_path: str = "/healthz/",
    runner: CommandRunner = _default_runner,
) -> int:
    """Verify exact archive bytes/digest/manifest, then run prepare + activate under app lock."""
    validated = verify_archive(
        archive_path,
        expected_sha256,
        expected_app_name=app_name,
        expected_release_id=release_id,
    )

    prepare_pb = str(get_playbook("prepare_release.yml"))
    activate_pb = str(get_playbook("activate_release.yml"))
    roles_dir = str(ansible_root().joinpath("roles"))

    extra_vars = {
        "app_name": validated.manifest.app_name,
        "app_domain": app_domain,
        "release_id": validated.manifest.release_id,
        "archive_src": str(archive_path.resolve()),
        "archive_sha256": validated.sha256,
        "allow_migrations": allow_migrations,
        "app_healthcheck_path": healthcheck_path,
    }
    extra_vars_json = json.dumps(extra_vars)

    with tempfile.TemporaryDirectory(prefix="deploykit-cd-") as tmpdir:
        inventory_path = Path(tmpdir) / "inventory.ini"
        inventory_path.write_text(
            f"[target]\n{ssh_host} ansible_port={ssh_port} ansible_user={ssh_user} "
            f"ansible_ssh_private_key_file={ssh_key_path}\n",
            encoding="utf-8",
        )

        env = os.environ.copy()
        env["ANSIBLE_ROLES_PATH"] = roles_dir
        env["ANSIBLE_HOST_KEY_CHECKING"] = "True"
        env["ANSIBLE_SSH_ARGS"] = (
            f"-i {ssh_key_path} "
            "-o BatchMode=yes "
            "-o IdentitiesOnly=yes "
            "-o StrictHostKeyChecking=yes "
            f"-o UserKnownHostsFile={known_hosts_path} "
            "-o ConnectTimeout=10"
        )

        cmd = [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(config_path),
            "--operation",
            "deploy",
            "--scope",
            "app",
            "--release-id",
            validated.manifest.release_id,
            "--step",
            "prepare_and_activate",
            "--",
            "ansible-playbook",
            "-i",
            str(inventory_path),
            prepare_pb,
            activate_pb,
            "-e",
            extra_vars_json,
        ]
        return runner(cmd, env)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify downloaded release archive and execute locked CD deployment."
    )
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--app", required=True)
    parser.add_argument("--domain", required=True)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--user", required=True)
    parser.add_argument("--ssh-key", type=Path, required=True)
    parser.add_argument("--known-hosts", type=Path, required=True)
    parser.add_argument("--allow-migrations", action="store_true")
    parser.add_argument("--healthcheck-path", default="/healthz/")
    args = parser.parse_args(argv)

    try:
        return deploy_verified_archive(
            config_path=args.config,
            archive_path=args.archive,
            expected_sha256=args.sha256,
            app_name=args.app,
            app_domain=args.domain,
            release_id=args.release_id,
            ssh_host=args.host,
            ssh_port=args.port,
            ssh_user=args.user,
            ssh_key_path=args.ssh_key,
            known_hosts_path=args.known_hosts,
            allow_migrations=args.allow_migrations,
            healthcheck_path=args.healthcheck_path,
        )
    except ArtifactError as exc:
        print(f"Refusing deployment of unverified archive: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
