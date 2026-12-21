"""Codegen invocation and dynamic native/Miri trace conformance."""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..core.json_utils import sha256_bytes, sha256_text
from ..core.toolchain import find_concverify, resolve_binary_path, resolve_exe_in_dir
from .ast_purity import lint_filled
from .holes import fn_holes_of, holes_of, type_holes_of


def _binary(explicit: Path | str | None = None) -> Path:
    if explicit:
        return resolve_binary_path(explicit)
    found = find_concverify()
    if found is not None:
        return found
    raise FileNotFoundError("concverify binary not found (build backends/concverify or set CONCVERIFY_BIN)")


def _is_concverify_bin(path: Path) -> bool:
    return path.stem.lower().startswith("concverify")


def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 300.0,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@dataclass
class TraceRun:
    kind: str
    index: int
    trace_path: str | None
    hang: bool
    exit_code: int | None
    wall_ms: int
    stdout_sha256: str | None = None
    stderr_sha256: str | None = None
    hang_suspect: bool = False


def codegen(
    program: Path | str,
    out_dir: Path | str,
    *,
    mode: str = "anchor",
    binary: Path | str | None = None,
) -> dict[str, Any]:
    if mode not in {"anchor", "mechanical"}:
        raise ValueError(f"codegen mode must be 'anchor' or 'mechanical', got {mode!r}")
    bin_path = _binary(binary)
    if mode == "mechanical" and _is_concverify_bin(bin_path):
        raise NotImplementedError(
            "mechanical codegen is retired in the unified concverify backend "
            "(use mode='anchor'; placeholder retained pending Python workflow refactor)"
        )
    out = Path(out_dir).expanduser().resolve()
    result = _run(
        [str(bin_path), "codegen", str(Path(program).resolve()), "--out", str(out), "--mode", mode],
        timeout=120.0,
    )
    if result.returncode != 0:
        raise RuntimeError(f"codegen failed: {result.stderr.strip() or result.stdout.strip()}")
    parsed = json.loads(result.stdout)
    if isinstance(parsed, dict) and isinstance(parsed.get("codegen_map"), dict):
        return parsed["codegen_map"]
    return parsed


def _git_rev(binary: Path) -> str:
    try:
        repo = binary.resolve().parents[2]
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return "unknown"


def collect_traces(
    filled_dir: Path | str,
    *,
    native_runs: int = 50,
    miri_seeds: int = 64,
    timeout_s: float = 10.0,
    calls_dir: Path | str | None = None,
    run_miri: bool = True,
) -> list[TraceRun]:
    """Build the filled project, run it N times plus an optional Miri pass."""
    root = Path(filled_dir).expanduser().resolve()
    calls = Path(calls_dir).expanduser().resolve() if calls_dir else root / "calls"
    calls.mkdir(parents=True, exist_ok=True)
    build = _run(["cargo", "build", "--offline", "--quiet"], cwd=root, timeout=300.0)
    (calls / "build.stdout.txt").write_text(build.stdout, encoding="utf-8")
    (calls / "build.stderr.txt").write_text(build.stderr, encoding="utf-8")
    if build.returncode != 0:
        raise RuntimeError("filled project failed to build")

    runs: list[TraceRun] = []
    binary = resolve_exe_in_dir(root / "target/debug", "cir_generated")
    for i in range(native_runs):
        trace = calls / f"native-{i:03d}.jsonl"
        trace.unlink(missing_ok=True)
        started = time.monotonic()
        try:
            proc = _run([str(binary)], cwd=root, timeout=timeout_s, env={"CIR_TRACE_OUT": str(trace)})
            hang = False
            code = proc.returncode
            out, err = proc.stdout, proc.stderr
        except subprocess.TimeoutExpired:
            hang = True
            code = None
            out, err = "", ""
        wall = int((time.monotonic() - started) * 1000)
        runs.append(
            TraceRun(
                kind="native",
                index=i,
                trace_path=str(trace) if trace.is_file() else None,
                hang=hang,
                exit_code=code,
                wall_ms=wall,
                stdout_sha256=sha256_text(out),
                stderr_sha256=sha256_text(err),
            )
        )
    if run_miri:
        for seed in range(miri_seeds):
            trace = calls / f"miri-{seed:03d}.jsonl"
            trace.unlink(missing_ok=True)
            started = time.monotonic()
            _run(["cargo", "clean"], cwd=root, timeout=120.0)
            try:
                proc = _run(
                    ["cargo", "miri", "run", "--offline", "--quiet"],
                    cwd=root,
                    timeout=max(timeout_s, 120.0),
                    env={
                        "CIR_TRACE_OUT": str(trace),
                        "MIRIFLAGS": (
                            f"-Zmiri-seed={seed} "
                            "-Zmiri-preemption-rate=0.5 "
                            "-Zmiri-disable-isolation"
                        ),
                    },
                )
                hang = False
                code = proc.returncode
                out, err = proc.stdout, proc.stderr
            except subprocess.TimeoutExpired:
                hang = True
                code = None
                out, err = "", ""
            wall = int((time.monotonic() - started) * 1000)
            runs.append(
                TraceRun(
                    kind="miri",
                    index=seed,
                    trace_path=str(trace) if trace.is_file() else None,
                    hang=hang,
                    exit_code=code,
                    wall_ms=wall,
                    stdout_sha256=sha256_text(out),
                    stderr_sha256=sha256_text(err),
                    hang_suspect=hang,
                )
            )
    return runs


def render_conformance_md(payload: dict[str, Any]) -> str:
    lines = [
        "# Conformance smoke",
        "",
        "| case | status | holes | lint | traces | conformant | violation | timeout | hang_suspect | coverage |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in payload["cases"]:
        t = r.get("traces") or {}
        cov = t.get("coverage") or {}
        lines.append(
            f"| {r['case']} | {r.get('status')} | {len(r.get('holes', []))} | "
            f"{(r.get('lint') or {}).get('ok')} | {t.get('traces_total')} | "
            f"{t.get('conformant')} | {t.get('violation')} | {t.get('timeout')} | "
            f"{t.get('hang_suspect')} | {cov.get('sids_seen')}/{cov.get('sids_total')} |"
        )
    lines += [
        "",
        "A conformant trace means every observed concurrency step was a step",
        "the verified model could take. It is not a claim that the code is correct.",
    ]
    return "\n".join(lines) + "\n"


def conform_all(
    program: Path | str,
    traces: list[TraceRun],
    *,
    binary: Path | str | None = None,
    conform_runner: Callable[[Path, Path], dict] | None = None,
    lenient_unlock: bool = False,
    attempt_events: bool = False,
    planned_native_runs: int | None = None,
    planned_miri_seeds: int | None = None,
    requested: bool = True,
    required: bool = True,
) -> dict[str, Any]:
    """Replay every trace and aggregate conformance without ever passing on empty/incomplete evidence."""

    def default_runner(program_path: Path, trace_path: Path) -> dict:
        if not trace_path.is_file():
            return {"status": "missing_trace", "detail": f"missing trace file: {trace_path}"}
        bin_path = _binary(binary)
        if _is_concverify_bin(bin_path):
            return {
                "status": "unsupported",
                "retired": True,
                "detail": (
                    "dynamic trace conformance (`conform`) is retired in the unified concverify backend "
                    "(placeholder retained pending Python workflow refactor)"
                ),
            }
        argv = [str(bin_path), "conform", str(program_path), str(trace_path)]
        if lenient_unlock:
            argv.append("--lenient-unlock")
        if attempt_events:
            argv.append("--attempt-events")
        result = _run(argv, timeout=120.0)
        try:
            parsed = json.loads(result.stdout)
        except json.JSONDecodeError:
            return {"status": "error", "detail": result.stderr.strip() or f"invalid conform output (rc={result.returncode})"}
        if not isinstance(parsed, dict):
            return {"status": "error", "detail": "conform runner returned non-object JSON"}
        if result.returncode != 0 and parsed.get("status") not in ("conformant", "violation"):
            parsed.setdefault("status", "error")
        return parsed

    runner = conform_runner or default_runner
    program = Path(program).resolve()
    conformant = violation = hang = missing = hang_suspect = parse_or_tool_error = 0
    empty_trace = duplicate_run = wrong_kind = nonzero_exit = 0
    conformant_native = conformant_miri = 0
    seen_keys: set[tuple[str, int]] = set()
    seen = total = 0
    details = []
    for run in traces:
        run_key = (str(run.kind), int(run.index))
        if run_key in seen_keys:
            duplicate_run += 1
            details.append({"kind": run.kind, "index": run.index, "status": "duplicate_run"})
            continue
        seen_keys.add(run_key)
        if planned_native_runs is not None and planned_native_runs == 0 and run.kind == "native":
            wrong_kind += 1
            details.append({"kind": run.kind, "index": run.index, "status": "wrong_kind", "expected_kind": "miri"})
            continue
        if planned_miri_seeds is not None and planned_miri_seeds == 0 and run.kind == "miri":
            wrong_kind += 1
            details.append({"kind": run.kind, "index": run.index, "status": "wrong_kind", "expected_kind": "native"})
            continue
        if run.hang:
            hang += 1
            if run.hang_suspect:
                hang_suspect += 1
            details.append({"kind": run.kind, "index": run.index, "status": "timeout", "hang_suspect": run.hang_suspect})
            continue
        if not run.trace_path:
            missing += 1
            details.append({"kind": run.kind, "index": run.index, "status": "missing_trace"})
            continue
        trace_file = Path(run.trace_path)
        if not trace_file.is_file():
            missing += 1
            details.append({"kind": run.kind, "index": run.index, "status": "missing_trace"})
            continue
        if run.exit_code is not None and int(run.exit_code) != 0:
            nonzero_exit += 1
            details.append({"kind": run.kind, "index": run.index, "status": "nonzero_exit", "exit_code": int(run.exit_code)})
            continue
        if conform_runner is None and (
            trace_file.stat().st_size == 0
            or not trace_file.read_text(encoding="utf-8", errors="replace").strip()
        ):
            empty_res = default_runner(program, trace_file)
            total = max(total, int((empty_res.get("coverage") or {}).get("sids_total", 0)))
            empty_trace += 1
            details.append({"kind": run.kind, "index": run.index, "status": "empty_trace", "sids_total": total})
            continue
        try:
            result = runner(program, trace_file)
        except Exception as exc:  # noqa: BLE001
            parse_or_tool_error += 1
            details.append({"kind": run.kind, "index": run.index, "status": "error", "detail": str(exc)})
            continue
        if not isinstance(result, dict):
            parse_or_tool_error += 1
            details.append({"kind": run.kind, "index": run.index, "status": "error", "detail": "non-dict runner result"})
            continue
        status = result.get("status")
        cov = result.get("coverage") or {}
        total = max(total, int(cov.get("sids_total", 0)))
        if (
            status == "empty_trace"
            or (result.get("empty_trace") and total > 0)
            or (status == "conformant" and int(result.get("events", 1)) == 0 and int(cov.get("sids_seen", 0)) == 0 and total > 0)
        ):
            empty_trace += 1
            details.append({"kind": run.kind, "index": run.index, "status": "empty_trace"})
            continue
        if status == "conformant":
            conformant += 1
            if run.kind == "native":
                conformant_native += 1
            elif run.kind == "miri":
                conformant_miri += 1
            seen = max(seen, int(cov.get("sids_seen", 0)))
        elif status == "violation":
            violation += 1
        elif status in ("missing", "missing_trace"):
            missing += 1
        elif status == "timeout":
            hang += 1
        else:
            parse_or_tool_error += 1
        details.append({"kind": run.kind, "index": run.index, "status": status, "event_index": result.get("event_index")})

    if planned_native_runs is not None or planned_miri_seeds is not None:
        traces_planned = max(0, int(planned_native_runs or 0)) + max(0, int(planned_miri_seeds or 0))
    else:
        traces_planned = len(traces)

    plan_counts_met = True
    if required:
        if planned_native_runs is not None and conformant_native < max(0, int(planned_native_runs)):
            plan_counts_met = False
        if planned_miri_seeds is not None and conformant_miri < max(0, int(planned_miri_seeds)):
            plan_counts_met = False
        if traces_planned > 0 and conformant < traces_planned:
            plan_counts_met = False

    if not requested:
        verdict = "not_requested"
        passed = False
    elif violation > 0:
        verdict = "fail"
        passed = False
    elif parse_or_tool_error > 0 or duplicate_run > 0 or wrong_kind > 0 or nonzero_exit > 0:
        verdict = "invalid_evidence"
        passed = False
    elif empty_trace > 0 or len(traces) == 0 or conformant == 0:
        verdict = "insufficient_evidence"
        passed = False
    elif hang > 0 or hang_suspect > 0 or missing > 0 or not plan_counts_met:
        verdict = "incomplete"
        passed = False
    elif conformant == len(traces) and conformant >= 1:
        verdict = "pass"
        passed = True
    else:
        verdict = "incomplete"
        passed = False

    return {
        "verdict": verdict,
        "passed": passed,
        "requested": bool(requested),
        "required": bool(required),
        "bounded_finite_traces_only": True,
        "traces_planned": traces_planned,
        "traces_attempted": len(traces),
        "traces_total": len(traces),
        "conformant": conformant,
        "violation": violation,
        "timeout": hang,
        "hang_suspect": hang_suspect,
        "missing": missing,
        "empty_trace": empty_trace,
        "duplicate_run": duplicate_run,
        "wrong_kind": wrong_kind,
        "nonzero_exit": nonzero_exit,
        "parse_or_tool_error": parse_or_tool_error,
        "coverage": {"sids_seen": seen, "sids_total": total},
        "details": details,
    }


def run_conformance_smoke(
    cases: list[tuple[str, Path | str]],
    out_dir: Path | str,
    *,
    binary: Path | str | None = None,
    native_runs: int = 50,
    miri_seeds: int = 64,
) -> dict[str, Any]:
    """Generate + build + trace + conform for each (label, program) case."""
    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    binary_path = _binary(binary)
    binary_sha = sha256_bytes(binary_path.read_bytes())
    git_rev = _git_rev(binary_path)
    records = []
    for label, program in cases:
        program = Path(program).resolve()
        case_dir = out / label
        skeleton = case_dir / "skeleton"
        record: dict[str, Any] = {
            "case": label,
            "program": str(program),
            "program_sha256": sha256_text(program.read_text(encoding="utf-8")),
            "binary_sha256": binary_sha,
            "git_rev": git_rev,
        }
        try:
            codegen(program, skeleton, mode="mechanical", binary=binary)
            holes = holes_of(skeleton)
            type_holes = type_holes_of(skeleton)
            fn_holes = fn_holes_of(skeleton)
            record["holes"] = [h["id"] for h in holes]
            record["type_holes"] = [th["id"] for th in type_holes]
            record["fn_holes"] = [fh["id"] for fh in fn_holes]
            if holes or type_holes or fn_holes:
                record["status"] = "needs_fill"
                records.append(record)
                continue
            lint = lint_filled(skeleton, skeleton)
            record["lint"] = lint
            traces = collect_traces(
                skeleton,
                native_runs=native_runs,
                miri_seeds=miri_seeds,
                calls_dir=case_dir / "calls",
            )
            aggregate = conform_all(program, traces, binary=binary)
            record["traces"] = aggregate
            record["traces_raw"] = [t.__dict__ for t in traces]
            expected = native_runs + miri_seeds
            record["status"] = (
                "ready"
                if aggregate["conformant"] == expected
                and aggregate["violation"] == 0
                and lint["ok"]
                else "review"
            )
        except Exception as exc:  # noqa: BLE001
            record["status"] = "error"
            record["error"] = f"{type(exc).__name__}: {exc}"
        records.append(record)
    payload = {
        "schema_version": "conformance-v1",
        "binary_sha256": binary_sha,
        "git_rev": git_rev,
        "cases": records,
    }
    (out / "CONFORMANCE.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (out / "CONFORMANCE.md").write_text(render_conformance_md(payload), encoding="utf-8")
    return payload
