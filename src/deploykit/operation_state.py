"""Track confirmed deployment steps and detect uncertain SSH interruptions (issue #27)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

UNCERTAIN_STATE_EXIT_CODE = 74

OperationStatus = Literal["running", "succeeded", "failed", "uncertain"]

SSH_INTERRUPTION_MARKERS: tuple[str, ...] = (
    "connection reset",
    "broken pipe",
    "connection closed",
    "connection timed out",
    "client_loop: send disconnect",
    "ssh_exchange_identification",
    "unreachable",
)


class UncertainOperationError(RuntimeError):
    """Raised when retrying while the previous operation ended in an uncertain state."""

    def __init__(self, message: str, *, record: OperationRecord) -> None:
        super().__init__(message)
        self.record = record


class OperationRecord(BaseModel):
    """Persisted journal of the last mutating operation for an application."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    app_name: str
    domain: str
    operation: str
    release_id: str | None = None
    status: OperationStatus
    last_confirmed_step: str | None = None
    current_step: str | None = None
    started_at: datetime
    updated_at: datetime
    error: str | None = None


def detect_ssh_interruption(
    *,
    exit_code: int,
    stderr: str = "",
    lock_alive: bool = True,
) -> bool:
    """Return True when a command exit indicates an SSH drop or lost remote session."""
    if not lock_alive:
        return True
    if exit_code == 255 or exit_code < 0:
        return True
    lowered = stderr.lower()
    return any(marker in lowered for marker in SSH_INTERRUPTION_MARKERS)


def format_recovery_checks(record: OperationRecord) -> str:
    """Return actionable remote verification steps before resuming after an uncertain run."""
    app = record.app_name
    domain = record.domain
    confirmed = record.last_confirmed_step or "none"
    interrupted = record.current_step or "unknown"
    return (
        f"Previous operation '{record.operation}' for '{app}' ended in an UNCERTAIN state.\n"
        f"  Last confirmed step : {confirmed}\n"
        f"  Interrupted step    : {interrupted}\n"
        "Verify remote VPS state before resuming:\n"
        f"  1. Active symlink : readlink -f /opt/apps/{app}/current\n"
        f"  2. Activation log : cat /opt/apps/{app}/shared/state/activation.json\n"
        f"  3. Migration state: cat /opt/apps/{app}/shared/state/last-migrations.json\n"
        f"  4. Web service    : systemctl status deploykit-{app}-web.service\n"
        f"  5. Served versions: curl -fsS -H 'Host: {domain}' http://127.0.0.1/healthz/\n"
        f"                      curl -fsS -H 'Host: {domain}' http://127.0.0.1/deploykit-release.json\n"
        "Once remote state is confirmed, re-run with --acknowledge-uncertain."
    )


class OperationTracker:
    """Persist confirmed step progress and guard retries after uncertain interruptions."""

    def __init__(
        self,
        *,
        state_dir: Path,
        app_name: str,
        domain: str,
        operation: str,
        release_id: str | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.state_file = state_dir / f"{app_name}-last-operation.json"
        self.app_name = app_name
        self.domain = domain
        self.operation = operation
        self.release_id = release_id
        self._record: OperationRecord | None = None

    def load_previous(self) -> OperationRecord | None:
        """Load the previously recorded operation state if present."""
        if not self.state_file.is_file():
            return None
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        return OperationRecord.model_validate(raw)

    def check_previous_state(self, *, acknowledge_uncertain: bool = False) -> None:
        """Refuse to start a new mutation if the last run is uncertain and unacknowledged."""
        previous = self.load_previous()
        if previous is not None and previous.status == "uncertain" and not acknowledge_uncertain:
            raise UncertainOperationError(format_recovery_checks(previous), record=previous)

    def _save(self, record: OperationRecord) -> OperationRecord:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_file.with_suffix(".json.tmp")
        payload = json.dumps(record.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, self.state_file)
        self._record = record
        return record

    def start(self) -> OperationRecord:
        """Record the start of a mutating operation."""
        now = datetime.now(UTC)
        return self._save(
            OperationRecord(
                app_name=self.app_name,
                domain=self.domain,
                operation=self.operation,
                release_id=self.release_id,
                status="running",
                started_at=now,
                updated_at=now,
            )
        )

    def _require_record(self) -> OperationRecord:
        if self._record is None:
            return self.start()
        return self._record

    def begin_step(self, step_name: str) -> OperationRecord:
        """Mark a step as currently executing (not yet confirmed)."""
        current = self._require_record()
        return self._save(
            current.model_copy(update={"current_step": step_name, "updated_at": datetime.now(UTC)})
        )

    def confirm_step(self, step_name: str) -> OperationRecord:
        """Record a step as confirmed completed."""
        current = self._require_record()
        return self._save(
            current.model_copy(
                update={
                    "last_confirmed_step": step_name,
                    "current_step": None,
                    "updated_at": datetime.now(UTC),
                }
            )
        )

    def mark_succeeded(self) -> OperationRecord:
        """Mark the operation as cleanly succeeded."""
        current = self._require_record()
        return self._save(
            current.model_copy(
                update={
                    "status": "succeeded",
                    "current_step": None,
                    "error": None,
                    "updated_at": datetime.now(UTC),
                }
            )
        )

    def mark_failed(self, error: str) -> OperationRecord:
        """Mark the operation as cleanly failed (connection intact, state known)."""
        current = self._require_record()
        return self._save(
            current.model_copy(
                update={
                    "status": "failed",
                    "error": error,
                    "updated_at": datetime.now(UTC),
                }
            )
        )

    def mark_uncertain(self, error: str) -> OperationRecord:
        """Mark the operation as interrupted in an uncertain remote state."""
        current = self._require_record()
        return self._save(
            current.model_copy(
                update={
                    "status": "uncertain",
                    "error": error,
                    "updated_at": datetime.now(UTC),
                }
            )
        )
