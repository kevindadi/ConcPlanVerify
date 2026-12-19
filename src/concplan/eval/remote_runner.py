"""Resilient remote-server experiment runner with timeouts, retries, structured logging, and resume.

Design guarantees:
- Zero hardcoded URLs, API keys, or model IDs — everything resolves from env vars at runtime.
- Secret redaction on every log line, event JSONL record, error string, and LLM trace.
- Per-cell subprocess isolation with hard wall-clock timeout and process-group cleanup.
- Atomic checkpointing (``record.json.tmp`` -> ``os.replace``), ``--resume``, and ``--retry-failed``.
- Graceful ``SIGINT``/``SIGTERM`` shutdown marking the run ``interrupted_resumable``.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.concir_client import ConcirClient
from ..core.env import load_dotenv, redact_secrets, resolve_env_value
from ..core.json_utils import extract_json, sha256_file, sha256_text, write_json
from ..core.llm import LlmError, create_llm_client
from ..core.llm_trace import LlmTraceRecorder
from ..core.models import ModelConfig
from ..core.prompts import scir_generation_system_prompt
from ..core.providers import CandidateRequest, LlmCandidateProvider
from ..core.toolchain import find_concir_backend, find_spn
from ..planning.workflow import create_plan
from .benchmark_catalog import PROMPT_TRANSFORM_VERSION, load_v8_examples_catalog
from .experiment_matrix import (
    ARMS_BY_ID,
    enumerate_experiment_matrix,
    validate_matrix_fairness,
)
from .frozen_evaluator import (
    EVALUATOR_VERSION,
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
)
from .offline_runner import _task_fixtures, r4_task_fixtures

RETRYABLE_FAILURE_CATEGORIES = frozenset(
    {
        "cell_timeout",
        "timeout",
        "rate_limit",
        "server_error",
        "network_error",
        "interrupted",
    }
)

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slug(value: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(value or "").strip()).strip("_")
    return cleaned[:96] or "cell"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def _sanitize_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        return {str(k): _sanitize_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_obj(x) for x in value]
    if isinstance(value, tuple):
        return [_sanitize_obj(x) for x in value]
    return value


@dataclass(frozen=True)
class TimeoutConfig:
    request_timeout_s: float = 180.0
    total_request_timeout_s: float = 420.0
    cell_timeout_s: float = 900.0
    concir_timeout_s: float = 120.0


@dataclass(frozen=True)
class RetryConfig:
    max_retries: int = 3
    backoff_base_s: float = 1.5
    backoff_max_s: float = 30.0
    max_intent_rounds: int = 3
    max_scir_rounds: int = 4


@dataclass(frozen=True)
class RemoteModelSpec:
    alias: str
    model_id_env: str
    provider: str  # "responses" | "anthropic" | "chat_completions"
    auth_mode: str | None = None
    reasoning_effort: str | None = None
    thinking_enabled: bool = False
    endpoint_path: str | None = None
    max_tokens: int = 4096

    @classmethod
    def parse_cli_spec(cls, spec: str) -> "RemoteModelSpec":
        """Parse ``alias:MODEL_ENV_VAR:protocol[:auth_mode]``."""
        parts = [p.strip() for p in spec.split(":")]
        if len(parts) < 3 or len(parts) > 4:
            raise ValueError(
                f"invalid --model-spec {spec!r}; expected alias:ENV_VAR:protocol[:auth_mode]"
            )
        alias, env_var, proto = parts[0], parts[1], parts[2]
        auth_mode = parts[3] if len(parts) == 4 and parts[3] else None
        if not alias or not env_var or not proto:
            raise ValueError(f"invalid empty field in --model-spec {spec!r}")
        return cls(alias=alias, model_id_env=env_var, provider=proto, auth_mode=auth_mode)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RemoteModelSpec":
        return cls(
            alias=str(raw["alias"]),
            model_id_env=str(raw["model_id_env"]),
            provider=str(raw["provider"]),
            auth_mode=str(raw["auth_mode"]).strip() if raw.get("auth_mode") else None,
            reasoning_effort=str(raw["reasoning_effort"]).strip() if raw.get("reasoning_effort") else None,
            thinking_enabled=bool(raw.get("thinking_enabled", False)),
            endpoint_path=str(raw["endpoint_path"]).strip() if raw.get("endpoint_path") else None,
            max_tokens=int(raw.get("max_tokens", 4096)),
        )


@dataclass(frozen=True)
class RemoteExperimentConfig:
    schema: str = "concplan-remote-experiment/1"
    base_url_env: str = "CONCPLAN_BASE_URL"
    api_key_env: str = "CONCPLAN_API_KEY"
    models: tuple[RemoteModelSpec, ...] = ()
    task_suite: str = "r4_fixtures"  # "r4_fixtures" | "r3_fixtures" | "v8_examples"
    task_ids: tuple[str, ...] = ()
    arms: tuple[str, ...] = ("A0_direct_gen", "A5_v8_full")
    reps: int = 1
    min_free_disk_gb: float = 2.0
    max_consecutive_failures: int = 6
    timeouts: TimeoutConfig = field(default_factory=TimeoutConfig)
    retries: RetryConfig = field(default_factory=RetryConfig)
    tool_version: str = "v8-r4"
    data_source_kind: str = "remote_live_api"

    @classmethod
    def from_json_file(cls, path: Path | str) -> "RemoteExperimentConfig":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        t_raw = dict(raw.get("timeouts") or {})
        r_raw = dict(raw.get("retries") or {})
        models = tuple(RemoteModelSpec.from_dict(m) for m in (raw.get("models") or []))
        return cls(
            schema=str(raw.get("schema") or "concplan-remote-experiment/1"),
            base_url_env=str(raw.get("base_url_env") or "CONCPLAN_BASE_URL"),
            api_key_env=str(raw.get("api_key_env") or "CONCPLAN_API_KEY"),
            models=models,
            task_suite=str(raw.get("task_suite") or "r4_fixtures"),
            task_ids=tuple(str(t) for t in (raw.get("task_ids") or [])),
            arms=tuple(str(a) for a in (raw.get("arms") or ["A0_direct_gen", "A5_v8_full"])),
            reps=max(1, int(raw.get("reps", 1))),
            min_free_disk_gb=float(raw.get("min_free_disk_gb", 2.0)),
            max_consecutive_failures=max(1, int(raw.get("max_consecutive_failures", 6))),
            timeouts=TimeoutConfig(
                request_timeout_s=float(t_raw.get("request_timeout_s", 180.0)),
                total_request_timeout_s=float(t_raw.get("total_request_timeout_s", 420.0)),
                cell_timeout_s=float(t_raw.get("cell_timeout_s", 900.0)),
                concir_timeout_s=float(t_raw.get("concir_timeout_s", 120.0)),
            ),
            retries=RetryConfig(
                max_retries=max(0, int(r_raw.get("max_retries", 3))),
                backoff_base_s=max(0.0, float(r_raw.get("backoff_base_s", 1.5))),
                backoff_max_s=max(0.0, float(r_raw.get("backoff_max_s", 30.0))),
                max_intent_rounds=max(1, int(r_raw.get("max_intent_rounds", 3))),
                max_scir_rounds=max(1, int(r_raw.get("max_scir_rounds", 4))),
            ),
            tool_version=str(raw.get("tool_version") or "v8-r4"),
            data_source_kind=str(raw.get("data_source_kind") or "remote_live_api"),
        )


class RunLogger:
    """Thread/process-safe flushed logger writing both ``run.log`` and ``events.jsonl``."""

    def __init__(self, out_dir: Path, run_id: str) -> None:
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.log_path = out_dir / "run.log"
        self.events_path = out_dir / "events.jsonl"

    def log(self, level: str, event: str, message: str = "", **fields: Any) -> dict[str, Any]:
        ts = _utc_now_iso()
        safe_msg = redact_secrets(message)
        safe_fields = _sanitize_obj(fields)
        rec: dict[str, Any] = {
            "timestamp_utc": ts,
            "run_id": self.run_id,
            "level": level.upper(),
            "event": event,
            "message": safe_msg,
            **safe_fields,
        }
        line = f"[{ts}] [{level.upper()}] [{event}] {safe_msg}"
        if safe_fields:
            line += " " + json.dumps(safe_fields, ensure_ascii=False, sort_keys=True)
        with self.events_path.open("a", encoding="utf-8") as ef:
            ef.write(json.dumps(rec, ensure_ascii=False) + "\n")
            ef.flush()
        with self.log_path.open("a", encoding="utf-8") as lf:
            lf.write(line + "\n")
            lf.flush()
        print(line, flush=True)
        return rec


def load_task_suite(
    suite: str,
    *,
    task_ids: tuple[str, ...] = (),
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Load selected task suite without exposing evaluator contracts to generators."""

    if suite == "r4_fixtures":
        tasks = [
            {
                "task_id": t["task_id"],
                "nl_spec": t["nl_spec"],
                "clauses": dict(t["clauses"]),
                "frozen_contract": copy.deepcopy(t["frozen_contract"]),
                "contract_version": t.get("contract_version", "r4_v1"),
            }
            for t in r4_task_fixtures()
        ]
    elif suite == "r3_fixtures":
        tasks = [
            {
                "task_id": t["task_id"],
                "nl_spec": t["nl_spec"],
                "clauses": dict(t["clauses"]),
                "frozen_contract": copy.deepcopy(t["frozen_contract"]),
                "contract_version": t.get("contract_version", "r3_v1"),
            }
            for t in _task_fixtures()
        ]
    elif suite == "v8_examples":
        root = repo_root or Path(__file__).resolve().parents[3]
        cat = load_v8_examples_catalog(root)
        tasks = []
        for entry in cat["tasks"]:
            spec_path = root / entry["source_ref"]
            nl_spec = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else ""
            tasks.append(
                {
                    "task_id": entry["task_id"],
                    "nl_spec": nl_spec,
                    "clauses": None,
                    "frozen_contract": None,
                    "contract_version": None,
                }
            )
    else:
        raise ValueError(f"unsupported task_suite {suite!r}; expected r4_fixtures, r3_fixtures, or v8_examples")

    if task_ids:
        wanted = set(task_ids)
        tasks = [t for t in tasks if t["task_id"] in wanted]
        found = {t["task_id"] for t in tasks}
        missing = sorted(wanted - found)
        if missing:
            raise ValueError(f"unknown task_id(s) for suite {suite!r}: {missing}")
    return tasks


def build_model_config(cfg: RemoteExperimentConfig, spec: RemoteModelSpec) -> ModelConfig:
    """Create a ``ModelConfig`` referencing env vars only (never hardcoding values)."""
    return ModelConfig(
        name=spec.alias,
        provider=spec.provider,
        model_id="",
        api_key_env=cfg.api_key_env,
        base_url="",
        reasoning_effort=spec.reasoning_effort,
        thinking_enabled=spec.thinking_enabled,
        base_url_env=cfg.base_url_env,
        model_id_env=spec.model_id_env,
        auth_mode=spec.auth_mode,
        endpoint_path=spec.endpoint_path,
        max_tokens=spec.max_tokens,
    )


def _disk_free_gb(path: Path) -> float:
    probe = path if path.exists() else path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    return round(usage.free / (1024 ** 3), 2)


def run_preflight(
    cfg: RemoteExperimentConfig,
    *,
    out_dir: Path,
    logger: RunLogger,
    probe_models: bool = False,
    request_fn: Any | None = None,
) -> dict[str, Any]:
    """Validate env vars (names only), disk space, binaries, and optionally ping each model."""

    env_status: dict[str, bool] = {}
    base_val, _ = resolve_env_value(cfg.base_url_env)
    key_val, _ = resolve_env_value(cfg.api_key_env)
    env_status[cfg.base_url_env] = bool(base_val)
    env_status[cfg.api_key_env] = bool(key_val)
    for m in cfg.models:
        mv, _ = resolve_env_value(m.model_id_env)
        env_status[m.model_id_env] = bool(mv)

    missing_envs = sorted(k for k, ok in env_status.items() if not ok)
    free_gb = _disk_free_gb(out_dir)
    disk_ok = free_gb >= cfg.min_free_disk_gb

    concir_bin = find_concir_backend()
    spn_bin = find_spn()
    bins = {
        "concir_backend": {
            "path": str(concir_bin) if concir_bin else None,
            "exists": bool(concir_bin and concir_bin.is_file()),
            "sha256": sha256_file(concir_bin) if (concir_bin and concir_bin.is_file()) else None,
        },
        "spn": {
            "path": str(spn_bin) if spn_bin else None,
            "exists": bool(spn_bin and spn_bin.is_file()),
            "sha256": sha256_file(spn_bin) if (spn_bin and spn_bin.is_file()) else None,
        },
    }

    probes: dict[str, Any] = {}
    if probe_models and not missing_envs:
        for spec in cfg.models:
            t0 = time.monotonic()
            try:
                mc = build_model_config(cfg, spec)
                client = create_llm_client(
                    mc,
                    timeout=min(cfg.timeouts.request_timeout_s, 30.0),
                    total_timeout=min(cfg.timeouts.total_request_timeout_s, 60.0),
                    max_retries=1,
                    backoff_base=cfg.retries.backoff_base_s,
                    backoff_max=cfg.retries.backoff_max_s,
                    request_fn=request_fn,
                )
                txt, usage = client.chat(
                    "Reply with exactly OK.",
                    "ping",
                    temperature=0.0,
                    max_tokens=16,
                )
                probes[spec.alias] = {
                    "ok": True,
                    "provider": spec.provider,
                    "model_id_env": spec.model_id_env,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "reply_preview": txt.strip()[:40],
                    "input_tokens": usage.get("input_tokens"),
                    "output_tokens": usage.get("output_tokens"),
                    "request_id": usage.get("request_id"),
                }
                logger.log(
                    "INFO",
                    "preflight_probe_ok",
                    f"model {spec.alias} ({spec.provider}) responded",
                    **probes[spec.alias],
                )
            except Exception as exc:  # noqa: BLE001
                err_kind = exc.kind if isinstance(exc, LlmError) else type(exc).__name__
                probes[spec.alias] = {
                    "ok": False,
                    "provider": spec.provider,
                    "model_id_env": spec.model_id_env,
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "error_kind": err_kind,
                    "error": redact_secrets(str(exc)),
                }
                logger.log(
                    "ERROR",
                    "preflight_probe_fail",
                    f"model {spec.alias} ({spec.provider}) failed",
                    **probes[spec.alias],
                )

    ok = (not missing_envs) and bool(bins["concir_backend"]["exists"]) and all(
        p.get("ok", False) for p in probes.values()
    )
    report = {
        "schema": "concplan-remote-preflight/1",
        "timestamp_utc": _utc_now_iso(),
        "ok": ok,
        "disk_free_gb": free_gb,
        "min_free_disk_gb": cfg.min_free_disk_gb,
        "disk_ok": disk_ok,
        "env_vars_present": env_status,
        "missing_env_vars": missing_envs,
        "binaries": bins,
        "model_probes": probes,
    }
    _atomic_write_json(out_dir / "preflight.json", report)
    if not disk_ok:
        logger.log("WARN", "disk_low", f"free disk {free_gb} GB < {cfg.min_free_disk_gb} GB")
    if missing_envs:
        logger.log("WARN", "env_missing", f"missing env vars: {missing_envs}")
    return report


def _cell_id(task_id: str, model_alias: str, arm_id: str, rep: int) -> str:
    return _slug(f"{task_id}__{model_alias}__{arm_id}__r{rep}")


def _terminate_process_group(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=10,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _build_manifest(
    cfg: RemoteExperimentConfig,
    tasks: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, FrozenEvaluationSpec]]:
    eval_specs: dict[str, FrozenEvaluationSpec] = {}
    task_protocols: dict[str, dict[str, Any]] = {}
    for t in tasks:
        if t.get("frozen_contract") and t.get("clauses"):
            es = FrozenEvaluationSpec(
                task_id=t["task_id"],
                frozen_contract=t["frozen_contract"],
                requirements_clauses=t["clauses"],
            )
            eval_specs[t["task_id"]] = es
            task_protocols[t["task_id"]] = {
                "eval_spec_sha256": es.eval_spec_sha256,
                "contract_sha256": es.contract_sha256,
            }
    catalog = {
        "catalog_id": f"remote_{cfg.task_suite}",
        "tasks": [{"task_id": t["task_id"]} for t in tasks],
    }
    manifest = enumerate_experiment_matrix(
        catalog=catalog,
        models=[m.alias for m in cfg.models],
        arms=list(cfg.arms),
        reps=cfg.reps,
        task_protocols=task_protocols or None,
    )
    return manifest, eval_specs


def execute_single_cell_worker(job_path: Path | str) -> int:
    """Execute exactly one isolated experiment cell and atomically write ``record.json``."""

    jp = Path(job_path).resolve()
    job = json.loads(jp.read_text(encoding="utf-8"))
    cell_dir = Path(job["cell_dir"]).resolve()
    cell_dir.mkdir(parents=True, exist_ok=True)
    record_path = cell_dir / "record.json"

    env_file = job.get("env_file")
    if env_file and Path(env_file).is_file():
        load_dotenv(env_file, override=True)

    cfg = RemoteExperimentConfig.from_json_file(job["config_path"])
    spec = RemoteModelSpec.from_dict(job["model_spec"])
    task = dict(job["task"])
    arm_id = str(job["arm_id"])
    rep = int(job["rep"])
    cid = str(job["cell_id"])
    started = time.monotonic()
    trace_dir = cell_dir / "llm_trace"
    recorder = LlmTraceRecorder(trace_dir)

    concir_bin = find_concir_backend()
    if concir_bin is None or not concir_bin.is_file():
        rec = _error_record(
            cid=cid,
            cfg=cfg,
            spec=spec,
            task=task,
            arm_id=arm_id,
            rep=rep,
            category="missing_concir_backend",
            error="concir-backend binary not found on server",
            wall_ms=int((time.monotonic() - started) * 1000),
            trace_dir=trace_dir,
        )
        _atomic_write_json(record_path, rec)
        return 0

    client = ConcirClient(
        concir_bin,
        workdir=cell_dir / "concir_calls",
        timeout=cfg.timeouts.concir_timeout_s,
    )

    eval_spec: FrozenEvaluationSpec | None = None
    if task.get("frozen_contract") and task.get("clauses"):
        eval_spec = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=task["frozen_contract"],
            requirements_clauses=task["clauses"],
        )

    arm_spec = ARMS_BY_ID.get(arm_id)
    budget_cap = dict(arm_spec.budget_policy) if arm_spec else {"max_model_calls": 8}
    gen_in = GeneratorTaskInput(
        task_id=task["task_id"],
        requirements_text=task["nl_spec"],
        budget_cap=budget_cap,
        allowed_feedback_channels=list(arm_spec.generation_feedback_channels) if arm_spec else [],
        tool_version=cfg.tool_version,
        prompt_transform_version=PROMPT_TRANSFORM_VERSION,
    )

    try:
        mc = build_model_config(cfg, spec)
        llm = create_llm_client(
            mc,
            timeout=cfg.timeouts.request_timeout_s,
            total_timeout=cfg.timeouts.total_request_timeout_s,
            max_retries=cfg.retries.max_retries,
            backoff_base=cfg.retries.backoff_base_s,
            backoff_max=cfg.retries.backoff_max_s,
        )
    except Exception as exc:  # noqa: BLE001
        cat = exc.kind if isinstance(exc, LlmError) else "config_error"
        rec = _error_record(
            cid=cid,
            cfg=cfg,
            spec=spec,
            task=task,
            arm_id=arm_id,
            rep=rep,
            category=cat,
            error=redact_secrets(str(exc)),
            wall_ms=int((time.monotonic() - started) * 1000),
            trace_dir=trace_dir,
            eval_spec=eval_spec,
        )
        _atomic_write_json(record_path, rec)
        return 0

    cand_cir: dict[str, Any] | None = None
    method_accepted = False
    control_note = ""
    err_category: str | None = None
    err_message: str | None = None

    try:
        if arm_id == "A0_direct_gen":
            traced_llm = recorder.wrap_client(llm, provider=spec.provider, model_id=mc.model_id if mc.model_id else spec.model_id_env)
            sys_p = scir_generation_system_prompt()
            user_p = f"Produce a valid ConcIR JSON program for the requirement below. Reply with JSON only.\n\n{task['nl_spec']}"
            with recorder.stage_context("a0_direct_gen", 1):
                raw_text, _usage = traced_llm.chat(sys_p, user_p, temperature=0.0, max_tokens=spec.max_tokens)
            try:
                parsed = json.loads(extract_json(raw_text))
                if isinstance(parsed, dict) and "modules" in parsed:
                    cand_cir = parsed
                    method_accepted = True
                    control_note = "direct_emitted"
                    recorder.attach_last_verifier_outcome(status="emitted", stage="a0_direct_gen")
                else:
                    err_category = "schema_error"
                    err_message = "A0 output missing 'modules'"
                    control_note = "direct_schema_error"
                    recorder.attach_last_verifier_outcome(status="schema_error", feedback=err_message, stage="a0_direct_gen")
            except Exception as exc:  # noqa: BLE001
                err_category = "parse_error"
                err_message = f"A0 JSON parse error: {exc}"
                control_note = "direct_parse_error"
                recorder.attach_last_verifier_outcome(status="parse_error", feedback=err_message, stage="a0_direct_gen")
        else:
            skip_explore = arm_id == "A6_v8_no_explore"
            allow_req = arm_id == "A7_v8_no_req_preservation"
            strip_loc = arm_id == "A8_v8_no_localization"
            do_approve = (not skip_explore) and (not allow_req)
            do_unattended = not allow_req

            traced_llm = recorder.wrap_client(llm, provider=spec.provider, model_id=spec.model_id_env)
            bundle = create_plan(
                task["nl_spec"],
                client=client,
                out_dir=cell_dir / "plan",
                llm_client=traced_llm,
                model_config=mc.resolve_runtime(),
                max_intent_rounds=cfg.retries.max_intent_rounds,
                max_scir_rounds=cfg.retries.max_scir_rounds,
                max_replan_rounds=0,
                enable_deterministic_repair=False,
                no_por=False,
                approve=do_approve,
                allow_requirement_change=allow_req,
                unattended=do_unattended,
                strip_localization_feedback=strip_loc,
                skip_explore=skip_explore,
            )
            cand_cir = copy.deepcopy(bundle.effective_cir())
            req_changed = bool((bundle.requirement_diff or {}).get("requires_user_approval", False))
            if skip_explore:
                method_accepted = bundle.proof_summary.status == "CHECK_ONLY_NO_EXPLORE"
                control_note = f"check_only:{bundle.proof_summary.status}"
            elif allow_req:
                exp_acc = str(bundle.proof_summary.status).upper() == "PASS" and bool(bundle.proof_summary.complete)
                method_accepted = exp_acc and not req_changed
                control_note = f"plan_isolated_a7:{bundle.proof_summary.status}"
            else:
                method_accepted = bool(bundle.approved) and not bool(bundle.needs_plan_reapproval)
                control_note = f"plan:{bundle.proof_summary.status}"
    except LlmError as exc:
        err_category = exc.kind
        err_message = redact_secrets(str(exc))
        control_note = f"llm_error:{exc.kind}"
    except Exception as exc:  # noqa: BLE001
        err_category = "pipeline_error"
        err_message = redact_secrets(str(exc))
        control_note = "pipeline_error"

    total_in = sum(c.input_tokens or 0 for c in recorder.calls)
    total_out = sum(c.output_tokens or 0 for c in recorder.calls)
    consumption = {
        "calls": len(recorder.calls),
        "input_tokens": total_in,
        "output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "wall_ms": int((time.monotonic() - started) * 1000),
    }

    if eval_spec is not None:
        ev = FrozenEvaluator(evaluator_version=EVALUATOR_VERSION)
        rec = ev.evaluate_cir_candidate(
            arm_id=arm_id,
            model_id=spec.alias,
            gen_input=gen_in,
            eval_spec=eval_spec,
            candidate_cir=cand_cir,
            method_accepted=method_accepted,
            actual_consumption=consumption,
            client=client,
            data_source_kind=cfg.data_source_kind,
            tool_version=cfg.tool_version,
        )
    else:
        rec = {
            "task_id": task["task_id"],
            "arm_id": arm_id,
            "model_id": spec.alias,
            "data_source_kind": cfg.data_source_kind,
            "tool_version": cfg.tool_version,
            "evaluator_version": EVALUATOR_VERSION,
            "contract_sha256": None,
            "eval_spec_sha256": None,
            "budget_cap": budget_cap,
            "actual_consumption": consumption,
            "method_accepted": method_accepted,
            "emitted_candidate": cand_cir is not None,
            "evaluator_status": "pass" if method_accepted else (err_category or "fail"),
            "evaluable": False,
        }

    rec.update(
        {
            "cell_id": cid,
            "rep": rep,
            "provider": spec.provider,
            "model_id_env": spec.model_id_env,
            "control_outcome": control_note,
            "failure_category": err_category or rec.get("failure_category"),
            "error": err_message,
            "retryable": bool(err_category in RETRYABLE_FAILURE_CATEGORIES),
            "wall_ms": int((time.monotonic() - started) * 1000),
            "timestamp_utc": _utc_now_iso(),
            "trace_summary_path": str(trace_dir / "trace_summary.json"),
            "gen_input_sha256": sha256_text(
                json.dumps(gen_in.as_dict(), sort_keys=True, separators=(",", ":"))
            ),
        }
    )
    _atomic_write_json(record_path, _sanitize_obj(rec))
    return 0


def _error_record(
    *,
    cid: str,
    cfg: RemoteExperimentConfig,
    spec: RemoteModelSpec,
    task: dict[str, Any],
    arm_id: str,
    rep: int,
    category: str,
    error: str,
    wall_ms: int,
    trace_dir: Path,
    eval_spec: FrozenEvaluationSpec | None = None,
) -> dict[str, Any]:
    arm_spec = ARMS_BY_ID.get(arm_id)
    return {
        "cell_id": cid,
        "task_id": task["task_id"],
        "arm_id": arm_id,
        "model_id": spec.alias,
        "rep": rep,
        "provider": spec.provider,
        "model_id_env": spec.model_id_env,
        "data_source_kind": cfg.data_source_kind,
        "tool_version": cfg.tool_version,
        "evaluator_version": EVALUATOR_VERSION,
        "contract_sha256": eval_spec.contract_sha256 if eval_spec else None,
        "eval_spec_sha256": eval_spec.eval_spec_sha256 if eval_spec else None,
        "budget_cap": dict(arm_spec.budget_policy) if arm_spec else {},
        "actual_consumption": {"calls": 0, "input_tokens": 0, "output_tokens": 0, "wall_ms": wall_ms},
        "method_accepted": False,
        "emitted_candidate": False,
        "evaluator_status": "error",
        "failure_category": category,
        "retryable": category in RETRYABLE_FAILURE_CATEGORIES,
        "evaluable": False,
        "rf_all_contribution": 0.0 if eval_spec else None,
        "delivery_lower_bound": 0.0,
        "error": redact_secrets(error),
        "wall_ms": wall_ms,
        "timestamp_utc": _utc_now_iso(),
        "trace_summary_path": str(trace_dir / "trace_summary.json"),
    }


def run_experiment(
    cfg: RemoteExperimentConfig,
    *,
    out_dir: Path | str,
    run_id: str | None = None,
    env_file: Path | str | None = None,
    dry_run: bool = False,
    preflight_only: bool = False,
    resume: bool = False,
    retry_failed: bool = False,
    worker_script: Path | None = None,
    probe_request_fn: Any | None = None,
) -> dict[str, Any]:
    """Coordinate a resilient multi-model/arm remote experiment with checkpointing & logs."""

    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    rid = run_id or dest.name
    logger = RunLogger(dest, rid)

    if env_file and Path(env_file).is_file():
        load_dotenv(env_file, override=True)
        logger.log("INFO", "env_loaded", f"loaded env file {Path(env_file).name} (values hidden)")

    tasks = load_task_suite(cfg.task_suite, task_ids=cfg.task_ids)
    manifest, eval_specs = _build_manifest(cfg, tasks)
    _atomic_write_json(dest / "matrix_manifest.json", manifest)
    cfg_snapshot_path = dest / "effective_config.json"
    _atomic_write_json(cfg_snapshot_path, asdict(cfg))

    logger.log(
        "INFO",
        "run_start",
        f"run_id={rid} suite={cfg.task_suite} planned_cells={manifest['planned_cells']} dry_run={dry_run} preflight_only={preflight_only} resume={resume}",
    )

    preflight = run_preflight(
        cfg,
        out_dir=dest,
        logger=logger,
        probe_models=preflight_only,
        request_fn=probe_request_fn,
    )

    if dry_run or preflight_only:
        summary = {
            "schema": "concplan-remote-summary/1",
            "run_id": rid,
            "status": "preflight_ok" if (preflight_only and preflight["ok"]) else ("dry_run" if dry_run else "preflight_failed"),
            "planned_cells": manifest["planned_cells"],
            "completed_cells": 0,
            "preflight_ok": preflight["ok"],
            "missing_env_vars": preflight["missing_env_vars"],
            "disk_free_gb": preflight["disk_free_gb"],
            "timestamp_utc": _utc_now_iso(),
        }
        _atomic_write_json(dest / "summary.json", summary)
        return summary

    if preflight["missing_env_vars"]:
        logger.log("ERROR", "abort_missing_env", f"cannot start live run; missing env vars: {preflight['missing_env_vars']}")
        summary = {
            "schema": "concplan-remote-summary/1",
            "run_id": rid,
            "status": "failed_preflight",
            "planned_cells": manifest["planned_cells"],
            "completed_cells": 0,
            "missing_env_vars": preflight["missing_env_vars"],
            "timestamp_utc": _utc_now_iso(),
        }
        _atomic_write_json(dest / "summary.json", summary)
        return summary

    if not preflight["binaries"]["concir_backend"]["exists"]:
        logger.log("ERROR", "abort_missing_binary", "concir-backend binary unavailable")
        summary = {
            "schema": "concplan-remote-summary/1",
            "run_id": rid,
            "status": "failed_preflight",
            "planned_cells": manifest["planned_cells"],
            "completed_cells": 0,
            "error": "concir-backend binary unavailable",
            "timestamp_utc": _utc_now_iso(),
        }
        _atomic_write_json(dest / "summary.json", summary)
        return summary

    stop_flag = {"requested": False}

    def _on_signal(signum: int, _frame: Any) -> None:
        stop_flag["requested"] = True
        logger.log("WARN", "signal_received", f"received signal {signum}; finishing current step and saving checkpoint")

    prev_int = signal.signal(signal.SIGINT, _on_signal)
    prev_term = signal.signal(signal.SIGTERM, _on_signal) if hasattr(signal, "SIGTERM") else None

    task_by_id = {t["task_id"]: t for t in tasks}
    model_by_alias = {m.alias: m for m in cfg.models}
    script_path = worker_script or (Path(__file__).resolve().parents[3] / "scripts" / "run_remote_experiment.py")

    records: list[dict[str, Any]] = []
    skipped_resumed = 0
    consecutive_failures = 0
    run_status = "completed"

    try:
        for cell in manifest["cells"]:
            if stop_flag["requested"]:
                run_status = "interrupted_resumable"
                break

            task_id = cell["task_id"]
            model_alias = cell["model_id"]
            arm_id = cell["arm_id"]
            rep = int(cell["rep"])
            cid = _cell_id(task_id, model_alias, arm_id, rep)
            cell_dir = dest / "cells" / cid
            record_path = cell_dir / "record.json"

            if resume and record_path.is_file():
                existing = json.loads(record_path.read_text(encoding="utf-8"))
                prev_cat = str(existing.get("failure_category") or "")
                should_retry = retry_failed and (prev_cat in RETRYABLE_FAILURE_CATEGORIES or bool(existing.get("retryable")))
                if not should_retry:
                    records.append(existing)
                    skipped_resumed += 1
                    logger.log("INFO", "cell_skipped_resume", f"resumed existing {cid}", cell_id=cid, status=existing.get("evaluator_status"))
                    continue

            cell_dir.mkdir(parents=True, exist_ok=True)
            job_path = cell_dir / "job.json"
            _atomic_write_json(
                job_path,
                {
                    "cell_id": cid,
                    "cell_dir": str(cell_dir),
                    "config_path": str(cfg_snapshot_path),
                    "env_file": str(Path(env_file).resolve()) if env_file else None,
                    "task": task_by_id[task_id],
                    "model_spec": asdict(model_by_alias[model_alias]),
                    "arm_id": arm_id,
                    "rep": rep,
                },
            )
            logger.log("INFO", "cell_start", f"starting {cid}", cell_id=cid, task_id=task_id, model=model_alias, arm=arm_id, rep=rep)
            t0 = time.monotonic()

            cmd = [sys.executable, "-B", "-X", "utf8", str(script_path), "--worker-cell", str(job_path)]
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                popen_kwargs["start_new_session"] = True

            proc = subprocess.Popen(cmd, **popen_kwargs)
            timed_out = False
            try:
                _stdout, stderr = proc.communicate(timeout=cfg.timeouts.cell_timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_process_group(proc)
                try:
                    _stdout, stderr = proc.communicate(timeout=5)
                except Exception:  # noqa: BLE001
                    stderr = ""

            wall_ms = int((time.monotonic() - t0) * 1000)
            if timed_out:
                rec = _error_record(
                    cid=cid,
                    cfg=cfg,
                    spec=model_by_alias[model_alias],
                    task=task_by_id[task_id],
                    arm_id=arm_id,
                    rep=rep,
                    category="cell_timeout",
                    error=f"cell subprocess exceeded timeout ({cfg.timeouts.cell_timeout_s}s)",
                    wall_ms=wall_ms,
                    trace_dir=cell_dir / "llm_trace",
                    eval_spec=eval_specs.get(task_id),
                )
                _atomic_write_json(record_path, rec)
                logger.log("ERROR", "cell_timeout", f"{cid} timed out", cell_id=cid, wall_ms=wall_ms)
            elif not record_path.is_file():
                rec = _error_record(
                    cid=cid,
                    cfg=cfg,
                    spec=model_by_alias[model_alias],
                    task=task_by_id[task_id],
                    arm_id=arm_id,
                    rep=rep,
                    category="worker_crash",
                    error=f"worker exited rc={proc.returncode} without writing record.json: {redact_secrets((stderr or '')[-500:])}",
                    wall_ms=wall_ms,
                    trace_dir=cell_dir / "llm_trace",
                    eval_spec=eval_specs.get(task_id),
                )
                _atomic_write_json(record_path, rec)
                logger.log("ERROR", "cell_crash", f"{cid} crashed rc={proc.returncode}", cell_id=cid, wall_ms=wall_ms)
            else:
                rec = json.loads(record_path.read_text(encoding="utf-8"))
                logger.log(
                    "INFO" if rec.get("evaluator_status") not in ("error", "tool_error") else "WARN",
                    "cell_done",
                    f"finished {cid}",
                    cell_id=cid,
                    status=rec.get("evaluator_status"),
                    rf=rec.get("clause_rf"),
                    failure_category=rec.get("failure_category"),
                    wall_ms=wall_ms,
                )

            records.append(rec)
            if rec.get("failure_category") in RETRYABLE_FAILURE_CATEGORIES | {"worker_crash", "auth_error", "config_error"}:
                consecutive_failures += 1
                if consecutive_failures >= cfg.max_consecutive_failures:
                    run_status = "aborted_circuit_breaker"
                    logger.log(
                        "ERROR",
                        "circuit_breaker",
                        f"aborting after {consecutive_failures} consecutive infrastructure failures",
                    )
                    break
            else:
                consecutive_failures = 0
    finally:
        signal.signal(signal.SIGINT, prev_int)
        if prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)

    results_path = dest / "results.jsonl"
    with results_path.open("w", encoding="utf-8") as rf:
        for r in records:
            rf.write(json.dumps(_sanitize_obj(r), ensure_ascii=False) + "\n")

    fairness: dict[str, Any] = {}
    if len(records) >= 2 and len({str(r.get("arm_id")) for r in records}) >= 2:
        fairness = validate_matrix_fairness(records, manifest=manifest)
        _atomic_write_json(dest / "fairness_check.json", fairness)

    summary = {
        "schema": "concplan-remote-summary/1",
        "run_id": rid,
        "status": run_status,
        "planned_cells": manifest["planned_cells"],
        "completed_cells": len(records),
        "skipped_resumed": skipped_resumed,
        "error_cells": sum(1 for r in records if r.get("evaluator_status") == "error"),
        "timeout_cells": sum(1 for r in records if r.get("failure_category") in ("cell_timeout", "timeout")),
        "fairness_comparable": fairness.get("comparable"),
        "timestamp_utc": _utc_now_iso(),
    }
    _atomic_write_json(dest / "summary.json", summary)
    logger.log("INFO", "run_end", f"run ended status={run_status}", **summary)
    return summary
