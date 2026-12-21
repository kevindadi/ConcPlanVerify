"""Single unified typed facade for the ``concverify`` + ``concverify-mir`` Rust backend."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .toolchain import find_concverify, find_concverify_mir, resolve_binary_path


class Verdict(str, Enum):
    """Authoritative top-level verdicts emitted by ``concverify`` (exit codes 0..5)."""

    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"
    UNKNOWN = "UNKNOWN"
    INVALID = "INVALID"
    UNSUPPORTED = "UNSUPPORTED"

    @classmethod
    def from_exit_code(cls, code: int) -> "Verdict":
        mapping = {
            0: cls.PASS,
            1: cls.FAIL,
            2: cls.ERROR,
            3: cls.UNKNOWN,
            4: cls.INVALID,
            5: cls.UNSUPPORTED,
        }
        return mapping.get(int(code), cls.ERROR)

    @classmethod
    def from_str(cls, raw: str | None) -> "Verdict":
        if not raw:
            return cls.ERROR
        up = str(raw).strip().upper()
        for v in cls:
            if v.value == up:
                return v
        return cls.ERROR


_EXIT_TO_VERDICT: dict[int, Verdict] = {
    0: Verdict.PASS,
    1: Verdict.FAIL,
    2: Verdict.ERROR,
    3: Verdict.UNKNOWN,
    4: Verdict.INVALID,
    5: Verdict.UNSUPPORTED,
}


@dataclass(frozen=True)
class SoundnessBoundary:
    """Explicit soundness boundary reported by ``concverify-mir``."""

    unsafe_free: bool = False
    alias_complete: bool = False
    color_complete: bool = False
    unmodeled_ops: tuple[dict[str, Any], ...] = ()

    @property
    def complete(self) -> bool:
        return (
            self.unsafe_free
            and self.alias_complete
            and self.color_complete
            and len(self.unmodeled_ops) == 0
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SoundnessBoundary":
        if not isinstance(data, dict):
            return cls()
        raw_ops = data.get("unmodeled_ops") or []
        ops = tuple(dict(x) for x in raw_ops if isinstance(x, dict))
        return cls(
            unsafe_free=bool(data.get("unsafe_free", False)),
            alias_complete=bool(data.get("alias_complete", False)),
            color_complete=bool(data.get("color_complete", False)),
            unmodeled_ops=ops,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "unsafe_free": self.unsafe_free,
            "alias_complete": self.alias_complete,
            "color_complete": self.color_complete,
            "unmodeled_ops": [dict(x) for x in self.unmodeled_ops],
            "complete": self.complete,
        }


@dataclass(frozen=True)
class MirFactsReport:
    """Typed MIR static analysis facts (O1 purity, O3 guards, lock-across-await, TOCTOU, boundary)."""

    effects: dict[str, Any] = field(default_factory=dict)
    o1_purity: tuple[dict[str, Any], ...] = ()
    o3_data_guards: tuple[dict[str, Any], ...] = ()
    lock_across_await: tuple[dict[str, Any], ...] = ()
    toctou_splits: tuple[dict[str, Any], ...] = ()
    soundness_boundary: SoundnessBoundary = field(default_factory=SoundnessBoundary)

    @property
    def impure_holes(self) -> list[dict[str, Any]]:
        return [dict(x) for x in self.o1_purity if not x.get("pure", True)]

    @property
    def unguarded_accesses(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for g in self.o3_data_guards:
            req = g.get("required_lock")
            held = g.get("definitely_held_locks") or []
            if req and req not in held:
                out.append(dict(g))
        return out

    @property
    def unresolved_anchor_ops(self) -> list[dict[str, Any]]:
        return [
            dict(u)
            for u in self.soundness_boundary.unmodeled_ops
            if str(u.get("reason") or "").startswith("unresolved_anchor_protocol:")
        ]

    @property
    def has_static_violations(self) -> bool:
        return bool(
            self.impure_holes
            or self.unguarded_accesses
            or self.lock_across_await
            or self.toctou_splits
            or self.unresolved_anchor_ops
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "MirFactsReport":
        if not isinstance(data, dict):
            return cls()
        return cls(
            effects=dict(data.get("effects") or {}) if isinstance(data.get("effects"), dict) else {},
            o1_purity=tuple(dict(x) for x in (data.get("o1_purity") or []) if isinstance(x, dict)),
            o3_data_guards=tuple(dict(x) for x in (data.get("o3_data_guards") or []) if isinstance(x, dict)),
            lock_across_await=tuple(dict(x) for x in (data.get("lock_across_await") or []) if isinstance(x, dict)),
            toctou_splits=tuple(dict(x) for x in (data.get("toctou_splits") or []) if isinstance(x, dict)),
            soundness_boundary=SoundnessBoundary.from_dict(data.get("soundness_boundary")),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "effects": dict(self.effects),
            "o1_purity": [dict(x) for x in self.o1_purity],
            "o3_data_guards": [dict(x) for x in self.o3_data_guards],
            "lock_across_await": [dict(x) for x in self.lock_across_await],
            "toctou_splits": [dict(x) for x in self.toctou_splits],
            "soundness_boundary": self.soundness_boundary.as_dict(),
        }


@dataclass(frozen=True)
class DomainCheckRow:
    """One SMT verification row for a domain invariant (inductive exit or Init base case)."""

    function: str
    id: str
    verdict: str
    complete: bool
    reason: str = ""
    exit: str | None = None
    span: dict[str, Any] | None = None
    model: dict[str, str] = field(default_factory=dict)
    query: str | None = None
    counterexample: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DomainCheckRow":
        raw_model = data.get("model")
        model = (
            {str(k): str(v) for k, v in raw_model.items()}
            if isinstance(raw_model, dict)
            else {}
        )
        raw_span = data.get("span")
        span = dict(raw_span) if isinstance(raw_span, dict) else None
        raw_exit = data.get("exit")
        raw_cx = data.get("counterexample")
        cx = dict(raw_cx) if isinstance(raw_cx, dict) else None
        return cls(
            function=str(data.get("function") or ""),
            id=str(data.get("id") or ""),
            verdict=str(data.get("verdict") or "UNKNOWN").upper(),
            complete=bool(data.get("complete", False)),
            reason=str(data.get("reason") or ""),
            exit=str(raw_exit) if raw_exit is not None else None,
            span=span,
            model=model,
            query=str(data["query"]) if data.get("query") is not None else None,
            counterexample=cx,
        )

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "function": self.function,
            "id": self.id,
            "verdict": self.verdict,
            "complete": self.complete,
            "reason": self.reason,
            "exit": self.exit,
            "span": dict(self.span) if self.span is not None else None,
            "model": dict(self.model),
            "query": self.query,
        }
        if self.counterexample is not None:
            out["counterexample"] = dict(self.counterexample)
        return out


@dataclass(frozen=True)
class ProtocolReport:
    """Typed summary of ``protocol-engine`` model-checking output."""

    outcome: str
    complete: bool
    states_explored: int | None = None
    transitions_explored: int | None = None
    truncated: bool = False
    frontier_state_count: int = 0
    por_effective: bool | None = None
    por_pruned_transitions: int | None = None
    por_disabled_reason: str | None = None
    properties: tuple[dict[str, Any], ...] = ()
    diagnostics: tuple[dict[str, Any], ...] = ()
    invalid: tuple[dict[str, Any], ...] = ()
    unsupported: tuple[dict[str, Any], ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ProtocolReport | None":
        if not isinstance(data, dict):
            return None
        return cls(
            outcome=str(data.get("outcome") or "UNKNOWN").upper(),
            complete=bool(data.get("complete", False)),
            states_explored=int(data["states_explored"]) if data.get("states_explored") is not None else None,
            transitions_explored=int(data["transitions_explored"]) if data.get("transitions_explored") is not None else None,
            truncated=bool(data.get("truncated", False)),
            frontier_state_count=int(data.get("frontier_state_count") or 0),
            por_effective=data.get("por_effective") if isinstance(data.get("por_effective"), bool) else None,
            por_pruned_transitions=(
                int(data["por_pruned_transitions"])
                if data.get("por_pruned_transitions") is not None
                else None
            ),
            por_disabled_reason=(
                str(data["por_disabled_reason"])
                if data.get("por_disabled_reason") is not None
                else None
            ),
            properties=tuple(dict(x) for x in (data.get("properties") or []) if isinstance(x, dict)),
            diagnostics=tuple(dict(x) for x in (data.get("diagnostics") or []) if isinstance(x, dict)),
            invalid=tuple(dict(x) for x in (data.get("invalid") or []) if isinstance(x, dict)),
            unsupported=tuple(dict(x) for x in (data.get("unsupported") or []) if isinstance(x, dict)),
            raw=dict(data),
        )

    def as_dict(self) -> dict[str, Any]:
        return dict(self.raw) if self.raw else {
            "outcome": self.outcome,
            "complete": self.complete,
            "states_explored": self.states_explored,
            "transitions_explored": self.transitions_explored,
            "truncated": self.truncated,
            "frontier_state_count": self.frontier_state_count,
            "por_effective": self.por_effective,
            "por_pruned_transitions": self.por_pruned_transitions,
            "por_disabled_reason": self.por_disabled_reason,
            "properties": [dict(x) for x in self.properties],
            "diagnostics": [dict(x) for x in self.diagnostics],
            "invalid": [dict(x) for x in self.invalid],
            "unsupported": [dict(x) for x in self.unsupported],
        }


@dataclass(frozen=True)
class SimulationReport:
    """Typed summary of stuttering refinement simulation output."""

    simulated: bool
    lock_divergences: tuple[Any, ...] = ()
    deadlocked_impl_states: tuple[Any, ...] = ()
    spec_has_deadlock: bool = False
    simulation_witness: Any = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return (
            self.simulated
            and len(self.lock_divergences) == 0
            and (len(self.deadlocked_impl_states) == 0 or self.spec_has_deadlock)
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "SimulationReport | None":
        if not isinstance(data, dict):
            return None
        return cls(
            simulated=bool(data.get("simulated", False)),
            lock_divergences=tuple(data.get("lock_divergences") or ()),
            deadlocked_impl_states=tuple(data.get("deadlocked_impl_states") or ()),
            spec_has_deadlock=bool(data.get("spec_has_deadlock", False)),
            simulation_witness=data.get("simulation_witness") or data.get("witness") or data.get("counterexample"),
            raw=dict(data),
        )

    def as_dict(self) -> dict[str, Any]:
        return dict(self.raw) if self.raw else {
            "simulated": self.simulated,
            "lock_divergences": list(self.lock_divergences),
            "deadlocked_impl_states": list(self.deadlocked_impl_states),
            "spec_has_deadlock": self.spec_has_deadlock,
            "simulation_witness": self.simulation_witness,
        }


@dataclass
class EngineResult:
    """Typed result of one ``ConcVerifyEngine`` command invocation."""

    command: str
    verdict: Verdict
    complete: bool
    exit_code: int
    wall_ms: int
    payload: dict[str, Any]
    stderr: str = ""
    artifact_path: str | None = None
    workdir: str = ""
    init_status: str | None = None
    reason: str | None = None
    protocol: ProtocolReport | None = None
    simulation: SimulationReport | None = None
    facts: MirFactsReport | None = None
    domain: list[DomainCheckRow] = field(default_factory=list)
    argv: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.verdict == Verdict.PASS and self.complete

    @classmethod
    def from_payload(
        cls,
        *,
        command: str,
        payload: dict[str, Any],
        exit_code: int = 0,
        wall_ms: int = 0,
        stderr: str = "",
        artifact_path: str | None = None,
        workdir: str = "",
        argv: list[str] | None = None,
        error: str | None = None,
    ) -> "EngineResult":
        raw_verdict = payload.get("verdict") or payload.get("outcome")
        if raw_verdict is not None:
            verdict = Verdict.from_str(str(raw_verdict))
        else:
            verdict = Verdict.from_exit_code(exit_code)
        complete = bool(payload.get("complete", verdict in (Verdict.PASS, Verdict.FAIL)))
        proto_raw = payload.get("protocol")
        if proto_raw is None and any(k in payload for k in ("states_explored", "properties", "diagnostics")):
            proto_raw = payload
        protocol = ProtocolReport.from_dict(proto_raw if isinstance(proto_raw, dict) else None)
        simulation = SimulationReport.from_dict(
            payload.get("simulation") if isinstance(payload.get("simulation"), dict) else None
        )
        facts_raw = payload.get("facts")
        if facts_raw is None and isinstance(payload.get("soundness_boundary"), dict):
            facts_raw = {"soundness_boundary": payload["soundness_boundary"]}
        facts = MirFactsReport.from_dict(facts_raw) if isinstance(facts_raw, dict) else None
        raw_domain = payload.get("domain") or []
        domain = [DomainCheckRow.from_dict(r) for r in raw_domain if isinstance(r, dict)]
        init_status = str(payload["init_status"]) if payload.get("init_status") is not None else None
        reason = str(payload["reason"]) if payload.get("reason") is not None else None
        return cls(
            command=command,
            verdict=verdict,
            complete=complete,
            exit_code=int(exit_code),
            wall_ms=int(wall_ms),
            payload=dict(payload),
            stderr=stderr,
            artifact_path=artifact_path,
            workdir=workdir,
            init_status=init_status,
            reason=reason,
            protocol=protocol,
            simulation=simulation,
            facts=facts,
            domain=domain,
            argv=list(argv or []),
            error=error,
        )

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "command": self.command,
            "verdict": self.verdict.value,
            "complete": self.complete,
            "exit_code": self.exit_code,
            "wall_ms": self.wall_ms,
            "workdir": self.workdir,
            "artifact_path": self.artifact_path,
            "init_status": self.init_status,
            "reason": self.reason,
            "stderr": self.stderr,
            "error": self.error,
            "payload": dict(self.payload),
        }
        if self.protocol is not None:
            out["protocol"] = self.protocol.as_dict()
        if self.simulation is not None:
            out["simulation"] = self.simulation.as_dict()
        if self.facts is not None:
            out["facts"] = self.facts.as_dict()
        if self.domain:
            out["domain"] = [r.as_dict() for r in self.domain]
        return out


class ConcVerifyEngine:
    """Unified typed Python facade over ``concverify`` and ``concverify-mir``."""

    def __init__(
        self,
        binary: Path | str | None = None,
        *,
        mir_binary: Path | str | None = None,
        workdir: Path | str | None = None,
        timeout: float = 120.0,
        env: dict[str, str] | None = None,
    ) -> None:
        self.binary: Path | None = (
            resolve_binary_path(binary) if binary is not None else find_concverify()
        )
        self.mir_binary: Path | None = (
            resolve_binary_path(mir_binary) if mir_binary is not None else find_concverify_mir()
        )
        self.workdir = (
            Path(workdir).expanduser().resolve()
            if workdir is not None
            else Path(tempfile.gettempdir()) / "concverify-engine"
        )
        self.timeout = float(timeout)
        self.env = dict(os.environ if env is None else env)
        self._counter = 0

    def _require_binary(self) -> Path:
        if self.binary is None or not self.binary.is_file():
            raise FileNotFoundError(
                "concverify binary not found; build backends/concverify "
                "(`cargo +stable build --release --manifest-path backends/concverify/Cargo.toml --bin concverify`) "
                "or set CONCVERIFY_BIN"
            )
        return self.binary.resolve()

    def _call_dir(self, command: str) -> Path:
        self._counter += 1
        self.workdir.mkdir(parents=True, exist_ok=True)
        for _ in range(1000):
            token = f"{command}-{time.time_ns():x}-{os.getpid()}-{self._counter:04d}"
            path = self.workdir / token
            try:
                path.mkdir(parents=True, exist_ok=False)
                return path
            except FileExistsError:
                continue
        raise RuntimeError(f"could not allocate unique call directory under {self.workdir}")

    @staticmethod
    def _materialize(value: Path | str | dict[str, Any], dest: Path) -> Path:
        if isinstance(value, dict):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return dest.resolve()
        if isinstance(value, Path):
            return value.expanduser().resolve()
        text = str(value).strip()
        if "\n" not in text and len(text) < 4096:
            p = Path(text).expanduser()
            if p.is_file():
                return p.resolve()
        parsed = json.loads(text)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return dest.resolve()

    def _run(
        self,
        command: str,
        args: list[str],
        *,
        cwd: Path,
        artifact_path: Path | None = None,
    ) -> EngineResult:
        bin_path = self._require_binary()
        cwd.mkdir(parents=True, exist_ok=True)
        env = dict(self.env)
        if self.mir_binary is not None and self.mir_binary.is_file():
            env["CONCVERIFY_MIR"] = str(self.mir_binary.resolve())
        elif found_mir := find_concverify_mir():
            env["CONCVERIFY_MIR"] = str(found_mir.resolve())

        argv = [str(bin_path), *args]
        started = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                cwd=str(cwd),
                env=env,
                capture_output=True,
                timeout=self.timeout,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            wall_ms = int((time.monotonic() - started) * 1000)
            return EngineResult(
                command=command,
                verdict=Verdict.UNKNOWN,
                complete=False,
                exit_code=3,
                wall_ms=wall_ms,
                payload={"verdict": "UNKNOWN", "complete": False, "reason": "engine_timeout"},
                stderr=str(exc.stderr or ""),
                workdir=str(cwd),
                reason="engine_timeout",
                argv=argv,
                error=f"concverify {command} timed out after {self.timeout:g}s",
            )
        wall_ms = int((time.monotonic() - started) * 1000)

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        try:
            payload = json.loads(stdout) if stdout else {}
        except json.JSONDecodeError as exc:
            return EngineResult(
                command=command,
                verdict=Verdict.ERROR,
                complete=False,
                exit_code=proc.returncode,
                wall_ms=wall_ms,
                payload={"verdict": "ERROR", "complete": False, "reason": "invalid_json_stdout"},
                stderr=stderr,
                workdir=str(cwd),
                reason="invalid_json_stdout",
                argv=argv,
                error=f"concverify {command} returned invalid JSON (exit {proc.returncode}): {exc}",
            )

        if not isinstance(payload, dict):
            return EngineResult(
                command=command,
                verdict=Verdict.ERROR,
                complete=False,
                exit_code=proc.returncode,
                wall_ms=wall_ms,
                payload={"verdict": "ERROR", "complete": False, "reason": "non_object_json"},
                stderr=stderr,
                workdir=str(cwd),
                reason="non_object_json",
                argv=argv,
                error=f"concverify {command} returned non-object JSON payload",
            )

        expected = _EXIT_TO_VERDICT.get(proc.returncode)
        reported = Verdict.from_str(payload.get("verdict")) if payload.get("verdict") else expected
        err_msg: str | None = None
        if expected is not None and reported is not None and reported != expected:
            err_msg = f"inconsistent exit code {proc.returncode} vs verdict {reported.value}"

        resolved_art: str | None = None
        if artifact_path is not None and artifact_path.exists():
            resolved_art = str(artifact_path.resolve())
        elif isinstance(payload.get("out"), str) and Path(payload["out"]).exists():
            resolved_art = str(Path(payload["out"]).resolve())
        elif isinstance(payload.get("sync_ir_path"), str) and Path(payload["sync_ir_path"]).exists():
            resolved_art = str(Path(payload["sync_ir_path"]).resolve())

        return EngineResult.from_payload(
            command=command,
            payload=payload,
            exit_code=proc.returncode,
            wall_ms=wall_ms,
            stderr=stderr,
            artifact_path=resolved_art,
            workdir=str(cwd),
            argv=argv,
            error=err_msg,
        )

    @staticmethod
    def _validate_solver(solver: str) -> str:
        s = (solver or "auto").strip().lower()
        if s not in {"auto", "z3", "cvc5"}:
            raise ValueError(f"solver must be 'auto', 'z3', or 'cvc5', got {solver!r}")
        return s

    # ---- Native operations ------------------------------------------------

    def validate_contract(
        self,
        contract: Path | str | dict[str, Any],
        *,
        requirements: Path | str | dict[str, Any] | None = None,
        strict_entities: bool = True,
        require_non_vacuous: bool = True,
        normalize: bool = False,
        out_path: Path | str | None = None,
    ) -> EngineResult:
        call_dir = self._call_dir("validate-contract")
        c_path = self._materialize(contract, call_dir / "contract.json")
        args = ["validate-contract", str(c_path)]
        if requirements is not None:
            r_path = self._materialize(requirements, call_dir / "requirements.json")
            args += ["--requirements", str(r_path)]
        if not strict_entities:
            args.append("--no-strict-entities")
        if not require_non_vacuous:
            args.append("--no-require-non-vacuous")
        if normalize:
            args.append("--normalize")
        art = Path(out_path).expanduser().resolve() if out_path else None
        if art is not None:
            art.parent.mkdir(parents=True, exist_ok=True)
            args += ["--output", str(art)]
        return self._run("validate-contract", args, cwd=call_dir, artifact_path=art)

    def explain_contract(
        self,
        contract: Path | str | dict[str, Any],
        *,
        out_path: Path | str | None = None,
    ) -> EngineResult:
        call_dir = self._call_dir("explain-contract")
        c_path = self._materialize(contract, call_dir / "contract.json")
        args = ["explain-contract", str(c_path)]
        art = Path(out_path).expanduser().resolve() if out_path else None
        if art is not None:
            art.parent.mkdir(parents=True, exist_ok=True)
            args += ["--output", str(art)]
        return self._run("explain-contract", args, cwd=call_dir, artifact_path=art)

    def check(self, program: Path | str | dict[str, Any]) -> EngineResult:
        call_dir = self._call_dir("check")
        p_path = self._materialize(program, call_dir / "program.json")
        return self._run("check", ["check", str(p_path)], cwd=call_dir)

    def support(self, program: Path | str | dict[str, Any]) -> EngineResult:
        call_dir = self._call_dir("support")
        p_path = self._materialize(program, call_dir / "program.json")
        return self._run("support", ["support", str(p_path)], cwd=call_dir)

    def lower(
        self,
        program: Path | str | dict[str, Any],
        *,
        out_path: Path | str | None = None,
        trace_map_path: Path | str | None = None,
    ) -> EngineResult:
        call_dir = self._call_dir("lower")
        p_path = self._materialize(program, call_dir / "program.json")
        args = ["lower", str(p_path)]
        art = Path(out_path).expanduser().resolve() if out_path else (call_dir / "lowered.cir.json")
        art.parent.mkdir(parents=True, exist_ok=True)
        args += ["--out", str(art)]
        if trace_map_path is not None:
            tm = Path(trace_map_path).expanduser().resolve()
            tm.parent.mkdir(parents=True, exist_ok=True)
            args += ["--trace-map", str(tm)]
        return self._run("lower", args, cwd=call_dir, artifact_path=art)

    def summarize(
        self,
        program: Path | str | dict[str, Any],
        *,
        module: str | None = None,
        out_path: Path | str | None = None,
    ) -> EngineResult:
        call_dir = self._call_dir("summarize")
        p_path = self._materialize(program, call_dir / "program.json")
        args = ["summarize", str(p_path)]
        if module:
            args += ["--module", str(module)]
        art = Path(out_path).expanduser().resolve() if out_path else None
        if art is not None:
            art.parent.mkdir(parents=True, exist_ok=True)
            args += ["--out", str(art)]
        return self._run("summarize", args, cwd=call_dir, artifact_path=art)

    def explore(
        self,
        program: Path | str | dict[str, Any],
        contract: Path | str | dict[str, Any],
        *,
        no_por: bool = False,
    ) -> EngineResult:
        call_dir = self._call_dir("explore")
        p_path = self._materialize(program, call_dir / "program.json")
        c_path = self._materialize(contract, call_dir / "contract.json")
        args = ["explore", str(p_path), str(c_path)]
        if no_por:
            args.append("--no-por")
        return self._run("explore", args, cwd=call_dir)

    def repair(
        self,
        program: Path | str | dict[str, Any],
        contract: Path | str | dict[str, Any],
        *,
        candidate_budget: int = 64,
        verification_budget: int = 64,
        artifact_path: Path | str | None = None,
    ) -> EngineResult:
        call_dir = self._call_dir("repair")
        p_path = self._materialize(program, call_dir / "program.json")
        c_path = self._materialize(contract, call_dir / "contract.json")
        art = Path(artifact_path).expanduser().resolve() if artifact_path else (call_dir / "repair_artifact.json")
        art.parent.mkdir(parents=True, exist_ok=True)
        args = [
            "repair",
            str(p_path),
            str(c_path),
            "--candidate-budget",
            str(int(candidate_budget)),
            "--verification-budget",
            str(int(verification_budget)),
            "--artifact",
            str(art),
        ]
        return self._run("repair", args, cwd=call_dir, artifact_path=art)

    def codegen(
        self,
        program: Path | str | dict[str, Any],
        out_dir: Path | str,
        *,
        mode: str = "anchor",
    ) -> EngineResult:
        if mode != "anchor":
            raise ValueError(f"only 'anchor' codegen mode is supported, got {mode!r}")
        call_dir = self._call_dir("codegen")
        p_path = self._materialize(program, call_dir / "program.json")
        dest = Path(out_dir).expanduser().resolve()
        dest.mkdir(parents=True, exist_ok=True)
        args = ["codegen", str(p_path), "--out", str(dest), "--mode", "anchor"]
        return self._run("codegen", args, cwd=call_dir, artifact_path=dest)

    def extract_mir(
        self,
        project_dir: Path | str,
        *,
        out_path: Path | str | None = None,
        codegen_map: Path | str | dict[str, Any] | None = None,
    ) -> EngineResult:
        call_dir = self._call_dir("extract-mir")
        proj = Path(project_dir).expanduser().resolve()
        art = Path(out_path).expanduser().resolve() if out_path else (call_dir / "sync_ir.json")
        art.parent.mkdir(parents=True, exist_ok=True)
        args = ["extract-mir", "--project-dir", str(proj), "--out", str(art)]
        if codegen_map is not None:
            m_path = self._materialize(codegen_map, call_dir / "codegen_map.json")
            args += ["--codegen-map", str(m_path)]
        return self._run("extract-mir", args, cwd=call_dir, artifact_path=art)

    def verify_refinement(
        self,
        spec: Path | str | dict[str, Any],
        impl: Path | str | dict[str, Any],
        *,
        contract: Path | str | dict[str, Any] | None = None,
        codegen_map: Path | str | dict[str, Any] | None = None,
        solver: str = "auto",
        query_dir: Path | str | None = None,
        require_init: bool = False,
        out_path: Path | str | None = None,
    ) -> EngineResult:
        s = self._validate_solver(solver)
        call_dir = self._call_dir("verify-refinement")
        spec_path = self._materialize(spec, call_dir / "spec.json")
        impl_path = self._materialize(impl, call_dir / "impl.json")
        args = [
            "verify-refinement",
            "--spec",
            str(spec_path),
            "--impl",
            str(impl_path),
            "--solver",
            s,
        ]
        if contract is not None:
            c_path = self._materialize(contract, call_dir / "contract.json")
            args += ["--contract", str(c_path)]
        if codegen_map is not None:
            m_path = self._materialize(codegen_map, call_dir / "codegen_map.json")
            args += ["--codegen-map", str(m_path)]
        qdir = Path(query_dir).expanduser().resolve() if query_dir else (call_dir / "queries")
        args += ["--query-dir", str(qdir)]
        if require_init:
            args.append("--require-init")
        art = Path(out_path).expanduser().resolve() if out_path else None
        if art is not None:
            art.parent.mkdir(parents=True, exist_ok=True)
            args += ["--out", str(art)]
        return self._run("verify-refinement", args, cwd=call_dir, artifact_path=art)

    def verify_domain(
        self,
        sync_ir: Path | str | dict[str, Any],
        contract: Path | str | dict[str, Any],
        *,
        solver: str = "auto",
        query_dir: Path | str | None = None,
        require_init: bool = False,
    ) -> EngineResult:
        s = self._validate_solver(solver)
        call_dir = self._call_dir("verify-domain")
        ir_path = self._materialize(sync_ir, call_dir / "sync_ir.json")
        c_path = self._materialize(contract, call_dir / "contract.json")
        qdir = Path(query_dir).expanduser().resolve() if query_dir else (call_dir / "queries")
        args = [
            "verify-domain",
            str(ir_path),
            str(c_path),
            "--solver",
            s,
            "--query-dir",
            str(qdir),
        ]
        if require_init:
            args.append("--require-init")
        return self._run("verify-domain", args, cwd=call_dir)

    def analyze_crate(
        self,
        crate_dir: Path | str,
        *,
        contract: Path | str | dict[str, Any] | None = None,
        codegen_map: Path | str | dict[str, Any] | None = None,
        solver: str = "auto",
        query_dir: Path | str | None = None,
        require_init: bool = False,
        out_path: Path | str | None = None,
    ) -> EngineResult:
        s = self._validate_solver(solver)
        call_dir = self._call_dir("analyze-crate")
        crate = Path(crate_dir).expanduser().resolve()
        ir_out = (
            Path(out_path).expanduser().resolve()
            if out_path is not None
            else (call_dir / "concplan-out" / "concverify" / "sync_ir.json")
        )
        ir_out.parent.mkdir(parents=True, exist_ok=True)
        qdir = Path(query_dir).expanduser().resolve() if query_dir else (call_dir / "queries")
        args = [
            "analyze-crate",
            str(crate),
            "--out",
            str(ir_out),
            "--solver",
            s,
            "--query-dir",
            str(qdir),
        ]
        if contract is not None:
            c_path = self._materialize(contract, call_dir / "contract.json")
            args += ["--contract", str(c_path)]
        if codegen_map is not None:
            m_path = self._materialize(codegen_map, call_dir / "codegen_map.json")
            args += ["--codegen-map", str(m_path)]
        if require_init:
            args.append("--require-init")
        return self._run("analyze-crate", args, cwd=call_dir, artifact_path=ir_out)


class ConcverifyClient:
    """Backward-compatible dict-returning facade over :class:`ConcVerifyEngine`."""

    def __init__(self, binary: Path | str | None = None, *, timeout: float = 120.0):
        self.binary = find_concverify(binary)
        self.timeout = float(timeout)

    def _engine(self, directory: Path) -> ConcVerifyEngine:
        return ConcVerifyEngine(
            binary=self.binary,
            workdir=directory,
            timeout=self.timeout,
        )

    @staticmethod
    def _unwrap(res: EngineResult, directory: Path) -> dict[str, Any]:
        if res.error:
            raise RuntimeError(res.error)
        report = dict(res.payload)
        report["workdir"] = str(directory.resolve())
        return report

    def analyze_crate(
        self,
        crate: Path,
        directory: Path,
        contract: Path | None = None,
        solver: str = "auto",
        codegen_map: Path | None = None,
        *,
        require_init: bool = False,
    ) -> dict[str, Any]:
        directory = Path(directory).expanduser().resolve()
        ir_out = directory / "concplan-out" / "concverify" / "sync_ir.json"
        res = self._engine(directory).analyze_crate(
            crate,
            contract=contract,
            codegen_map=codegen_map,
            solver=solver,
            require_init=require_init,
            out_path=ir_out,
        )
        return self._unwrap(res, directory)

    def verify_domain(
        self,
        ir: Path,
        contract: Path,
        directory: Path,
        solver: str = "auto",
        *,
        require_init: bool = False,
    ) -> dict[str, Any]:
        directory = Path(directory).expanduser().resolve()
        res = self._engine(directory).verify_domain(
            ir,
            contract,
            solver=solver,
            require_init=require_init,
        )
        return self._unwrap(res, directory)


__all__ = [
    "ConcVerifyEngine",
    "ConcverifyClient",
    "DomainCheckRow",
    "EngineResult",
    "MirFactsReport",
    "ProtocolReport",
    "SimulationReport",
    "SoundnessBoundary",
    "Verdict",
]
