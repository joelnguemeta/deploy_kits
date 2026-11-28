"""Tests for built wheel verification including missing bootstrap playbook (issue #39)."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = REPO_ROOT / "examples" / "deploykit.yml"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify_wheel.py"


def _load_verify_module() -> Any:
    spec = importlib.util.spec_from_file_location("verify_wheel", VERIFY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_wheel(out_dir: Path) -> Path:
    uv_bin = shutil.which("uv")
    assert uv_bin is not None, "uv must be available in PATH"
    subprocess.run(
        [uv_bin, "build", "--wheel", "--offline", "--out-dir", str(out_dir)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    wheels = list(out_dir.glob("*.whl"))
    assert len(wheels) == 1
    return wheels[0]


def test_built_wheel_contains_all_required_ansible_assets(tmp_path: Path) -> None:
    wheel_path = _build_wheel(tmp_path / "dist")
    verify_mod = _load_verify_module()

    assert verify_mod.check_wheel_contains_ansible_assets(wheel_path) == []


def test_verify_wheel_fails_when_bootstrap_playbook_is_missing(tmp_path: Path) -> None:
    wheel_path = _build_wheel(tmp_path / "dist")
    broken_wheel = tmp_path / wheel_path.name
    verify_mod = _load_verify_module()
    verify_mod.strip_member_from_wheel(
        wheel_path,
        broken_wheel,
        "deploykit/ansible/playbooks/bootstrap.yml",
    )

    with pytest.raises(RuntimeError, match="bootstrap.yml"):
        verify_mod.verify_wheel(broken_wheel, EXAMPLE_CONFIG, offline=True)
