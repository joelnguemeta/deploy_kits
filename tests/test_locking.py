"""Tests for application locking across independent CLI processes (issue #25)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from deploykit.config import SshConfig
from deploykit.locking import (
    LOCK_CONTENTION_EXIT_CODE,
    LocalLockTarget,
    LockContentionError,
    LockSpec,
    SshLockTarget,
    acquire_app_lock,
    app_lock_path,
    build_ssh_lock_command,
    lock_specs_for_app_operation,
    lock_specs_for_vps_operation,
    vps_lock_path,
)


def _write_config(tmp_path: Path, app_name: str) -> Path:
    cfg = tmp_path / f"{app_name}.yml"
    domain_label = app_name.replace("_", "-")
    cfg.write_text(
        f"""\
schema_version: 1
app:
  name: {app_name}
  domain: {domain_label}.example.com
ssh:
  host: 203.0.113.10
  port: 2222
  user: deploy
  known_hosts_path: /tmp/deploykit_known_hosts
backend:
  path: backend
  wsgi_module: config.wsgi:application
frontend:
  build_path: frontend/dist
secrets:
  required:
    - DJANGO_SECRET_KEY
""",
        encoding="utf-8",
    )
    return cfg


def _wait_for_file(
    path: Path,
    *,
    proc: subprocess.Popen[str] | None = None,
    timeout: float = 10.0,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        if proc is not None and proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise AssertionError(
                f"Process exited early (rc={proc.returncode}) before creating {path}: "
                f"stdout={out!r} stderr={err!r}"
            )
        time.sleep(0.02)
    raise TimeoutError(f"Timed out waiting for synchronization marker: {path}")


def test_app_lock_path_validates_app_name() -> None:
    assert app_lock_path("app_alpha") == "/run/deploykit/locks/app-app_alpha.lock"
    with pytest.raises(ValueError, match="Invalid application name"):
        app_lock_path("../escape")


def test_build_ssh_lock_command_enforces_strict_host_key_checking() -> None:
    ssh = SshConfig(
        host="203.0.113.10",
        port=2222,
        user="deploy",
        known_hosts_path="/etc/deploykit/known_hosts",
    )
    target = SshLockTarget(ssh=ssh, lock_dir="/run/deploykit/locks")
    cmd = build_ssh_lock_command(
        target,
        [LockSpec(path="/run/deploykit/locks/app-app_alpha.lock", mode="exclusive")],
        '{"operation": "deploy"}',
        wait_timeout=0.0,
    )
    assert cmd[0] == "ssh"
    assert "BatchMode=yes" in cmd
    assert "StrictHostKeyChecking=yes" in cmd
    assert "UserKnownHostsFile=/etc/deploykit/known_hosts" in cmd
    assert "2222" in cmd
    assert "deploy@203.0.113.10" in cmd


def test_two_independent_cli_processes_block_second_before_mutation_and_succeed_after_release(
    tmp_path: Path,
) -> None:
    lock_dir = tmp_path / "locks"
    cfg_alpha = _write_config(tmp_path, "app_alpha")
    cfg_beta = _write_config(tmp_path, "app_beta")

    prepared_marker = tmp_path / "p1_prepared.marker"
    release_gate = tmp_path / "p1_release.gate"
    p1_done = tmp_path / "p1_done.marker"
    p2_mutation = tmp_path / "p2_mutated.marker"
    p3_mutation = tmp_path / "p3_mutated.marker"
    beta_mutation = tmp_path / "beta_mutated.marker"

    # Process 1 simulates a deployment suspended after preparation until release_gate appears.
    p1_script = (
        "import pathlib, time\n"
        f"pathlib.Path({str(prepared_marker)!r}).write_text('prepared\\n')\n"
        f"gate = pathlib.Path({str(release_gate)!r})\n"
        "deadline = time.monotonic() + 15.0\n"
        "while not gate.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "assert gate.exists(), 'gate never released'\n"
        f"pathlib.Path({str(p1_done)!r}).write_text('done\\n')\n"
    )
    proc1 = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(cfg_alpha),
            "--operation",
            "deploy",
            "--local-lock-dir",
            str(lock_dir),
            "--",
            sys.executable,
            "-c",
            p1_script,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        # Synchronize deterministically on Process 1's confirmed preparation step.
        _wait_for_file(prepared_marker, proc=proc1)

        # Process 2: second independent CLI session targeting the same app (app_alpha).
        proc2 = subprocess.run(
            [
                sys.executable,
                "-m",
                "deploykit",
                "lock",
                "--config",
                str(cfg_alpha),
                "--operation",
                "rollback",
                "--local-lock-dir",
                str(lock_dir),
                "--",
                sys.executable,
                "-c",
                f"import pathlib; pathlib.Path({str(p2_mutation)!r}).write_text('mutated\\n')",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc2.returncode == LOCK_CONTENTION_EXIT_CODE
        assert "Lock contention" in proc2.stderr
        assert "operation=deploy" in proc2.stderr
        assert "app=app_alpha" in proc2.stderr
        assert not p2_mutation.exists(), "Second process must be refused before any mutation."

        # Meanwhile, a different app (app_beta) is not blocked by app_alpha's lock.
        proc_beta = subprocess.run(
            [
                sys.executable,
                "-m",
                "deploykit",
                "lock",
                "--config",
                str(cfg_beta),
                "--operation",
                "deploy",
                "--local-lock-dir",
                str(lock_dir),
                "--",
                sys.executable,
                "-c",
                f"import pathlib; pathlib.Path({str(beta_mutation)!r}).write_text('ok\\n')",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_beta.returncode == 0
        assert beta_mutation.exists()

        # Unblock Process 1 and wait for clean completion and lock release.
        release_gate.write_text("go\n", encoding="utf-8")
        stdout1, stderr1 = proc1.communicate(timeout=10)
        assert proc1.returncode == 0, f"proc1 failed: {stdout1} {stderr1}"
        assert p1_done.exists()
    finally:
        if proc1.poll() is None:
            proc1.kill()
            proc1.wait(timeout=5)

    # Process 3: after release, a new independent CLI session for app_alpha succeeds.
    proc3 = subprocess.run(
        [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(cfg_alpha),
            "--operation",
            "deploy",
            "--local-lock-dir",
            str(lock_dir),
            "--",
            sys.executable,
            "-c",
            f"import pathlib; pathlib.Path({str(p3_mutation)!r}).write_text('mutated\\n')",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc3.returncode == 0
    assert p3_mutation.exists()


def test_lock_is_automatically_released_when_holder_process_is_killed(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    target = LocalLockTarget(lock_dir=lock_dir)

    with acquire_app_lock(app_name="app_alpha", target=target, operation="deploy") as session:
        with (
            pytest.raises(LockContentionError),
            acquire_app_lock(app_name="app_alpha", target=target, operation="deploy"),
        ):
            pass

        # Abruptly kill the lock-holder subprocess (simulating crash / dropped SSH).
        os.kill(session._proc.pid, signal.SIGKILL)
        session._proc.wait(timeout=5)
        assert not session.alive

        # Kernel immediately releases flock on process death: new acquisition succeeds.
        with acquire_app_lock(app_name="app_alpha", target=target, operation="rollback") as fresh:
            assert fresh.alive


def test_canonical_lock_order_acquires_vps_before_app() -> None:
    app_specs = lock_specs_for_app_operation("app_alpha", lock_dir="/run/deploykit/locks")
    vps_specs = lock_specs_for_vps_operation(lock_dir="/run/deploykit/locks")

    assert app_specs == [
        LockSpec(path=vps_lock_path(lock_dir="/run/deploykit/locks"), mode="shared"),
        LockSpec(
            path=app_lock_path("app_alpha", lock_dir="/run/deploykit/locks"), mode="exclusive"
        ),
    ]
    assert vps_specs == [
        LockSpec(path=vps_lock_path(lock_dir="/run/deploykit/locks"), mode="exclusive"),
    ]


def test_exclusive_provisioning_blocked_during_deploy_and_waits_cleanly(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    cfg_alpha = _write_config(tmp_path, "app_alpha")

    deploy_ready = tmp_path / "deploy_ready.marker"
    deploy_gate = tmp_path / "deploy_release.gate"
    prov_fail_mut = tmp_path / "prov_fail.marker"
    prov_wait_mut = tmp_path / "prov_wait.marker"

    deploy_script = (
        "import pathlib, time\n"
        f"pathlib.Path({str(deploy_ready)!r}).write_text('ready\\n')\n"
        f"gate = pathlib.Path({str(deploy_gate)!r})\n"
        "deadline = time.monotonic() + 15.0\n"
        "while not gate.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "assert gate.exists()\n"
    )
    deploy_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(cfg_alpha),
            "--operation",
            "deploy",
            "--scope",
            "app",
            "--local-lock-dir",
            str(lock_dir),
            "--",
            sys.executable,
            "-c",
            deploy_script,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        _wait_for_file(deploy_ready, proc=deploy_proc)

        # Exclusive provisioning with fail-fast (wait_timeout=0) must fail cleanly before mutation.
        prov_fail = subprocess.run(
            [
                sys.executable,
                "-m",
                "deploykit",
                "lock",
                "--config",
                str(cfg_alpha),
                "--operation",
                "provision",
                "--scope",
                "vps",
                "--local-lock-dir",
                str(lock_dir),
                "--",
                sys.executable,
                "-c",
                f"import pathlib; pathlib.Path({str(prov_fail_mut)!r}).write_text('nope\\n')",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert prov_fail.returncode == LOCK_CONTENTION_EXIT_CODE
        assert "vps.lock" in prov_fail.stderr
        assert not prov_fail_mut.exists()

        # Exclusive provisioning with wait_timeout waits until deploy releases vps.lock.
        prov_wait = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "deploykit",
                "lock",
                "--config",
                str(cfg_alpha),
                "--operation",
                "provision",
                "--scope",
                "vps",
                "--wait-timeout",
                "10",
                "--local-lock-dir",
                str(lock_dir),
                "--",
                sys.executable,
                "-c",
                f"import pathlib; pathlib.Path({str(prov_wait_mut)!r}).write_text('ok\\n')",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Release deploy so waiting provisioning can proceed.
        deploy_gate.write_text("go\n", encoding="utf-8")
        deploy_proc.communicate(timeout=10)
        assert deploy_proc.returncode == 0

        out_w, err_w = prov_wait.communicate(timeout=10)
        assert prov_wait.returncode == 0, f"prov_wait failed: {out_w} {err_w}"
        assert prov_wait_mut.exists()
    finally:
        if deploy_proc.poll() is None:
            deploy_proc.kill()
            deploy_proc.wait(timeout=5)


def test_app_deploy_blocked_during_exclusive_provisioning_then_succeeds(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    cfg_alpha = _write_config(tmp_path, "app_alpha")

    prov_ready = tmp_path / "prov_ready.marker"
    prov_gate = tmp_path / "prov_release.gate"
    deploy_blocked_mut = tmp_path / "deploy_blocked.marker"
    deploy_after_mut = tmp_path / "deploy_after.marker"

    prov_script = (
        "import pathlib, time\n"
        f"pathlib.Path({str(prov_ready)!r}).write_text('ready\\n')\n"
        f"gate = pathlib.Path({str(prov_gate)!r})\n"
        "deadline = time.monotonic() + 15.0\n"
        "while not gate.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "assert gate.exists()\n"
    )
    prov_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(cfg_alpha),
            "--operation",
            "provision",
            "--scope",
            "vps",
            "--local-lock-dir",
            str(lock_dir),
            "--",
            sys.executable,
            "-c",
            prov_script,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    try:
        _wait_for_file(prov_ready, proc=prov_proc)

        # App deploy arrives while exclusive provisioning holds vps.lock: refused cleanly.
        deploy_fail = subprocess.run(
            [
                sys.executable,
                "-m",
                "deploykit",
                "lock",
                "--config",
                str(cfg_alpha),
                "--operation",
                "deploy",
                "--scope",
                "app",
                "--local-lock-dir",
                str(lock_dir),
                "--",
                sys.executable,
                "-c",
                f"import pathlib; pathlib.Path({str(deploy_blocked_mut)!r}).write_text('nope\\n')",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert deploy_fail.returncode == LOCK_CONTENTION_EXIT_CODE
        assert "operation=provision" in deploy_fail.stderr
        assert not deploy_blocked_mut.exists()

        # Release exclusive provisioning.
        prov_gate.write_text("go\n", encoding="utf-8")
        prov_proc.communicate(timeout=10)
        assert prov_proc.returncode == 0
    finally:
        if prov_proc.poll() is None:
            prov_proc.kill()
            prov_proc.wait(timeout=5)

    # After provisioning finishes, app deploy succeeds.
    deploy_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "deploykit",
            "lock",
            "--config",
            str(cfg_alpha),
            "--operation",
            "deploy",
            "--scope",
            "app",
            "--local-lock-dir",
            str(lock_dir),
            "--",
            sys.executable,
            "-c",
            f"import pathlib; pathlib.Path({str(deploy_after_mut)!r}).write_text('ok\\n')",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert deploy_ok.returncode == 0
    assert deploy_after_mut.exists()
