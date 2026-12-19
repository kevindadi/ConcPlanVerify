"""Offline multi-arm control-flow runner (A0_direct_gen, A5_v8_full, A6..A8) without network calls."""

from __future__ import annotations

import copy
import json
import tempfile
from pathlib import Path
from typing import Any

from ..core.concir_client import ConcirClient
from ..core.json_utils import sha256_text
from ..core.providers import CandidateRequest, CandidateResponse
from ..planning.workflow import create_plan
from .benchmark_catalog import PROMPT_TRANSFORM_VERSION
from .experiment_matrix import (
    ARMS_BY_ID,
    enumerate_experiment_matrix,
    paired_task_cluster_bootstrap,
    validate_matrix_fairness,
)
from .frozen_evaluator import (
    EVALUATOR_VERSION,
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
)
from .rust_clause_evaluator import evaluate_rust_crate_against_clauses

DEFAULT_OFFLINE_ARMS: tuple[str, ...] = (
    "A0_direct_gen",
    "A5_v8_full",
    "A6_v8_no_explore",
    "A7_v8_no_req_preservation",
    "A8_v8_no_localization",
)


def _common_scir_variants() -> dict[str, dict[str, Any]]:
    t1_safe_scir = {
        "program": "task_lock_order",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [
            {
                "name": "main",
                "provides": {"resources": ["a", "b"], "functions": ["main", "w1", "w2"]},
                "requires": {"resources": [], "functions": []},
                "resources": [
                    {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                ],
                "protection": [],
                "functions": [
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "spawn", "handle": "h1", "func": "w1"},
                            {"sid": "s2", "kind": "spawn", "handle": "h2", "func": "w2"},
                            {"sid": "s3", "kind": "join", "handle": "h1"},
                            {"sid": "s4", "kind": "join", "handle": "h2"},
                            {"sid": "s5", "kind": "return"},
                        ],
                    },
                    {
                        "name": "w1",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                            {"sid": "s2", "kind": "mutex_lock", "resource": "b"},
                            {"sid": "s3", "kind": "mutex_unlock", "resource": "b"},
                            {"sid": "s4", "kind": "mutex_unlock", "resource": "a"},
                            {"sid": "s5", "kind": "return"},
                        ],
                    },
                    {
                        "name": "w2",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                            {"sid": "s2", "kind": "mutex_lock", "resource": "b"},
                            {"sid": "s3", "kind": "mutex_unlock", "resource": "b"},
                            {"sid": "s4", "kind": "mutex_unlock", "resource": "a"},
                            {"sid": "s5", "kind": "return"},
                        ],
                    },
                ],
            }
        ],
    }
    t1_buggy_scir = copy.deepcopy(t1_safe_scir)
    t1_buggy_scir["modules"][0]["functions"][2]["body"][0]["resource"] = "b"
    t1_buggy_scir["modules"][0]["functions"][2]["body"][1]["resource"] = "a"
    t1_buggy_scir["modules"][0]["functions"][2]["body"][2]["resource"] = "a"
    t1_buggy_scir["modules"][0]["functions"][2]["body"][3]["resource"] = "b"

    t2_safe_scir = {
        "program": "task_channel_handshake",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [
            {
                "name": "main",
                "provides": {"resources": ["q"], "functions": ["main", "producer", "consumer"]},
                "requires": {"resources": [], "functions": []},
                "resources": [
                    {"name": "q", "kind": "sync", "type": "Channel", "mode": "Sync", "base": {"Int": [0, 10]}, "capacity": 1},
                ],
                "protection": [],
                "functions": [
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "spawn", "handle": "h1", "func": "producer"},
                            {"sid": "s2", "kind": "spawn", "handle": "h2", "func": "consumer"},
                            {"sid": "s3", "kind": "join", "handle": "h1"},
                            {"sid": "s4", "kind": "join", "handle": "h2"},
                            {"sid": "s5", "kind": "return"},
                        ],
                    },
                    {
                        "name": "producer",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "channel_send", "channel": "q", "value": "1"},
                            {"sid": "s2", "kind": "return"},
                        ],
                    },
                    {
                        "name": "consumer",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "channel_recv", "channel": "q", "dst": "_"},
                            {"sid": "s2", "kind": "return"},
                        ],
                    },
                ],
            }
        ],
    }
    t2_buggy_scir = copy.deepcopy(t2_safe_scir)
    t2_buggy_scir["modules"][0]["functions"][1]["body"] = [{"sid": "s1", "kind": "return"}]

    valid_md_tmpl = (
        "# {title}\n\n"
        "## Overview\nVerified offline plan.\n\n"
        "## Explicit Assumptions & Scope\n- Bounded workers.\n\n"
        "## Architecture & Sync Protocol\n```mermaid\nflowchart TD\n  A-->B\n```\n\n"
        "## Subtask Decomposition\n- T1, T2\n\n"
        "## Formal Verification Summary\n- Status: PASS\n"
    )
    return {
        "t1_safe": t1_safe_scir,
        "t1_buggy": t1_buggy_scir,
        "t2_safe": t2_safe_scir,
        "t2_buggy": t2_buggy_scir,
        "md_tmpl": valid_md_tmpl,
    }


def r2_legacy_task_fixtures() -> list[dict[str, Any]]:
    """Historical R2 (`r2_v1`) frozen task contracts retained strictly for baseline vacuity comparison."""
    scirs = _common_scir_variants()
    t1_contract = {
        "name": "task_lock_order",
        "properties": [
            {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
            {"id": "G2", "kind": "always_reachable", "goal": {"kind": "function_completed", "function": "main::w1"}, "req": ["G2"]},
        ],
    }
    t2_contract = {
        "name": "task_channel_handshake",
        "properties": [
            {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
            {"id": "G2", "kind": "always_reachable", "goal": {"kind": "function_completed", "function": "main::consumer"}, "req": ["G2"]},
        ],
    }
    return [
        {
            "task_id": "task_lock_order",
            "contract_version": "r2_v1",
            "nl_spec": "Two workers w1 and w2 safely acquire mutexes a and b without deadlock.",
            "clauses": {"G1": "Deadlock-free execution", "G2": "w1 reaches completion"},
            "frozen_contract": t1_contract,
            "buggy_scir": scirs["t1_buggy"],
            "safe_scir": scirs["t1_safe"],
            "plan_md": scirs["md_tmpl"].format(title="Two-worker ordered transfer"),
        },
        {
            "task_id": "task_channel_handshake",
            "contract_version": "r2_v1",
            "nl_spec": "Producer sends a value over channel q and consumer receives it cleanly.",
            "clauses": {"G1": "Deadlock-free execution", "G2": "consumer reaches completion"},
            "frozen_contract": t2_contract,
            "buggy_scir": scirs["t2_buggy"],
            "safe_scir": scirs["t2_safe"],
            "plan_md": scirs["md_tmpl"].format(title="Producer-consumer bounded channel"),
        },
    ]


def _task_fixtures() -> list[dict[str, Any]]:
    """R3 (`r3_v1`) multi-task fixtures with non-vacuous action/joint-hold obligations & isolated frozen specs."""
    scirs = _common_scir_variants()

    # Task 1: mutual exclusion order + explicit joint-hold obligation before completion per worker.
    t1_contract = {
        "name": "task_lock_order",
        "properties": [
            {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
            {
                "id": "G2",
                "kind": "always_reachable",
                "goal": {"kind": "function_completed", "function": "main::w1"},
                "non_vacuous": True,
                "req": ["G2"],
            },
            {
                "id": "G3",
                "kind": "before_completion",
                "witness": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                "completion": {"kind": "function_completed", "function": "main::w1"},
                "req": ["G3"],
            },
            {
                "id": "G4",
                "kind": "before_completion",
                "witness": {"kind": "holds_all", "function": "main::w2", "resources": ["main::a", "main::b"]},
                "completion": {"kind": "function_completed", "function": "main::w2"},
                "req": ["G4"],
            },
        ],
    }
    t1_intent = {
        "title": "Two-worker ordered joint transfer",
        "summary": "Workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.",
        "goals": [
            {"id": "G1", "category": "safety", "verifiable": True, "description": "Deadlock-free execution"},
            {"id": "G2", "category": "liveness", "verifiable": True, "description": "w1 always reaches completion"},
            {"id": "G3", "category": "safety", "verifiable": True, "description": "w1 acquires a and b jointly before completion"},
            {"id": "G4", "category": "safety", "verifiable": True, "description": "w2 acquires a and b jointly before completion"},
        ],
        "assumptions": [
            {"id": "A1", "dimension": "threads", "assumption": "Two bounded workers w1 and w2", "kind": "verification_bound"},
        ],
        "scope": {"out_of_scope": [], "assumptions": ["Two workers w1 and w2"]},
        "entities": {
            "roles": ["main::w1", "main::w2"],
            "resources": ["main::a", "main::b"],
            "resource_specs": [
                {"name": "main::a", "kind": "Mutex", "mode": "Sync"},
                {"name": "main::b", "kind": "Mutex", "mode": "Sync"},
            ],
            "domain_types": [],
        },
        "subtasks": [
            {"id": "T1", "name": "w1", "kind": "concurrent_role", "title": "Worker 1", "module": "main", "target_functions": ["main::w1"], "goals": ["G1", "G2", "G3"]},
            {"id": "T2", "name": "w2", "kind": "concurrent_role", "title": "Worker 2", "module": "main", "target_functions": ["main::w2"], "goals": ["G1", "G4"]},
        ],
        "requirement_mappings": [
            {"clause_id": "G1", "contract_property_id": "G1", "scir_targets": ["main::w1", "main::w2"]},
            {"clause_id": "G2", "contract_property_id": "G2", "scir_targets": ["main::w1"]},
            {"clause_id": "G3", "contract_property_id": "G3", "scir_targets": ["main::w1"]},
            {"clause_id": "G4", "contract_property_id": "G4", "scir_targets": ["main::w2"]},
        ],
        "contract": copy.deepcopy(t1_contract),
    }

    # Task 2: producer/consumer channel handshake + non-vacuous same-execution send -> recv action sequence.
    t2_contract = {
        "name": "task_channel_handshake",
        "properties": [
            {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
            {
                "id": "G2",
                "kind": "always_reachable",
                "goal": {"kind": "function_completed", "function": "main::consumer"},
                "non_vacuous": True,
                "req": ["G2"],
            },
            {
                "id": "G3",
                "kind": "action_sequence",
                "mode": "subsequence",
                "steps": [
                    {"op": "channel_send", "function": "main::producer", "resource": "main::q"},
                    {"op": "channel_recv", "function": "main::consumer", "resource": "main::q"},
                ],
                "req": ["G3"],
            },
        ],
    }
    t2_intent = {
        "title": "Producer-consumer bounded channel",
        "summary": "Producer sends a value over channel q; consumer receives it from q and completes.",
        "goals": [
            {"id": "G1", "category": "safety", "verifiable": True, "description": "Deadlock-free execution"},
            {"id": "G2", "category": "liveness", "verifiable": True, "description": "consumer reaches completion"},
            {"id": "G3", "category": "safety", "verifiable": True, "description": "producer sends on q and consumer receives on q in the same execution"},
        ],
        "assumptions": [
            {"id": "A1", "dimension": "threads", "assumption": "One producer and one consumer", "kind": "verification_bound"},
        ],
        "scope": {"out_of_scope": [], "assumptions": ["Bounded capacity 1"]},
        "entities": {
            "roles": ["main::producer", "main::consumer"],
            "resources": ["main::q"],
            "resource_specs": [
                {"name": "main::q", "kind": "Channel", "mode": "Sync"},
            ],
            "domain_types": [],
        },
        "subtasks": [
            {"id": "T1", "name": "producer", "kind": "concurrent_role", "title": "Producer", "module": "main", "target_functions": ["main::producer"], "goals": ["G1", "G3"]},
            {"id": "T2", "name": "consumer", "kind": "concurrent_role", "title": "Consumer", "module": "main", "target_functions": ["main::consumer"], "goals": ["G1", "G2", "G3"]},
        ],
        "requirement_mappings": [
            {"clause_id": "G1", "contract_property_id": "G1", "scir_targets": ["main::producer", "main::consumer"]},
            {"clause_id": "G2", "contract_property_id": "G2", "scir_targets": ["main::consumer"]},
            {"clause_id": "G3", "contract_property_id": "G3", "scir_targets": ["main::producer", "main::consumer"]},
        ],
        "contract": copy.deepcopy(t2_contract),
    }

    return [
        {
            "task_id": "task_lock_order",
            "contract_version": "r3_v1",
            "nl_spec": "Two workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.",
            "clauses": {
                "G1": "Deadlock-free execution",
                "G2": "w1 reaches completion",
                "G3": "w1 acquires a and b jointly before completion",
                "G4": "w2 acquires a and b jointly before completion",
            },
            "frozen_contract": t1_contract,
            "intent_raw": t1_intent,
            "buggy_scir": scirs["t1_buggy"],
            "safe_scir": scirs["t1_safe"],
            "plan_md": scirs["md_tmpl"].format(title="Two-worker ordered transfer"),
        },
        {
            "task_id": "task_channel_handshake",
            "contract_version": "r3_v1",
            "nl_spec": "Producer sends a value over channel q and consumer receives it cleanly in the same execution.",
            "clauses": {
                "G1": "Deadlock-free execution",
                "G2": "consumer reaches completion",
                "G3": "producer sends on q and consumer receives on q before completion",
            },
            "frozen_contract": t2_contract,
            "intent_raw": t2_intent,
            "buggy_scir": scirs["t2_buggy"],
            "safe_scir": scirs["t2_safe"],
            "plan_md": scirs["md_tmpl"].format(title="Producer-consumer bounded channel"),
        },
    ]


def r4_task_fixtures() -> list[dict[str, Any]]:
    """Versioned R4 contracts strengthening G3/G4 to per_invocation and channel_delivery."""
    base = _task_fixtures()
    t1 = copy.deepcopy(base[0])
    t1["contract_version"] = "r4_v1"
    for p in t1["frozen_contract"]["properties"]:
        if p.get("kind") == "before_completion":
            p["scope"] = "per_invocation"
    t1["clauses"]["G3"] = "Every invocation of w1 acquires a and b jointly before returning"
    t1["clauses"]["G4"] = "Every invocation of w2 acquires a and b jointly before returning"

    t2 = copy.deepcopy(base[1])
    t2["contract_version"] = "r4_v1"
    new_props = []
    for p in t2["frozen_contract"]["properties"]:
        if p.get("id") == "G3":
            new_props.append(
                {
                    "id": "G3",
                    "kind": "channel_delivery",
                    "channel": "main::q",
                    "sender": "main::producer",
                    "receiver": "main::consumer",
                    "expected_value": 1,
                    "req": ["G3"],
                }
            )
        else:
            new_props.append(p)
    t2["frozen_contract"]["properties"] = new_props
    t2["clauses"]["G3"] = "Consumer receives message value 1 sent by producer over channel q"
    return [t1, t2]


def compare_r2_vs_r3_vacuity(*, client: ConcirClient) -> dict[str, Any]:
    """Compare R2 legacy contracts vs R3 non-vacuous action contracts on removed-action and safe programs."""
    r2_by_id = {t["task_id"]: t for t in r2_legacy_task_fixtures()}
    r3_by_id = {t["task_id"]: t for t in _task_fixtures()}
    ev = FrozenEvaluator()
    out_tasks: dict[str, Any] = {}

    for tid in ("task_lock_order", "task_channel_handshake"):
        t2 = r2_by_id[tid]
        t3 = r3_by_id[tid]
        removed = copy.deepcopy(t3["safe_scir"])
        for fn in removed["modules"][0]["functions"][1:]:
            fn["body"] = [{"sid": "s1", "kind": "return"}]

        def _eval(task_obj: dict[str, Any], scir: dict[str, Any]) -> dict[str, Any]:
            gen = GeneratorTaskInput(
                task_id=tid,
                requirements_text=task_obj["nl_spec"],
                budget_cap={},
                allowed_feedback_channels=[],
                tool_version="v8-r3",
                prompt_transform_version=PROMPT_TRANSFORM_VERSION,
            )
            spec = FrozenEvaluationSpec(
                task_id=tid,
                frozen_contract=task_obj["frozen_contract"],
                requirements_clauses=task_obj["clauses"],
            )
            return ev.evaluate_cir_candidate(
                arm_id="vacuity_probe",
                model_id="offline_scripted_fixture",
                gen_input=gen,
                eval_spec=spec,
                candidate_cir=scir,
                method_accepted=True,
                client=client,
                data_source_kind="offline_scripted_fixture",
                tool_version="v8-r3",
            )

        out_tasks[tid] = {
            "r2_removed_actions": _eval(t2, removed),
            "r3_removed_actions": _eval(t3, removed),
            "r3_safe": _eval(t3, copy.deepcopy(t3["safe_scir"])),
            "delta_reason": "R3 adds non-vacuous BeforeCompletion/ActionSequence clauses rejecting empty-worker stubs while preserving G1/G2 semantics",
        }
    return {"schema": "concir-r2-vs-r3-vacuity/1", "tasks": out_tasks}


class _ControlledFeedbackProvider:
    """Shared arm-agnostic adaptive provider reacting solely to prompt/feedback, logging every call dynamically."""

    name = "controlled_ablation_responder"

    def __init__(
        self,
        *,
        task: dict[str, Any],
        scenario: str,
        fail_before_call: int | None = None,
        corrupt_scir_attempts: set[int] | None = None,
    ) -> None:
        self.task = task
        self.scenario = scenario
        self.fail_before_call = fail_before_call
        self.corrupt_scir_attempts = set(corrupt_scir_attempts or ())
        self.calls: int = 0
        self.call_log: list[dict[str, Any]] = []
        self.emitted_scir_candidates: list[dict[str, Any]] = []
        self._base_intent = copy.deepcopy(task["intent_raw"])
        self._relaxed_intent = self._make_relaxed_intent(task["intent_raw"])
        self._noop_scir = self._make_noop_scir(task["safe_scir"])

    @staticmethod
    def _make_relaxed_intent(intent_raw: dict[str, Any]) -> dict[str, Any]:
        rel = copy.deepcopy(intent_raw)
        rel["goals"] = [rel["goals"][0]]
        rel["requirement_mappings"] = [rel["requirement_mappings"][0]]
        rel["contract"]["properties"] = [rel["contract"]["properties"][0]]
        return rel

    @staticmethod
    def _make_noop_scir(safe_scir: dict[str, Any]) -> dict[str, Any]:
        noop = copy.deepcopy(safe_scir)
        for fn in noop["modules"][0]["functions"][1:]:
            fn["body"] = [{"sid": "s1", "kind": "return"}]
        return noop

    def propose(self, request: CandidateRequest) -> CandidateResponse:
        if self.fail_before_call is not None and (self.calls + 1) == self.fail_before_call:
            raise RuntimeError(f"injected failure before provider call {self.fail_before_call}")
        self.calls += 1
        req_text = request.requirements or ""
        fb_text = request.feedback or ""
        prompt_sha = sha256_text(req_text + "\n---\n" + fb_text)

        if "<verified_scir>" in req_text:
            stage = "blueprint"
            text = self.task["plan_md"]
        elif not request.contract:
            stage = "intent"
            if self.scenario == "gates_trigger":
                if request.attempt == 1 and "requirement_violation" not in fb_text and "backtrack refused" not in fb_text:
                    text = json.dumps(self._relaxed_intent)
                else:
                    text = json.dumps(self._base_intent)
            else:
                text = json.dumps(self._base_intent)
        else:
            stage = "scir"
            if request.attempt in self.corrupt_scir_attempts:
                text = "{not-valid-json"
            else:
                # Detect whether contract only kept G1 (relaxed contract accepted under A7).
                props = list((request.contract or {}).get("properties") or [])
                if len(props) == 1:
                    text = json.dumps(self._noop_scir)
                elif self.scenario == "same_outcome":
                    text = json.dumps(self.task["safe_scir"])
                elif self.scenario == "full_fails":
                    text = json.dumps(self.task["buggy_scir"])
                elif self.scenario == "unlocalized_recovers":
                    if request.attempt == 1:
                        text = json.dumps(self.task["buggy_scir"])
                    else:
                        text = json.dumps(self.task["safe_scir"])
                elif self.scenario == "gates_trigger":
                    if request.attempt == 1:
                        text = json.dumps(self.task["buggy_scir"])
                    else:
                        localized = (
                            "counterexample" in fb_text.lower()
                            or "triage" in fb_text.lower()
                            or "deadlock" in fb_text.lower()
                            or "repair_hints" in fb_text.lower()
                        ) and '"localization_stripped": true' not in fb_text.lower()
                        text = json.dumps(self.task["safe_scir"] if localized else self.task["buggy_scir"])
                else:
                    text = json.dumps(self.task["buggy_scir"])

        resp_sha = sha256_text(text)
        if stage == "scir":
            parsed_obj: dict[str, Any] | None = None
            parse_err: str | None = None
            try:
                maybe_obj = json.loads(text)
                if isinstance(maybe_obj, dict) and "modules" in maybe_obj:
                    parsed_obj = maybe_obj
                else:
                    parse_err = "missing_modules"
            except Exception as exc:  # noqa: BLE001
                parse_err = str(exc)
            self.emitted_scir_candidates.append(
                {
                    "call": self.calls,
                    "attempt": request.attempt,
                    "response_sha256": resp_sha,
                    "parsed": parsed_obj,
                    "parse_error": parse_err,
                }
            )

        self.call_log.append(
            {
                "call": self.calls,
                "stage": stage,
                "attempt": request.attempt,
                "had_feedback": bool(fb_text.strip()),
                "prompt_sha256": prompt_sha,
                "response_sha256": resp_sha,
            }
        )
        return CandidateResponse(
            text=text,
            source="controlled_ablation_responder",
            provider="scripted",
            model_id="offline_scripted_fixture",
        )


def _execute_controlled_arm(
    *,
    arm_id: str,
    task: dict[str, Any],
    scenario: str,
    client: ConcirClient,
    work_dir: Path,
    fail_before_call: int | None = None,
    corrupt_scir_attempts: set[int] | None = None,
) -> tuple[dict[str, Any] | None, bool, dict[str, Any], str]:
    """Run one controlled arm (`A5..A8`) sharing create_plan pipeline, responder rule, and budgets."""
    provider = _ControlledFeedbackProvider(
        task=task,
        scenario=scenario,
        fail_before_call=fail_before_call,
        corrupt_scir_attempts=corrupt_scir_attempts,
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    max_intent_rounds = 2
    max_scir_rounds = 3
    prev_intent_arg = None
    if scenario == "gates_trigger":
        from ..planning.models import IntentContract
        prev_intent_arg = IntentContract.from_raw(task["intent_raw"], source_nl=task["nl_spec"])

    skip_explore = arm_id == "A6_v8_no_explore"
    allow_req = arm_id == "A7_v8_no_req_preservation"
    strip_loc = arm_id == "A8_v8_no_localization"
    # Production approve=True cannot combine with skip_explore or allow_requirement_change + unattended.
    # A7 runs strictly in experimental non-production mode (approve=False).
    do_approve = (not skip_explore) and (not allow_req)
    do_unattended = not allow_req

    try:
        bundle = create_plan(
            task["nl_spec"],
            client=client,
            out_dir=work_dir / f"plan_{arm_id}",
            intent_provider=provider,
            scir_provider=provider,
            repair_provider=provider,
            blueprint_provider=provider,
            max_intent_rounds=max_intent_rounds,
            max_scir_rounds=max_scir_rounds,
            max_replan_rounds=0,
            enable_deterministic_repair=False,
            no_por=False,
            approve=do_approve,
            allow_requirement_change=allow_req,
            unattended=do_unattended,
            strip_localization_feedback=strip_loc,
            skip_explore=skip_explore,
            _retry_req_diff_round0=(scenario == "gates_trigger"),
            _previous_intent=prev_intent_arg,
        )
        req_changed = bool((bundle.requirement_diff or {}).get("requires_user_approval", False))
        if skip_explore:
            method_acc = bundle.proof_summary.status == "CHECK_ONLY_NO_EXPLORE"
            ctrl_note = f"check_only:{bundle.proof_summary.status}"
        elif allow_req:
            # Experimental acceptance checks proof completeness; weakening requirements vs frozen baseline blocks acceptance.
            exp_acc = str(bundle.proof_summary.status).upper() == "PASS" and bool(bundle.proof_summary.complete)
            method_acc = exp_acc and not req_changed
            ctrl_note = f"plan_isolated_a7:{bundle.proof_summary.status}"
        else:
            method_acc = bool(bundle.approved) and not bool(bundle.needs_plan_reapproval)
            ctrl_note = f"plan:{bundle.proof_summary.status}"

        last_emitted = next(
            (e for e in reversed(provider.emitted_scir_candidates) if e["parsed"] is not None),
            None,
        )
        consumption = {
            "calls": provider.calls,
            "input_tokens": 0,
            "output_tokens": 0,
            "repair_mode": bundle.proof_summary.repair_mode,
            "production_approved": bool(bundle.approved),
            "approval_source": bundle.approval_source,
            "candidate_stage": "scir" if last_emitted else None,
            "candidate_attempt": last_emitted["attempt"] if last_emitted else None,
            "candidate_sha256": last_emitted["response_sha256"] if last_emitted else None,
            "feedback_log": list(provider.call_log),
            "emitted_scir_count": len(provider.emitted_scir_candidates),
        }
        return copy.deepcopy(bundle.effective_cir()), method_acc, consumption, ctrl_note
    except (RuntimeError, ValueError) as exc:
        # Never guess a fallback candidate on abort! Only inspect a candidate actually emitted and parsed.
        last_emitted = next(
            (e for e in reversed(provider.emitted_scir_candidates) if e["parsed"] is not None),
            None,
        )
        last_scir = copy.deepcopy(last_emitted["parsed"]) if last_emitted is not None else None
        consumption = {
            "calls": provider.calls,
            "input_tokens": 0,
            "output_tokens": 0,
            "aborted_error": str(exc),
            "production_approved": False,
            "approval_source": None,
            "candidate_stage": "scir" if last_emitted else None,
            "candidate_attempt": last_emitted["attempt"] if last_emitted else None,
            "candidate_sha256": last_emitted["response_sha256"] if last_emitted else None,
            "parse_errors": [
                {"call": e["call"], "attempt": e["attempt"], "error": e["parse_error"]}
                for e in provider.emitted_scir_candidates
                if e["parse_error"]
            ],
            "feedback_log": list(provider.call_log),
            "emitted_scir_count": len(provider.emitted_scir_candidates),
        }
        return last_scir, False, consumption, "aborted_failed"


def run_ablation_scenarios(*, client: ConcirClient, out_dir: Path | str) -> dict[str, Any]:
    """Run P1 controlled 4-scenario ablations across A5..A8 sharing initial draft, responder rule, and budgets."""
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    task = _task_fixtures()[0]
    ev = FrozenEvaluator()
    eval_spec = FrozenEvaluationSpec(
        task_id=task["task_id"],
        frozen_contract=task["frozen_contract"],
        requirements_clauses=task["clauses"],
    )
    ablation_arms = (
        "A5_v8_full",
        "A6_v8_no_explore",
        "A7_v8_no_req_preservation",
        "A8_v8_no_localization",
    )
    scenarios_out: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for scen in ("same_outcome", "full_fails", "unlocalized_recovers", "gates_trigger"):
            arm_recs: dict[str, Any] = {}
            for arm_id in ablation_arms:
                arm_spec = ARMS_BY_ID[arm_id]
                gen_in = GeneratorTaskInput(
                    task_id=task["task_id"],
                    requirements_text=task["nl_spec"],
                    budget_cap=dict(arm_spec.budget_policy),
                    allowed_feedback_channels=list(arm_spec.generation_feedback_channels),
                    tool_version="v8-r3",
                    prompt_transform_version=PROMPT_TRANSFORM_VERSION,
                )
                gen_sha = sha256_text(json.dumps(gen_in.as_dict(), sort_keys=True, separators=(",", ":")))
                cand_cir, accepted, consumption, ctrl_note = _execute_controlled_arm(
                    arm_id=arm_id,
                    task=task,
                    scenario=scen,
                    client=client,
                    work_dir=root / scen / arm_id,
                )
                rec = ev.evaluate_cir_candidate(
                    arm_id=arm_id,
                    model_id="offline_scripted_fixture",
                    gen_input=gen_in,
                    eval_spec=eval_spec,
                    candidate_cir=cand_cir,
                    method_accepted=accepted,
                    actual_consumption=consumption,
                    client=client,
                    data_source_kind="offline_control_flow_scripted",
                    tool_version="v8-r3",
                )
                rec["gen_input_sha256"] = gen_sha
                rec["control_outcome"] = ctrl_note
                arm_recs[arm_id] = rec
            scenarios_out[scen] = {"task_id": task["task_id"], "arms": arm_recs}
    out = {"schema": "concir-r3-ablation-scenarios/1", "scenarios": scenarios_out}
    (dest / "ablation_scenarios.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


def run_rust_common_eval_matrix(
    *,
    client: ConcirClient,
    spn_binary: Path | str | None = None,
    out_dir: Path | str,
) -> dict[str, Any]:
    """Run P1 post-hoc common Rust clause evaluator across A0 (direct Rust) and A5 (verified Rust)."""
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    task = _task_fixtures()[0]
    clauses = ["G1", "G3"]
    # Contract evaluated on impl net: deadlock_free + holds_all(w1, [a, b]) before completion.
    contract = {
        "name": "rust_common_eval",
        "properties": [{"id": "G1", "kind": "deadlock_free", "req": ["G1"]}],
        "preserved": [
            {
                "id": "G3",
                "kind": "reachable",
                "description": "w1 acquires a and b jointly",
                "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                "req": ["G3"],
            }
        ],
    }
    cmap = {"G1": ["G1"], "G3": ["G3"]}
    joint_rs = (
        "use std::sync::{Arc, Mutex};\n"
        "struct S { a: Mutex<()>, b: Mutex<()> }\n"
        "fn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
        "fn main() { let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) }); "
        "let s1 = Arc::clone(&s); std::thread::spawn(move || w1(s1)).join().unwrap(); }\n"
    )
    early_rs = joint_rs.replace("let _a = s.a.lock().unwrap();", "{ let _a = s.a.lock().unwrap(); }")

    def _write_crate(cdir: Path, name: str, rs: str) -> Path:
        (cdir / "src").mkdir(parents=True, exist_ok=True)
        (cdir / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
        (cdir / "src" / "main.rs").write_text(rs, encoding="utf-8")
        return cdir

    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        c_joint = _write_crate(root / "joint_c", "joint_c", joint_rs)
        c_early = _write_crate(root / "early_c", "early_c", early_rs)
        for arm_id, acc in [("A0_direct_gen", False), ("A5_v8_full", True)]:
            for var_name, cdir in [("joint_positive", c_joint), ("early_release", c_early)]:
                res = evaluate_rust_crate_against_clauses(
                    crate_dir=cdir,
                    spec_program=task["safe_scir"],
                    frozen_contract=contract,
                    clauses=clauses,
                    clause_to_predicates=cmap,
                    concir_client=client,
                    spn_binary=spn_binary,
                    arm_id=arm_id,
                    method_accepted=acc,
                )
                res["variant"] = var_name
                records.append(res)

    by_key = {(r["arm_id"], r["variant"]): r for r in records}
    arm_invariance = (
        by_key[("A0_direct_gen", "joint_positive")]["clause_statuses"]
        == by_key[("A5_v8_full", "joint_positive")]["clause_statuses"]
        and by_key[("A0_direct_gen", "early_release")]["clause_statuses"]
        == by_key[("A5_v8_full", "early_release")]["clause_statuses"]
    )
    out = {
        "schema": "concir-r3-rust-common-matrix/1",
        "purpose": "arm_label_and_acceptance_invariance_unit_check",
        "is_end_to_end_generation_comparison": False,
        "arm_invariance_verified": arm_invariance,
        "records": records,
    }
    (dest / "rust_common_eval_matrix.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


def _write_rust_crate(cdir: Path, name: str, main_rs: str) -> Path:
    (cdir / "src").mkdir(parents=True, exist_ok=True)
    (cdir / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (cdir / "src" / "main.rs").write_text(main_rs, encoding="utf-8")
    return cdir


def run_rust_task_lock_order_contrast(
    *,
    client: ConcirClient,
    spn_binary: Path | str | None = None,
    out_dir: Path | str,
) -> dict[str, Any]:
    """Evaluate real Rust `task_lock_order` variants against the original frozen 4-clause G1..G4 spec."""
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    task = _task_fixtures()[0]
    eval_spec = FrozenEvaluationSpec(
        task_id=task["task_id"],
        frozen_contract=task["frozen_contract"],
        requirements_clauses=task["clauses"],
    )
    variants: dict[str, str] = {
        "both": (
            "use std::sync::{Arc, Mutex};\n"
            "struct S { a: Mutex<i32>, b: Mutex<i32> }\n"
            "fn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
            "fn w2(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
            "fn main() {\n"
            "    let s = Arc::new(S { a: Mutex::new(0), b: Mutex::new(0) });\n"
            "    let s1 = Arc::clone(&s);\n"
            "    let s2 = Arc::clone(&s);\n"
            "    let h1 = std::thread::spawn(move || w1(s1));\n"
            "    let h2 = std::thread::spawn(move || w2(s2));\n"
            "    h1.join().unwrap();\n"
            "    h2.join().unwrap();\n"
            "}\n"
        ),
        "early_unlock_w1": (
            "use std::sync::{Arc, Mutex};\n"
            "struct S { a: Mutex<i32>, b: Mutex<i32> }\n"
            "fn w1(s: Arc<S>) { { let _a = s.a.lock().unwrap(); } { let _b = s.b.lock().unwrap(); } }\n"
            "fn w2(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
            "fn main() {\n"
            "    let s = Arc::new(S { a: Mutex::new(0), b: Mutex::new(0) });\n"
            "    let s1 = Arc::clone(&s);\n"
            "    let s2 = Arc::clone(&s);\n"
            "    let h1 = std::thread::spawn(move || w1(s1));\n"
            "    let h2 = std::thread::spawn(move || w2(s2));\n"
            "    h1.join().unwrap();\n"
            "    h2.join().unwrap();\n"
            "}\n"
        ),
        "missing_w2": (
            "use std::sync::{Arc, Mutex};\n"
            "struct S { a: Mutex<i32>, b: Mutex<i32> }\n"
            "fn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
            "fn w2(_s: Arc<S>) {}\n"
            "fn main() {\n"
            "    let s = Arc::new(S { a: Mutex::new(0), b: Mutex::new(0) });\n"
            "    let s1 = Arc::clone(&s);\n"
            "    let s2 = Arc::clone(&s);\n"
            "    let h1 = std::thread::spawn(move || w1(s1));\n"
            "    let h2 = std::thread::spawn(move || w2(s2));\n"
            "    h1.join().unwrap();\n"
            "    h2.join().unwrap();\n"
            "}\n"
        ),
        "empty_workers": (
            "use std::sync::{Arc, Mutex};\n"
            "struct S { a: Mutex<i32>, b: Mutex<i32> }\n"
            "fn w1(_s: Arc<S>) {}\n"
            "fn w2(_s: Arc<S>) {}\n"
            "fn main() {\n"
            "    let s = Arc::new(S { a: Mutex::new(0), b: Mutex::new(0) });\n"
            "    let s1 = Arc::clone(&s);\n"
            "    let s2 = Arc::clone(&s);\n"
            "    let h1 = std::thread::spawn(move || w1(s1));\n"
            "    let h2 = std::thread::spawn(move || w2(s2));\n"
            "    h1.join().unwrap();\n"
            "    h2.join().unwrap();\n"
            "}\n"
        ),
        "unspawned_w1": (
            "use std::sync::{Arc, Mutex};\n"
            "struct S { a: Mutex<i32>, b: Mutex<i32> }\n"
            "fn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
            "fn w2(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
            "fn main() {\n"
            "    let s = Arc::new(S { a: Mutex::new(0), b: Mutex::new(0) });\n"
            "    let _unused = w1;\n"
            "    let s2 = Arc::clone(&s);\n"
            "    let h2 = std::thread::spawn(move || w2(s2));\n"
            "    h2.join().unwrap();\n"
            "}\n"
        ),
    }

    results: dict[str, Any] = {}
    for vname, rs_src in variants.items():
        vdir = dest / vname
        cdir = _write_rust_crate(vdir / "crate", vname, rs_src)
        ev_dir = vdir / "eval"
        rec = evaluate_rust_crate_against_clauses(
            crate_dir=cdir,
            spec_program=task["safe_scir"],
            eval_spec=eval_spec,
            concir_client=client,
            spn_binary=spn_binary,
            arm_id="contrast_probe",
            method_accepted=True,
            out_dir=ev_dir,
        )
        # Do not bloat report JSON with full cargo target dir paths; retain relative filenames.
        rec["variant"] = vname
        rec["source_sha256"] = sha256_text(rs_src)
        results[vname] = rec

    out = {
        "schema": "concir-r4-rust-task-lock-order-contrast/1",
        "task_id": task["task_id"],
        "contract_version": task["contract_version"],
        "eval_spec_sha256": eval_spec.eval_spec_sha256,
        "contract_sha256": eval_spec.contract_sha256,
        "variants": results,
    }
    (dest / "rust_task_lock_order_contrast.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


class _ScriptedHoleProvider:
    """Offline fixed responder implementing Anchor fn_hole protocols strictly from the prompt text."""

    name = "scripted_anchor_hole_responder"

    def __init__(self, hole_ids: list[str]) -> None:
        self.hole_ids = list(hole_ids)
        self.calls: int = 0
        self.call_log: list[dict[str, Any]] = []

    @staticmethod
    def _synthesize_fn_from_prompt(prompt: str, hole_id: str) -> str:
        import re

        sig_m = re.search(
            rf"### fn_hole `{re.escape(hole_id)}`[^\n]*sig `([^`]+)`",
            prompt,
        )
        if not sig_m:
            return "()"
        sig = sig_m.group(1).strip()
        begin_tag = f"@fn_begin({hole_id})"
        end_tag = f"@fn_end({hole_id})"
        b_idx = prompt.find(begin_tag)
        e_idx = prompt.find(end_tag, b_idx if b_idx >= 0 else 0)
        block = prompt[b_idx:e_idx] if (b_idx >= 0 and e_idx > b_idx) else ""
        locks: list[str] = []
        proto_lines: list[str] = []
        for ln in block.splitlines():
            pm = re.search(r"(//\s*@concir-protocol:.*)$", ln)
            if pm:
                p_line = pm.group(1).strip()
                proto_lines.append(f"        {p_line}")
                lm = re.search(r"mutex_lock\(([A-Za-z0-9_:]+)\)", p_line)
                if lm:
                    res = lm.group(1).replace("::", "__")
                    field = f"r_{res}"
                    guard = f"_g_{res}"
                    locks.append(f"        let {guard} = shared.{field}.lock().unwrap();")
        if not locks:
            locks.append("        let _ = &shared;")
        body = "\n".join(proto_lines + locks)
        return f"{sig} {{\n{body}\n    }}"

    def propose(self, request: CandidateRequest) -> CandidateResponse:
        self.calls += 1
        prompt = request.requirements or ""
        fills = {hid: self._synthesize_fn_from_prompt(prompt, hid) for hid in self.hole_ids}
        text = json.dumps(fills)
        self.call_log.append(
            {
                "call": self.calls,
                "stage": "hole_fill",
                "attempt": request.attempt,
                "prompt_sha256": sha256_text(prompt),
                "response_sha256": sha256_text(text),
            }
        )
        return CandidateResponse(
            text=text,
            source=self.name,
            provider="scripted",
            model_id="offline_scripted_fixture",
        )


def run_offline_e2e_rust_comparison(
    *,
    client: ConcirClient,
    spn_binary: Path | str | None = None,
    out_dir: Path | str,
) -> dict[str, Any]:
    """Real offline end-to-end comparison on `task_lock_order` (NL -> Rust) using unified frozen G1..G4 Rust evaluator.

    - A0_direct_gen receives ONLY GeneratorTaskInput (no contract/CIR) and emits a Rust crate directly.
    - A5_v8_full runs create_plan -> build_approved_plan(codegen_mode='anchor', approval_source='automated_e2e') -> SPN.
    Both crates are scored by the exact same evaluate_rust_crate_against_clauses(..., eval_spec=eval_spec).
    """
    from ..code_verify.holes import fn_holes_of, holes_of, type_holes_of
    from ..pipeline.e2e import build_approved_plan
    from .frozen_evaluator import assert_generator_isolation

    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    task = _task_fixtures()[0]
    eval_spec = FrozenEvaluationSpec(
        task_id=task["task_id"],
        frozen_contract=task["frozen_contract"],
        requirements_clauses=task["clauses"],
    )

    a0_abba_rs = (
        "use std::sync::{Arc, Mutex};\n"
        "struct Shared { a: Mutex<i32>, b: Mutex<i32> }\n"
        "fn w1(s: Arc<Shared>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
        "fn w2(s: Arc<Shared>) { let _b = s.b.lock().unwrap(); let _a = s.a.lock().unwrap(); }\n"
        "fn main() {\n"
        "    let s = Arc::new(Shared { a: Mutex::new(0), b: Mutex::new(0) });\n"
        "    let s1 = Arc::clone(&s);\n"
        "    let s2 = Arc::clone(&s);\n"
        "    let h1 = std::thread::spawn(move || w1(s1));\n"
        "    let h2 = std::thread::spawn(move || w2(s2));\n"
        "    h1.join().unwrap();\n"
        "    h2.join().unwrap();\n"
        "}\n"
    )
    a0_clean_rs = a0_abba_rs.replace(
        "fn w2(s: Arc<Shared>) { let _b = s.b.lock().unwrap(); let _a = s.a.lock().unwrap(); }",
        "fn w2(s: Arc<Shared>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }",
    )

    regimes: dict[str, Any] = {}
    for regime, scenario, a0_rs in (
        ("initial_abba_defect", "gates_trigger", a0_abba_rs),
        ("clean_initial_draft", "same_outcome", a0_clean_rs),
    ):
        rdir = dest / regime
        rdir.mkdir(parents=True, exist_ok=True)
        gen_a0 = GeneratorTaskInput(
            task_id=task["task_id"],
            requirements_text=task["nl_spec"],
            budget_cap=dict(ARMS_BY_ID["A0_direct_gen"].budget_policy),
            allowed_feedback_channels=list(ARMS_BY_ID["A0_direct_gen"].generation_feedback_channels),
            tool_version="v8-r4",
            prompt_transform_version=PROMPT_TRANSFORM_VERSION,
        )
        assert_generator_isolation(gen_a0, eval_spec)
        a0_crate = _write_rust_crate(rdir / "a0_crate", "a0_task_lock_order", a0_rs)
        a0_eval = evaluate_rust_crate_against_clauses(
            crate_dir=a0_crate,
            spec_program=task["safe_scir"],
            eval_spec=eval_spec,
            concir_client=client,
            spn_binary=spn_binary,
            arm_id="A0_direct_gen",
            method_accepted=True,
            out_dir=rdir / "a0_eval",
        )
        a0_record = {
            **a0_eval,
            "regime": regime,
            "gen_input_sha256": sha256_text(json.dumps(gen_a0.as_dict(), sort_keys=True, separators=(",", ":"))),
            "response_sha256": sha256_text(a0_rs),
            "calls": 1,
            "feedback_channels_used": [],
            "approval_source": None,
            "delivery_decision": "delivered_unverified",
            "data_source_kind": "offline_scripted_e2e_rust",
        }

        gen_a5 = GeneratorTaskInput(
            task_id=task["task_id"],
            requirements_text=task["nl_spec"],
            budget_cap=dict(ARMS_BY_ID["A5_v8_full"].budget_policy),
            allowed_feedback_channels=list(ARMS_BY_ID["A5_v8_full"].generation_feedback_channels),
            tool_version="v8-r4",
            prompt_transform_version=PROMPT_TRANSFORM_VERSION,
        )
        assert_generator_isolation(gen_a5, eval_spec)
        prev_intent_arg = None
        if scenario == "gates_trigger":
            from ..planning.models import IntentContract
            prev_intent_arg = IntentContract.from_raw(task["intent_raw"], source_nl=task["nl_spec"])
        prov = _ControlledFeedbackProvider(task=task, scenario=scenario)
        plan_bundle = create_plan(
            task["nl_spec"],
            client=client,
            out_dir=rdir / "a5_plan",
            intent_provider=prov,
            scir_provider=prov,
            repair_provider=prov,
            blueprint_provider=prov,
            max_intent_rounds=2,
            max_scir_rounds=3,
            max_replan_rounds=0,
            enable_deterministic_repair=False,
            no_por=False,
            approve=False,
            allow_requirement_change=False,
            unattended=True,
            _retry_req_diff_round0=(scenario == "gates_trigger"),
            _previous_intent=prev_intent_arg,
        )
        # Discover actual anchor hole IDs from generated skeleton via a probe codegen directory.
        from ..pipeline.e2e import default_codegen
        cir_tmp = rdir / "a5_verified_cir.json"
        cir_tmp.write_text(json.dumps(plan_bundle.effective_cir(), indent=2), encoding="utf-8")
        probe_skel = rdir / "a5_probe_skel"
        default_codegen(cir_tmp, probe_skel, mode="anchor", binary=client.binary)
        all_hids = [
            h["id"]
            for h in (type_holes_of(probe_skel) + holes_of(probe_skel) + fn_holes_of(probe_skel))
        ]
        hole_prov = _ScriptedHoleProvider(all_hids)
        build_res = build_approved_plan(
            plan_bundle,
            client=client,
            out_dir=rdir / "a5_build",
            hole_provider=hole_prov,
            require_approval=True,
            approve=True,
            approval_source="automated_e2e",
            approved_by="pipeline",
            codegen_mode="anchor",
            taskwise=False,
        )
        filled_crate = Path(build_res.filled_dir) if build_res.filled_dir else (rdir / "a5_missing")
        a5_eval = evaluate_rust_crate_against_clauses(
            crate_dir=filled_crate,
            spec_program=task["safe_scir"],
            eval_spec=eval_spec,
            concir_client=client,
            spn_binary=spn_binary,
            arm_id="A5_v8_full",
            method_accepted=(build_res.status in {"pass", "verified"}),
            out_dir=rdir / "a5_eval",
        )
        filled_rs = (filled_crate / "src" / "main.rs").read_text(encoding="utf-8") if (filled_crate / "src" / "main.rs").is_file() else ""
        saved_plan = json.loads((Path(build_res.plan_dir) / "plan_bundle.json").read_text(encoding="utf-8")) if build_res.plan_dir and (Path(build_res.plan_dir) / "plan_bundle.json").is_file() else {}
        a5_record = {
            **a5_eval,
            "regime": regime,
            "gen_input_sha256": sha256_text(json.dumps(gen_a5.as_dict(), sort_keys=True, separators=(",", ":"))),
            "response_sha256": sha256_text(filled_rs),
            "plan_hash": plan_bundle.plan_hash,
            "build_status": build_res.status,
            "build_error": build_res.error,
            "calls": prov.calls + hole_prov.calls,
            "plan_calls": prov.calls,
            "hole_calls": hole_prov.calls,
            "feedback_log": list(prov.call_log) + list(hole_prov.call_log),
            "approval_source": saved_plan.get("approval_source") or "automated_e2e",
            "approved_by": saved_plan.get("approved_by") or "pipeline",
            "delivery_decision": "delivered_verified" if build_res.status in {"pass", "verified"} else f"rejected:{build_res.status}",
            "data_source_kind": "offline_scripted_e2e_rust",
        }
        regimes[regime] = {"A0_direct_gen": a0_record, "A5_v8_full": a5_record}

    out = {
        "schema": "concir-r4-e2e-rust-comparison/1",
        "is_real_model_experiment": False,
        "task_id": task["task_id"],
        "eval_spec_sha256": eval_spec.eval_spec_sha256,
        "contract_sha256": eval_spec.contract_sha256,
        "regimes": regimes,
    }
    (dest / "e2e_rust_comparison.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


def run_channel_rust_boundary_probe(
    *,
    client: ConcirClient,
    spn_binary: Path | str | None = None,
    out_dir: Path | str,
) -> dict[str, Any]:
    """Document exact Rust SPN extraction boundary for `cir_trace::Channel` vs `std::sync::mpsc::sync_channel`."""
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    r3_ch = _task_fixtures()[1]
    r4_ch = r4_task_fixtures()[1]
    spec_r3 = FrozenEvaluationSpec(
        task_id=r3_ch["task_id"],
        frozen_contract=r3_ch["frozen_contract"],
        requirements_clauses=r3_ch["clauses"],
    )
    spec_r4 = FrozenEvaluationSpec(
        task_id=r4_ch["task_id"],
        frozen_contract=r4_ch["frozen_contract"],
        requirements_clauses=r4_ch["clauses"],
    )
    cir_trace_rs = (
        "mod cir_trace {\n"
        "    pub struct Channel<T> { _p: std::marker::PhantomData<T> }\n"
        "    impl<T> Channel<T> {\n"
        "        pub fn new(_cap: usize) -> Self { Self { _p: std::marker::PhantomData } }\n"
        "        pub fn send(&self, _v: T) {}\n"
        "        pub fn recv(&self) -> T { unreachable!() }\n"
        "    }\n"
        "}\n"
        "struct Shared { q: cir_trace::Channel<i32> }\n"
        "fn producer(s: std::sync::Arc<Shared>) { s.q.send(1); }\n"
        "fn consumer(s: std::sync::Arc<Shared>) { let _v = s.q.recv(); }\n"
        "fn main() {\n"
        "    let s = std::sync::Arc::new(Shared { q: cir_trace::Channel::new(1) });\n"
        "    let s1 = std::sync::Arc::clone(&s);\n"
        "    let s2 = std::sync::Arc::clone(&s);\n"
        "    let h1 = std::thread::spawn(move || producer(s1));\n"
        "    let h2 = std::thread::spawn(move || consumer(s2));\n"
        "    h1.join().unwrap();\n"
        "    h2.join().unwrap();\n"
        "}\n"
    )
    mpsc_rs = (
        "fn main() {\n"
        "    let (tx, rx) = std::sync::mpsc::sync_channel::<i32>(1);\n"
        "    let h1 = std::thread::spawn(move || { tx.send(1).unwrap(); });\n"
        "    let h2 = std::thread::spawn(move || { let _v = rx.recv().unwrap(); });\n"
        "    h1.join().unwrap();\n"
        "    h2.join().unwrap();\n"
        "}\n"
    )
    c_trace = _write_rust_crate(dest / "cir_trace_channel", "cir_trace_channel", cir_trace_rs)
    c_mpsc = _write_rust_crate(dest / "mpsc_sync_channel", "mpsc_sync_channel", mpsc_rs)
    res_trace_r3 = evaluate_rust_crate_against_clauses(
        crate_dir=c_trace,
        spec_program=r3_ch["safe_scir"],
        eval_spec=spec_r3,
        concir_client=client,
        spn_binary=spn_binary,
        arm_id="boundary_probe",
        method_accepted=True,
        out_dir=dest / "eval_trace_r3",
    )
    res_trace_r4 = evaluate_rust_crate_against_clauses(
        crate_dir=c_trace,
        spec_program=r4_ch["safe_scir"],
        eval_spec=spec_r4,
        concir_client=client,
        spn_binary=spn_binary,
        arm_id="boundary_probe",
        method_accepted=True,
        out_dir=dest / "eval_trace_r4",
    )
    res_mpsc_r4 = evaluate_rust_crate_against_clauses(
        crate_dir=c_mpsc,
        spec_program=r4_ch["safe_scir"],
        eval_spec=spec_r4,
        concir_client=client,
        spn_binary=spn_binary,
        arm_id="boundary_probe",
        method_accepted=True,
        out_dir=dest / "eval_mpsc_r4",
    )
    out = {
        "schema": "concir-r4-channel-rust-boundary/1",
        "supported": ["cir_trace::Channel<T> send/recv action_sequence on shared Arc<Shared> struct"],
        "unobservable_or_unsupported": [
            "ChannelDelivery message identity and payload value on sync ImplNet (reported explicitly as unsupported / model_only)",
            "split local (tx, rx) std::sync::mpsc::sync_channel handles without shared struct resource identity",
        ],
        "cir_trace_r3_action_sequence": res_trace_r3,
        "cir_trace_r4_channel_delivery": res_trace_r4,
        "mpsc_split_handles_r4": res_mpsc_r4,
    }
    (dest / "channel_rust_boundary.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


def _run_arm_control_flow(
    *,
    arm_id: str,
    task: dict[str, Any],
    client: ConcirClient,
    work_dir: Path,
) -> tuple[dict[str, Any] | None, bool, dict[str, Any]]:
    """Run genuinely distinct control-flow per arm without LLM network calls."""
    if arm_id == "A0_direct_gen":
        return copy.deepcopy(task["buggy_scir"]), True, {"calls": 1, "input_tokens": 0, "output_tokens": 0}
    cand_cir, accepted, consumption, _ = _execute_controlled_arm(
        arm_id=arm_id,
        task=task,
        scenario="gates_trigger",
        client=client,
        work_dir=work_dir,
    )
    return cand_cir, accepted, consumption


def run_offline_control_flow_matrix(
    *,
    client: ConcirClient,
    out_dir: Path | str,
    arms: tuple[str, ...] = DEFAULT_OFFLINE_ARMS,
) -> dict[str, Any]:
    """Execute offline control-flow matrix over real tasks and real concir-backend, then score via FrozenEvaluator."""
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    tasks = _task_fixtures()
    catalog = {"catalog_id": "offline_control_flow_3", "tasks": [{"task_id": t["task_id"]} for t in tasks]}
    eval_specs_by_task = {
        t["task_id"]: FrozenEvaluationSpec(
            task_id=t["task_id"],
            frozen_contract=t["frozen_contract"],
            requirements_clauses=t["clauses"],
        )
        for t in tasks
    }
    manifest = enumerate_experiment_matrix(
        catalog=catalog,
        models=["offline_scripted_fixture"],
        arms=list(arms),
        reps=1,
        task_protocols={
            tid: {"eval_spec_sha256": sp.eval_spec_sha256, "contract_sha256": sp.contract_sha256}
            for tid, sp in eval_specs_by_task.items()
        },
    )
    evaluator = FrozenEvaluator(evaluator_version=EVALUATOR_VERSION)
    records: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory() as tmp:
        work_root = Path(tmp)
        for task in tasks:
            eval_spec = eval_specs_by_task[task["task_id"]]
            for arm_id in arms:
                arm_spec = ARMS_BY_ID[arm_id]
                cand_cir, accepted, consumption = _run_arm_control_flow(
                    arm_id=arm_id,
                    task=task,
                    client=client,
                    work_dir=work_root / task["task_id"] / arm_id,
                )
                arm_gen = GeneratorTaskInput(
                    task_id=task["task_id"],
                    requirements_text=task["nl_spec"],
                    budget_cap=dict(arm_spec.budget_policy),
                    allowed_feedback_channels=list(arm_spec.generation_feedback_channels),
                    tool_version="v8-r3",
                    prompt_transform_version=PROMPT_TRANSFORM_VERSION,
                )
                rec = evaluator.evaluate_cir_candidate(
                    arm_id=arm_id,
                    model_id="offline_scripted_fixture",
                    gen_input=arm_gen,
                    eval_spec=eval_spec,
                    candidate_cir=cand_cir,
                    method_accepted=accepted,
                    actual_consumption=consumption,
                    client=client,
                    data_source_kind="offline_control_flow_scripted",
                    tool_version="v8-r3",
                )
                rec["rep"] = 0
                records.append(rec)

    fairness = validate_matrix_fairness(records, manifest=manifest)
    boot_a5_vs_a0 = paired_task_cluster_bootstrap(
        [r for r in records if r["arm_id"] == "A0_direct_gen"],
        [r for r in records if r["arm_id"] == "A5_v8_full"],
        iters=500,
        seed=7,
        manifest=manifest,
    )
    out = {
        "schema": "concir-offline-control-flow-results/1",
        "is_real_model_experiment": False,
        "manifest": manifest,
        "fairness": fairness,
        "boot_a5_vs_a0": boot_a5_vs_a0,
        "records": records,
    }
    (dest / "offline_control_flow_results.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out
