"""Configure an isolated SSH identity and strict known_hosts file for CD jobs (issue #41)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def validate_known_hosts(content: str, *, expected_host: str, port: int = 22) -> str:
    """Validate that known_hosts contains at least one concrete entry for expected_host."""
    lines = [
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if not lines:
        raise ValueError("DEPLOY_SSH_KNOWN_HOSTS is empty; refusing unverified SSH connection.")

    expected_tokens = {expected_host}
    if port != 22:
        expected_tokens.add(f"[{expected_host}]:{port}")

    matched = False
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            raise ValueError(f"Malformed known_hosts entry: {line!r}")
        hosts_field = parts[0]
        if "*" in hosts_field or "?" in hosts_field:
            raise ValueError(f"Wildcard host pattern is forbidden in known_hosts: {hosts_field!r}")
        host_entries = {h.strip() for h in hosts_field.split(",")}
        if host_entries & expected_tokens:
            matched = True

    if not matched:
        raise ValueError(
            f"No known_hosts entry matches expected host '{expected_host}' (port {port}); "
            "refusing to connect before any mutation."
        )
    return "\n".join(lines) + "\n"


def build_ansible_ssh_args(*, key_path: Path, known_hosts_path: Path) -> str:
    """Return strict SSH arguments shared by Ansible and CLI invocations."""
    return (
        f"-i {key_path} "
        "-o BatchMode=yes "
        "-o IdentitiesOnly=yes "
        "-o StrictHostKeyChecking=yes "
        f"-o UserKnownHostsFile={known_hosts_path} "
        "-o ConnectTimeout=10"
    )


def write_ssh_files(
    *,
    ssh_dir: Path,
    private_key: str,
    known_hosts: str,
    host: str,
    port: int,
    user: str,
) -> tuple[Path, Path, Path]:
    """Write restricted SSH key, known_hosts, and ssh_config files."""
    if not private_key.strip():
        raise ValueError("DEPLOY_SSH_PRIVATE_KEY is empty.")
    validated_hosts = validate_known_hosts(known_hosts, expected_host=host, port=port)

    ssh_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ssh_dir, 0o700)

    key_path = ssh_dir / "deploykit_id"
    known_hosts_path = ssh_dir / "deploykit_known_hosts"
    config_path = ssh_dir / "config"

    key_path.write_text(private_key.rstrip("\n") + "\n", encoding="utf-8")
    os.chmod(key_path, 0o600)

    known_hosts_path.write_text(validated_hosts, encoding="utf-8")
    os.chmod(known_hosts_path, 0o644)

    config_content = (
        f"Host {host}\n"
        f"  HostName {host}\n"
        f"  Port {port}\n"
        f"  User {user}\n"
        f"  IdentityFile {key_path}\n"
        "  IdentitiesOnly yes\n"
        "  BatchMode yes\n"
        "  StrictHostKeyChecking yes\n"
        f"  UserKnownHostsFile {known_hosts_path}\n"
        "  ConnectTimeout 10\n"
    )
    config_path.write_text(config_content, encoding="utf-8")
    os.chmod(config_path, 0o600)
    return key_path, known_hosts_path, config_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prepare restricted SSH key and strict known_hosts for CD deployment."
    )
    parser.add_argument("--ssh-dir", type=Path, required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--user", required=True)
    parser.add_argument("--github-env", type=Path, default=None)
    args = parser.parse_args(argv)

    private_key = os.environ.get("DEPLOY_SSH_PRIVATE_KEY", "")
    known_hosts = os.environ.get("DEPLOY_SSH_KNOWN_HOSTS", "")

    try:
        key_path, known_hosts_path, _ = write_ssh_files(
            ssh_dir=args.ssh_dir,
            private_key=private_key,
            known_hosts=known_hosts,
            host=args.host,
            port=args.port,
            user=args.user,
        )
    except ValueError as exc:
        print(f"SSH identity setup failed: {exc}", file=sys.stderr)
        return 1

    ansible_args = build_ansible_ssh_args(key_path=key_path, known_hosts_path=known_hosts_path)
    if args.github_env is not None:
        with args.github_env.open("a", encoding="utf-8") as fh:
            fh.write(f"DEPLOYKIT_SSH_KEY_PATH={key_path}\n")
            fh.write(f"DEPLOYKIT_KNOWN_HOSTS_PATH={known_hosts_path}\n")
            fh.write(f"ANSIBLE_SSH_ARGS={ansible_args}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
