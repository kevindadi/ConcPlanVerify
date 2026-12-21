"""Append-only JSONL run ledger and atomic ``state.json`` checkpointing for FSM workflows."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class WorkflowState(str, Enum):
    """Canonical FSM states shared across Track A (Code-First) and Track B (Plan-First)."""

    INIT = "INIT"
    # Track B (Plan-First)
    INTENT_SYNTHESIS = "INTENT_SYNTHESIS"
    MODEL_VERIFY = "MODEL_VERIFY"
    MODEL_REPAIR = "MODEL_REPAIR"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    CODEGEN = "CODEGEN"
    HOLE_FILL = "HOLE_FILL"
    CODE_VERIFY = "CODE_VERIFY"
    CODE_REPAIR = "CODE_REPAIR"
    # Track A (Code-First)
    ANALYZE_CRATE = "ANALYZE_CRATE"
    TRIAGE = "TRIAGE"
    PATCH = "PATCH"
    # Terminal states
    VERIFIED = "VERIFIED"
    ESCALATED = "ESCALATED"
    FAILED = "FAILED"
    HALTED_UNKNOWN = "HALTED_UNKNOWN"


@dataclass
class LedgerEntry:
    """One append-only transition record written to ``run_ledger.jsonl``."""

    step_id: int
    timestamp: str
    state: str
    input_hash: str
    verdict: str
    diagnosis_category: str
    next_action: str
    wall_ms: int
    tokens: int | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "timestamp": self.timestamp,
            "state": self.state,
            "input_hash": self.input_hash,
            "verdict": self.verdict,
            "diagnosis_category": self.diagnosis_category,
            "next_action": self.next_action,
            "wall_ms": self.wall_ms,
            "tokens": self.tokens,
            "detail": copy.deepcopy(self.detail),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LedgerEntry":
        return cls(
            step_id=int(data.get("step_id") or 0),
            timestamp=str(data.get("timestamp") or ""),
            state=str(data.get("state") or WorkflowState.INIT.value),
            input_hash=str(data.get("input_hash") or ""),
            verdict=str(data.get("verdict") or ""),
            diagnosis_category=str(data.get("diagnosis_category") or "none"),
            next_action=str(data.get("next_action") or "none"),
            wall_ms=int(data.get("wall_ms") or 0),
            tokens=int(data["tokens"]) if data.get("tokens") is not None else None,
            detail=dict(data.get("detail") or {}) if isinstance(data.get("detail"), dict) else {},
        )


@dataclass
class Checkpoint:
    """Atomic ``state.json`` snapshot enabling crash-safe ``resume(run_dir)``."""

    run_id: str
    track: str  # "code_first" | "plan_first"
    state: str = WorkflowState.INIT.value
    step_id: int = 0
    updated_at: str = field(default_factory=_utc_now)
    artifacts: dict[str, Any] = field(default_factory=dict)
    visited_hashes: list[str] = field(default_factory=list)
    best_score: list[int] | None = None
    best_snapshot: dict[str, Any] | None = None
    attempts: dict[str, int] = field(default_factory=dict)
    total_wall_ms: int = 0
    total_tokens: int = 0
    config: dict[str, Any] = field(default_factory=dict)
    last_diagnosis: dict[str, Any] | None = None
    schema: str = "concplan-workflow-state/1"

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "run_id": self.run_id,
            "track": self.track,
            "state": self.state,
            "step_id": self.step_id,
            "updated_at": self.updated_at,
            "artifacts": copy.deepcopy(self.artifacts),
            "visited_hashes": list(self.visited_hashes),
            "best_score": list(self.best_score) if self.best_score is not None else None,
            "best_snapshot": copy.deepcopy(self.best_snapshot) if self.best_snapshot is not None else None,
            "attempts": dict(self.attempts),
            "total_wall_ms": self.total_wall_ms,
            "total_tokens": self.total_tokens,
            "config": copy.deepcopy(self.config),
            "last_diagnosis": copy.deepcopy(self.last_diagnosis) if self.last_diagnosis is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Checkpoint":
        raw_best = data.get("best_score")
        return cls(
            run_id=str(data.get("run_id") or uuid.uuid4().hex[:12]),
            track=str(data.get("track") or "code_first"),
            state=str(data.get("state") or WorkflowState.INIT.value),
            step_id=int(data.get("step_id") or 0),
            updated_at=str(data.get("updated_at") or _utc_now()),
            artifacts=dict(data.get("artifacts") or {}),
            visited_hashes=[str(h) for h in (data.get("visited_hashes") or [])],
            best_score=[int(x) for x in raw_best] if isinstance(raw_best, list) else None,
            best_snapshot=dict(data["best_snapshot"]) if isinstance(data.get("best_snapshot"), dict) else None,
            attempts={str(k): int(v) for k, v in (data.get("attempts") or {}).items()},
            total_wall_ms=int(data.get("total_wall_ms") or 0),
            total_tokens=int(data.get("total_tokens") or 0),
            config=dict(data.get("config") or {}),
            last_diagnosis=dict(data["last_diagnosis"]) if isinstance(data.get("last_diagnosis"), dict) else None,
            schema=str(data.get("schema") or "concplan-workflow-state/1"),
        )


def atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    """Atomically replace ``path`` with formatted JSON using ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


class RunLedger:
    """Append-only ``run_ledger.jsonl`` plus atomic ``state.json`` snapshot manager."""

    def __init__(
        self,
        run_dir: Path | str,
        *,
        track: str,
        config: dict[str, Any] | None = None,
        checkpoint: Checkpoint | None = None,
        entries: list[LedgerEntry] | None = None,
    ) -> None:
        self.run_dir = Path(run_dir).expanduser().resolve()
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.ledger_path = self.run_dir / "run_ledger.jsonl"
        self.state_path = self.run_dir / "state.json"
        self.checkpoint = checkpoint or Checkpoint(
            run_id=uuid.uuid4().hex[:12],
            track=track,
            config=dict(config or {}),
        )
        self.entries: list[LedgerEntry] = list(entries or [])
        if not self.state_path.is_file():
            self.save_checkpoint()

    def save_checkpoint(self) -> Path:
        self.checkpoint.updated_at = _utc_now()
        return atomic_write_json(self.state_path, self.checkpoint.as_dict())

    def record_transition(
        self,
        *,
        state: WorkflowState | str,
        input_hash: str,
        verdict: str,
        diagnosis_category: str = "none",
        next_action: str = "none",
        wall_ms: int = 0,
        tokens: int | None = None,
        detail: dict[str, Any] | None = None,
        artifacts_update: dict[str, Any] | None = None,
        last_diagnosis: dict[str, Any] | None = None,
        increment_stage: str | None = None,
    ) -> LedgerEntry:
        state_val = state.value if isinstance(state, WorkflowState) else str(state)
        self.checkpoint.step_id += 1
        entry = LedgerEntry(
            step_id=self.checkpoint.step_id,
            timestamp=_utc_now(),
            state=state_val,
            input_hash=str(input_hash),
            verdict=str(verdict),
            diagnosis_category=str(diagnosis_category),
            next_action=str(next_action),
            wall_ms=int(wall_ms),
            tokens=int(tokens) if tokens is not None else None,
            detail=dict(detail or {}),
        )
        self.entries.append(entry)
        with self.ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry.as_dict(), ensure_ascii=False) + "\n")
            fh.flush()

        self.checkpoint.state = state_val
        self.checkpoint.total_wall_ms += int(wall_ms)
        if tokens is not None:
            self.checkpoint.total_tokens += int(tokens)
        if artifacts_update:
            self.checkpoint.artifacts.update(artifacts_update)
        if last_diagnosis is not None:
            self.checkpoint.last_diagnosis = copy.deepcopy(last_diagnosis)
        if increment_stage:
            self.checkpoint.attempts[increment_stage] = self.checkpoint.attempts.get(increment_stage, 0) + 1
        self.save_checkpoint()
        return entry

    @classmethod
    def load(cls, run_dir: Path | str) -> "RunLedger":
        root = Path(run_dir).expanduser().resolve()
        state_path = root / "state.json"
        if not state_path.is_file():
            raise FileNotFoundError(f"workflow state.json not found in {root}")
        raw_state = json.loads(state_path.read_text(encoding="utf-8"))
        checkpoint = Checkpoint.from_dict(raw_state)
        entries: list[LedgerEntry] = []
        ledger_path = root / "run_ledger.jsonl"
        if ledger_path.is_file():
            for line in ledger_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    entries.append(LedgerEntry.from_dict(json.loads(line)))
                except json.JSONDecodeError:
                    # Tolerate an incomplete trailing line after a hard crash.
                    continue
        return cls(
            root,
            track=checkpoint.track,
            config=checkpoint.config,
            checkpoint=checkpoint,
            entries=entries,
        )


__all__ = ["Checkpoint", "LedgerEntry", "RunLedger", "WorkflowState", "atomic_write_json"]
