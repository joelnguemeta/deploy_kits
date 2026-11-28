"""Verify a built DeployKit wheel in a clean virtualenv outside the repository (issue #39)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from deploykit.ansible_resources import REQUIRED_ANSIBLE_FILES


def _find_venv_binary(venv_dir: Path, name: str) -> Path:
    unix_bin = venv_dir / "bin" / name
    if unix_bin.is_file():
        return unix_bin
    win_bin = venv_dir / "Scripts" / f"{name}.exe"
    if win_bin.is_file():
        return win_bin
    raise FileNotFoundError(f"Executable {name!r} not found in virtual environment {venv_dir}")


def check_wheel_contains_ansible_assets(wheel_path: Path) -> list[str]:
    """Return missing required Ansible asset paths inside ``wheel_path``."""
    with zipfile.ZipFile(wheel_path, "r") as zf:
        members = set(zf.namelist())
    return [
        rel_path
        for rel_path in REQUIRED_ANSIBLE_FILES
        if f"deploykit/ansible/{rel_path}" not in members
    ]


def verify_wheel(
    wheel_path: Path,
    example_config: Path,
    *,
    offline: bool = False,
) -> None:
    """Install ``wheel_path`` in a fresh venv outside the repo and check CLI + Ansible assets."""
    resolved_wheel = wheel_path.resolve()
    resolved_example = example_config.resolve()
    if not resolved_wheel.is_file():
        raise FileNotFoundError(f"Wheel file not found: {resolved_wheel}")
    if not resolved_example.is_file():
        raise FileNotFoundError(f"Example configuration not found: {resolved_example}")

    missing_in_zip = check_wheel_contains_ansible_assets(resolved_wheel)
    if missing_in_zip:
        raise RuntimeError(f"Missing bundled Ansible assets in wheel archive: {missing_in_zip}")

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise RuntimeError("uv executable is required to verify the wheel.")

    with tempfile.TemporaryDirectory(prefix="deploykit-wheel-verify-") as tmp:
        tmp_root = Path(tmp)
        venv_dir = tmp_root / "venv"
        run_cwd = tmp_root / "outside"
        run_cwd.mkdir()

        subprocess.run(
            [uv_bin, "venv", "--python", sys.executable, str(venv_dir)],
            cwd=run_cwd,
            check=True,
        )

        install_cmd = [uv_bin, "pip", "install", "--python", str(venv_dir)]
        if offline:
            install_cmd.append("--offline")
        install_cmd.append(str(resolved_wheel))
        subprocess.run(install_cmd, cwd=run_cwd, check=True)

        cli_bin = _find_venv_binary(venv_dir, "deploykit")
        cli_result = subprocess.run(
            [str(cli_bin), "validate", str(resolved_example)],
            cwd=run_cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if cli_result.returncode != 0:
            raise RuntimeError(
                "Installed `deploykit validate` failed outside checkout:\n"
                f"{cli_result.stdout}\n{cli_result.stderr}"
            )

        python_bin = _find_venv_binary(venv_dir, "python")
        check_code = (
            "from deploykit.ansible_resources import get_playbook, verify_bundled_ansible_assets\n"
            "missing = verify_bundled_ansible_assets()\n"
            "if missing:\n"
            "    raise SystemExit(f'Missing bundled Ansible assets: {missing}')\n"
            "pb = get_playbook('bootstrap.yml')\n"
            "assert pb.is_file(), 'bootstrap.yml is not a file'\n"
            "print('Verified bundled Ansible assets:', pb)\n"
        )
        assets_result = subprocess.run(
            [str(python_bin), "-I", "-c", check_code],
            cwd=run_cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        if assets_result.returncode != 0:
            raise RuntimeError(
                "Bundled Ansible resource check failed in installed wheel:\n"
                f"{assets_result.stdout}\n{assets_result.stderr}"
            )


def strip_member_from_wheel(src_wheel: Path, dst_wheel: Path, excluded_member: str) -> None:
    """Create a copy of ``src_wheel`` without ``excluded_member`` (for negative verification)."""
    removed = False
    with (
        zipfile.ZipFile(src_wheel, "r") as zin,
        zipfile.ZipFile(dst_wheel, "w", compression=zipfile.ZIP_DEFLATED) as zout,
    ):
        for item in zin.infolist():
            if item.filename == excluded_member:
                removed = True
                continue
            zout.writestr(item, zin.read(item.filename))
    if not removed:
        raise ValueError(f"Expected member {excluded_member!r} not found in {src_wheel}")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    offline = False
    verify_negative = False
    if "--offline" in args:
        offline = True
        args.remove("--offline")
    if "--check-missing-bootstrap" in args:
        verify_negative = True
        args.remove("--check-missing-bootstrap")

    if len(args) != 2:
        print(
            "Usage: verify_wheel.py [--offline] [--check-missing-bootstrap] "
            "<wheel-path> <example-config-path>",
            file=sys.stderr,
        )
        return 2

    wheel_path = Path(args[0])
    example_config = Path(args[1])

    try:
        verify_wheel(wheel_path, example_config, offline=offline)
    except Exception as exc:
        print(f"Wheel verification failed: {exc}", file=sys.stderr)
        return 1

    if verify_negative:
        with tempfile.TemporaryDirectory(prefix="deploykit-wheel-neg-") as tmp:
            broken_wheel = Path(tmp) / wheel_path.name
            strip_member_from_wheel(
                wheel_path,
                broken_wheel,
                "deploykit/ansible/playbooks/bootstrap.yml",
            )
            try:
                verify_wheel(broken_wheel, example_config, offline=offline)
            except RuntimeError as exc:
                if "bootstrap.yml" not in str(exc):
                    print(
                        f"Negative wheel check failed with unexpected error: {exc}",
                        file=sys.stderr,
                    )
                    return 1
            else:
                print(
                    "Negative wheel check unexpectedly passed without bootstrap.yml.",
                    file=sys.stderr,
                )
                return 1

    print(f"Wheel verification passed: {wheel_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
