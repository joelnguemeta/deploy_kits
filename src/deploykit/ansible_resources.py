"""Access bundled Ansible playbooks, roles, and configuration via importlib.resources."""

from __future__ import annotations

from importlib import resources
from importlib.resources.abc import Traversable

REQUIRED_ANSIBLE_FILES: tuple[str, ...] = (
    "ansible.cfg",
    "requirements.yml",
    "playbooks/bootstrap.yml",
    "playbooks/provision.yml",
    "playbooks/prepare_release.yml",
    "playbooks/activate_release.yml",
    "roles/base/defaults/main.yml",
    "roles/base/handlers/main.yml",
    "roles/base/meta/main.yml",
    "roles/base/tasks/main.yml",
    "roles/base/templates/nginx_default_reject.conf.j2",
    "roles/app_isolation/defaults/main.yml",
    "roles/app_isolation/meta/main.yml",
    "roles/app_isolation/tasks/main.yml",
    "roles/postgresql_app/defaults/main.yml",
    "roles/postgresql_app/meta/main.yml",
    "roles/postgresql_app/tasks/main.yml",
    "roles/gunicorn_app/defaults/main.yml",
    "roles/gunicorn_app/handlers/main.yml",
    "roles/gunicorn_app/meta/main.yml",
    "roles/gunicorn_app/tasks/main.yml",
    "roles/gunicorn_app/templates/deploykit-web.service.j2",
    "roles/nginx_app/defaults/main.yml",
    "roles/nginx_app/handlers/main.yml",
    "roles/nginx_app/meta/main.yml",
    "roles/nginx_app/tasks/main.yml",
    "roles/nginx_app/templates/deploykit-site.conf.j2",
    "roles/release_prepare/defaults/main.yml",
    "roles/release_prepare/files/verify_and_extract.py",
    "roles/release_prepare/meta/main.yml",
    "roles/release_prepare/tasks/main.yml",
    "roles/release_venv/defaults/main.yml",
    "roles/release_venv/meta/main.yml",
    "roles/release_venv/tasks/main.yml",
    "roles/release_static/defaults/main.yml",
    "roles/release_static/meta/main.yml",
    "roles/release_static/tasks/main.yml",
    "roles/release_migrate/defaults/main.yml",
    "roles/release_migrate/meta/main.yml",
    "roles/release_migrate/tasks/main.yml",
    "roles/release_activate/defaults/main.yml",
    "roles/release_activate/meta/main.yml",
    "roles/release_activate/tasks/main.yml",
    "roles/release_verify/defaults/main.yml",
    "roles/release_verify/meta/main.yml",
    "roles/release_verify/tasks/main.yml",
)


def ansible_root() -> Traversable:
    """Return the root traversable for bundled Ansible assets."""
    return resources.files("deploykit").joinpath("ansible")


def get_playbook(name: str) -> Traversable:
    """Return a bundled playbook traversable and raise FileNotFoundError if missing."""
    playbook = ansible_root().joinpath("playbooks", name)
    if not playbook.is_file():
        raise FileNotFoundError(f"Bundled Ansible playbook not found: playbooks/{name}")
    return playbook


def verify_bundled_ansible_assets() -> list[str]:
    """Return relative paths of any missing required bundled Ansible files."""
    root = ansible_root()
    missing: list[str] = []
    for rel_path in REQUIRED_ANSIBLE_FILES:
        candidate = root
        for part in rel_path.split("/"):
            candidate = candidate.joinpath(part)
        if not candidate.is_file():
            missing.append(rel_path)
    return missing
