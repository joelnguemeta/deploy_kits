"""Tests verifying bundled Ansible playbooks, roles, and wheel packaging (issue #14)."""

from __future__ import annotations

from pathlib import Path

import yaml

from deploykit.ansible_resources import (
    REQUIRED_ANSIBLE_FILES,
    ansible_root,
    get_playbook,
    verify_bundled_ansible_assets,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ANSIBLE_DIR = REPO_ROOT / "src" / "deploykit" / "ansible"


def test_all_required_bundled_ansible_assets_exist() -> None:
    assert verify_bundled_ansible_assets() == []


def test_bootstrap_playbook_is_discoverable_and_targets_ubuntu_2404() -> None:
    playbook = get_playbook("bootstrap.yml")
    content = yaml.safe_load(playbook.read_text(encoding="utf-8"))

    assert isinstance(content, list)
    assert len(content) == 1
    play = content[0]
    assert play["become"] is True
    assert play["roles"] == [{"role": "base"}]
    assert any("24.04" in str(task) for task in play.get("pre_tasks", []))


def test_missing_playbook_raises_file_not_found() -> None:
    try:
        get_playbook("does_not_exist.yml")
    except FileNotFoundError as exc:
        assert "does_not_exist.yml" in str(exc)
    else:
        raise AssertionError("Expected FileNotFoundError for missing playbook.")


def test_all_ansible_yaml_files_parse_cleanly() -> None:
    yaml_files = sorted(ANSIBLE_DIR.rglob("*.yml"))
    assert yaml_files, "Expected bundled Ansible YAML files"

    for yaml_path in yaml_files:
        parsed = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        assert parsed is not None, f"Empty YAML file: {yaml_path}"


def test_nginx_reject_template_returns_444() -> None:
    template = ansible_root().joinpath("roles", "base", "templates", "nginx_default_reject.conf.j2")
    text = template.read_text(encoding="utf-8")
    assert "default_server" in text
    assert "return 444;" in text


def test_required_ansible_files_include_bootstrap_and_base_templates() -> None:
    assert "playbooks/bootstrap.yml" in REQUIRED_ANSIBLE_FILES
    assert "playbooks/provision.yml" in REQUIRED_ANSIBLE_FILES
    assert "roles/base/templates/nginx_default_reject.conf.j2" in REQUIRED_ANSIBLE_FILES
    assert "roles/app_isolation/tasks/main.yml" in REQUIRED_ANSIBLE_FILES
    assert "roles/postgresql_app/tasks/main.yml" in REQUIRED_ANSIBLE_FILES
    assert "roles/gunicorn_app/templates/deploykit-web.service.j2" in REQUIRED_ANSIBLE_FILES
    assert "roles/nginx_app/templates/deploykit-site.conf.j2" in REQUIRED_ANSIBLE_FILES


def test_provision_playbook_is_discoverable_and_uses_app_isolation() -> None:
    playbook = get_playbook("provision.yml")
    content = yaml.safe_load(playbook.read_text(encoding="utf-8"))

    assert isinstance(content, list)
    assert len(content) == 1
    play = content[0]
    assert play["become"] is True
    role_names = [r["role"] if isinstance(r, dict) else r for r in play["roles"]]
    assert "app_isolation" in role_names
    assert "postgresql_app" in role_names
    assert "gunicorn_app" in role_names
    assert "nginx_app" in role_names


def test_nginx_app_template_configures_spa_and_django_routes() -> None:
    template = ansible_root().joinpath("roles", "nginx_app", "templates", "deploykit-site.conf.j2")
    text = template.read_text(encoding="utf-8")
    assert "location /static/" in text
    assert "location /media/" in text
    assert "location /api/" in text
    assert "location /admin/" in text
    assert "location /assets/" in text
    assert "try_files $uri /index.html;" in text
    assert "no-store" in text


def test_prepare_release_playbook_is_discoverable_and_uses_release_prepare() -> None:
    playbook = get_playbook("prepare_release.yml")
    content = yaml.safe_load(playbook.read_text(encoding="utf-8"))

    assert isinstance(content, list)
    assert len(content) == 1
    play = content[0]
    assert play["become"] is True
    role_names = [r["role"] if isinstance(r, dict) else r for r in play["roles"]]
    assert role_names == ["release_prepare", "release_venv", "release_static", "release_migrate"]


def test_activate_release_playbook_only_activates_release() -> None:
    playbook = get_playbook("activate_release.yml")
    content = yaml.safe_load(playbook.read_text(encoding="utf-8"))

    assert len(content) == 1
    play = content[0]
    assert play["become"] is True
    role_names = [r["role"] if isinstance(r, dict) else r for r in play["roles"]]
    assert role_names == ["release_activate", "release_verify"]


def test_release_activate_switches_symlink_atomically_and_restarts_only_app_service() -> None:
    tasks = ansible_root().joinpath("roles", "release_activate", "tasks", "main.yml")
    text = tasks.read_text(encoding="utf-8")
    assert "- mv\n          - -T" in text
    assert 'name: "{{ release_activate_service }}"' in text
    assert "previous_target" in text
