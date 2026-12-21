"""Robustness guards: anti-oscillation, monotonic best-checkpoint, requirement lock, budgets."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.json_utils import sha256_text
from ..planning.diff import RequirementDiff, diff_contract_only, diff_intent_contracts
from ..planning.models import IntentContract


def canonical_json_hash(obj: Any) -> str:
    return sha256_text(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def canonical_crate_hash(crate_dir: Path | str) -> str:
    """Compute a deterministic hash over ``Cargo.toml`` and all ``src/**/*.rs`` files."""
    root = Path(crate_dir).expanduser().resolve()
    parts: list[tuple[str, str]] = []
    cargo_toml = root / "Cargo.toml"
    if cargo_toml.is_file():
        parts.append(("Cargo.toml", cargo_toml.read_text(encoding="utf-8").replace("\r\n", "\n")))
    src_dir = root / "src"
    if src_dir.is_dir():
        for rs_file in sorted(src_dir.rglob("*.rs")):
            rel = rs_file.relative_to(root).as_posix()
            parts.append((rel, rs_file.read_text(encoding="utf-8").replace("\r\n", "\n")))
    return canonical_json_hash(parts)


@dataclass
class OscillationCheck:
    oscillating: bool
    canonical_hash: str
    previous_step: int | None = None
    cycle_length: int | None = None
    feedback: str | None = None


class AntiOscillationGuard:
    """Detect repeated states (``A -> A`` or ``A -> B -> A``) and emit forbidden-repeat feedback."""

    def __init__(self, visited_hashes: list[str] | None = None) -> None:
        self.visited_hashes: list[str] = list(visited_hashes or [])
        self._first_step: dict[str, int] = {h: idx + 1 for idx, h in enumerate(self.visited_hashes)}

    def check_and_record(self, canonical_hash: str, step_id: int | None = None) -> OscillationCheck:
        cur_step = step_id if step_id is not None else (len(self.visited_hashes) + 1)
        if canonical_hash in self._first_step:
            prev = self._first_step[canonical_hash]
            cycle_len = max(1, cur_step - prev)
            feedback = (
                f"OSCILLATION DETECTED: candidate state hash `{canonical_hash[:12]}` repeats "
                f"previously rejected step {prev} (cycle length {cycle_len}). "
                "Do NOT repeat an earlier rejected patch; try a structurally distinct fix or escalate."
            )
            return OscillationCheck(
                oscillating=True,
                canonical_hash=canonical_hash,
                previous_step=prev,
                cycle_length=cycle_len,
                feedback=feedback,
            )
        self.visited_hashes.append(canonical_hash)
        self._first_step[canonical_hash] = cur_step
        return OscillationCheck(oscillating=False, canonical_hash=canonical_hash)


CandidateScore = tuple[int, int, int, int, int]


@dataclass
class CheckpointUpdate:
    improved: bool
    regressed: bool
    score: CandidateScore
    best_score: CandidateScore
    regressed_checks: list[str] = field(default_factory=list)
    newly_passed_checks: list[str] = field(default_factory=list)
    regression_feedback: str | None = None


class MonotonicBestCheckpoint:
    """Track the lexicographically best candidate and detect per-check regressions.

    Score tuple: ``(compiles, boundary_complete, zero_static_errors, protocol_pass_count, domain_pass_count)``.
    """

    def __init__(
        self,
        *,
        best_score: list[int] | tuple[int, int, int, int, int] | None = None,
        best_snapshot: dict[str, Any] | None = None,
        best_passed_checks: set[str] | list[str] | None = None,
    ) -> None:
        self.best_score: CandidateScore | None = (
            tuple(int(x) for x in best_score) if best_score is not None else None  # type: ignore[assignment]
        )
        self.best_snapshot: dict[str, Any] | None = copy.deepcopy(best_snapshot) if best_snapshot is not None else None
        self.best_passed_checks: set[str] = set(best_passed_checks or ())

    @staticmethod
    def compute_score(
        *,
        compiles: bool,
        boundary_complete: bool,
        zero_static_errors: bool,
        protocol_pass_count: int,
        domain_pass_count: int,
    ) -> CandidateScore:
        return (
            1 if compiles else 0,
            1 if boundary_complete else 0,
            1 if zero_static_errors else 0,
            max(0, int(protocol_pass_count)),
            max(0, int(domain_pass_count)),
        )

    def evaluate(
        self,
        score: CandidateScore,
        snapshot: dict[str, Any],
        *,
        passed_checks: set[str] | list[str] | None = None,
    ) -> CheckpointUpdate:
        cur_passed = set(passed_checks or ())
        if self.best_score is None:
            self.best_score = score
            self.best_snapshot = copy.deepcopy(snapshot)
            self.best_passed_checks = set(cur_passed)
            return CheckpointUpdate(
                improved=True,
                regressed=False,
                score=score,
                best_score=self.best_score,
                newly_passed_checks=sorted(cur_passed),
            )

        regressed_checks = sorted(self.best_passed_checks - cur_passed)
        newly_passed = sorted(cur_passed - self.best_passed_checks)
        improved = score > self.best_score
        regressed = (score < self.best_score) or bool(regressed_checks)

        regression_feedback: str | None = None
        if regressed:
            parts = [
                f"REGRESSION DETECTED: current score {list(score)} vs best score {list(self.best_score)}."
            ]
            if regressed_checks:
                parts.append(
                    f"Previously passing check(s) now broken: {', '.join(regressed_checks)}."
                )
            parts.append("Preserve all previously passing checks while fixing the remaining failure.")
            regression_feedback = " ".join(parts)

        if improved:
            self.best_score = score
            self.best_snapshot = copy.deepcopy(snapshot)
            self.best_passed_checks = set(cur_passed)

        return CheckpointUpdate(
            improved=improved,
            regressed=regressed,
            score=score,
            best_score=self.best_score,
            regressed_checks=regressed_checks,
            newly_passed_checks=newly_passed,
            regression_feedback=regression_feedback,
        )


@dataclass
class PreservationCheck:
    preserved: bool
    diff: RequirementDiff
    reasons: list[str] = field(default_factory=list)


class RequirementPreservationGuard:
    """Enforce that automatic repair loops never drop/weaken protocol properties or domain_invariants."""

    @staticmethod
    def check(
        baseline_contract: dict[str, Any],
        candidate_contract: dict[str, Any],
        *,
        baseline_intent: IntentContract | dict[str, Any] | None = None,
        candidate_intent: IntentContract | dict[str, Any] | None = None,
    ) -> PreservationCheck:
        if baseline_intent is not None and candidate_intent is not None:
            diff = diff_intent_contracts(
                baseline_intent,
                candidate_intent,
                prev_contract=baseline_contract,
                next_contract=candidate_contract,
            )
        else:
            diff = diff_contract_only(baseline_contract, candidate_contract)
        return PreservationCheck(
            preserved=diff.preserves_requirements,
            diff=diff,
            reasons=list(diff.reasons),
        )


@dataclass
class BudgetStatus:
    allowed: bool
    reason: str | None = None


class BudgetGuard:
    """Hard per-stage attempt caps, global wall-time/token limits, and consecutive error breaker."""

    def __init__(
        self,
        *,
        max_stage_attempts: dict[str, int] | None = None,
        default_stage_cap: int = 5,
        max_wall_ms: int = 300_000,
        max_tokens: int = 200_000,
        max_consecutive_errors: int = 3,
    ) -> None:
        self.max_stage_attempts = dict(max_stage_attempts or {})
        self.default_stage_cap = max(1, int(default_stage_cap))
        self.max_wall_ms = max(1, int(max_wall_ms))
        self.max_tokens = max(1, int(max_tokens))
        self.max_consecutive_errors = max(1, int(max_consecutive_errors))
        self.stage_attempts: dict[str, int] = {}
        self.total_wall_ms: int = 0
        self.total_tokens: int = 0
        self.consecutive_errors: int = 0

    def check_stage(self, stage: str) -> BudgetStatus:
        cap = self.max_stage_attempts.get(stage, self.default_stage_cap)
        used = self.stage_attempts.get(stage, 0)
        if used >= cap:
            return BudgetStatus(False, f"stage '{stage}' reached attempt cap ({used}/{cap})")
        if self.total_wall_ms >= self.max_wall_ms:
            return BudgetStatus(False, f"global wall-time budget exhausted ({self.total_wall_ms}ms >= {self.max_wall_ms}ms)")
        if self.total_tokens >= self.max_tokens:
            return BudgetStatus(False, f"global token budget exhausted ({self.total_tokens} >= {self.max_tokens})")
        if self.consecutive_errors >= self.max_consecutive_errors:
            return BudgetStatus(False, f"circuit breaker tripped after {self.consecutive_errors} consecutive errors")
        return BudgetStatus(True)

    def record(
        self,
        stage: str,
        *,
        wall_ms: int = 0,
        tokens: int = 0,
        had_error: bool = False,
    ) -> None:
        self.stage_attempts[stage] = self.stage_attempts.get(stage, 0) + 1
        self.total_wall_ms += max(0, int(wall_ms))
        self.total_tokens += max(0, int(tokens))
        if had_error:
            self.consecutive_errors += 1
        else:
            self.consecutive_errors = 0


__all__ = [
    "AntiOscillationGuard",
    "BudgetGuard",
    "BudgetStatus",
    "CandidateScore",
    "CheckpointUpdate",
    "MonotonicBestCheckpoint",
    "OscillationCheck",
    "PreservationCheck",
    "RequirementPreservationGuard",
    "canonical_crate_hash",
    "canonical_json_hash",
]
