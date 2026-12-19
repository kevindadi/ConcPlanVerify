#!/usr/bin/env python3
"""Export machine-readable R3 review evidence package under docs/review/r3_evidence/."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from concplan.code_verify import dynamic  # noqa: E402
from concplan.code_verify.spn_mir import SpnMirRefinementPlugin  # noqa: E402
from concplan.code_verify.verifier import StaticVerificationReport  # noqa: E402
from concplan.core.concir_client import ConcirClient  # noqa: E402
from concplan.core.providers import ScriptedProvider  # noqa: E402
from concplan.core.toolchain import find_concir_backend, find_spn  # noqa: E402
from concplan.eval.experiment_matrix import (  # noqa: E402
    import_external_agent_artifact,
    paired_task_cluster_bootstrap,
    validate_matrix_fairness,
)
from concplan.eval.frozen_evaluator import (  # noqa: E402
    EVALUATOR_VERSION,
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
    build_clause_predicate_map,
)
from concplan.eval.offline_runner import (  # noqa: E402
    _task_fixtures,
    compare_r2_vs_r3_vacuity,
    run_ablation_scenarios,
    run_offline_control_flow_matrix,
    run_rust_common_eval_matrix,
)
from concplan.eval.rust_clause_evaluator import evaluate_rust_crate_against_clauses  # noqa: E402
from concplan.pipeline.e2e import build_approved_plan, run_e2e_pipeline  # noqa: E402
from concplan.planning import PlanBundle, approve_plan, create_plan, diff_intent_contracts, revise_plan  # noqa: E402
from tests.test_planning_workflow import _sample_intent_json, _sample_scir, _valid_plan_md  # noqa: E402
from tests.test_r2_impl_refinement import _export_real_spn_impl_net, _split_lock_model_and_net  # noqa: E402

R2_BASELINE_SHA256 = {
    "concir-backend.exe": "35b16c7cc2c95c5ee8f9a6073d4b1f96246f07cab3cc1dfde32902b746dcbf02",
    "spn.exe": "466c724985449dfafa253d349784ae852d9366c6449853b04d5a9973d7cae0da",
}

DEFAULT_R2_BASELINE_INVENTORY = Path(
    r"C:\Users\78680\.gemini\antigravity\brain\fea1be68-302d-43a5-833d-df5444479ccf\scratch\r2_baseline\r2_inventory.json"
)

_SECRET_AND_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unix_users_path", re.compile(r"/Users/")),
    ("unix_home_path", re.compile(r"/home/")),
    ("win_users_path", re.compile(r"[A-Za-z]:\\+Users\\+")),
    ("sk_api_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}")),
    ("deepseek_key_assign", re.compile(r"DEEPSEEK_API_KEY\s*=\s*['\"]?[A-Za-z0-9_-]{8,}")),
    ("openai_key_assign", re.compile(r"OPENAI_API_KEY\s*=\s*['\"]?[A-Za-z0-9_-]{8,}")),
)


def _run_text(argv: list[str], *, cwd: Path | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        argv,
        cwd=str(cwd or ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _sha256_file(p: Path | None) -> str | None:
    if p is None or not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _sanitize_text(txt: str) -> str:
    txt = re.sub(r"[A-Za-z]:\\+Users\\+[^\\\s\"']+", "<user_home>", txt)
    txt = re.sub(r"/Users/[^/\s\"']+", "<user_home>", txt)
    txt = re.sub(r"/home/[^/\s\"']+", "<user_home>", txt)
    return txt


def _sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _sanitize_text(obj)
    if isinstance(obj, list):
        return [_sanitize_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_obj(v) for k, v in obj.items()}
    return obj


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_sanitize_obj(payload), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _export_versions(dest: Path) -> Path:
    repos = {
        "parent": ROOT,
        "backends/concir": ROOT / "backends" / "concir",
        "backends/unipn": ROOT / "backends" / "unipn",
        "backends/spn": ROOT / "backends" / "spn",
    }
    git_info: dict[str, Any] = {}
    for label, path in repos.items():
        _, head, _ = _run_text(["git", "rev-parse", "HEAD"], cwd=path)
        _, st, _ = _run_text(["git", "status", "--short"], cwd=path)
        git_info[label] = {
            "head": head.strip(),
            "dirty_files": [ln for ln in st.splitlines() if ln.strip()],
        }

    _, py_ver, _ = _run_text([sys.executable, "--version"])
    _, stable_rustc, _ = _run_text(["rustc", "+stable", "--version"])
    _, spn_rustc, _ = _run_text(["rustc", "+nightly-2026-11-25", "--version"])
    concir_bin = find_concir_backend()
    spn_bin = find_spn()

    def _rel_or_name(p: Path | None) -> str | None:
        if p is None:
            return None
        try:
            return p.resolve().relative_to(ROOT.resolve()).as_posix()
        except ValueError:
            return p.name

    payload = {
        "schema": "concir-r3-versions/1",
        "git_repos": git_info,
        "toolchains": {
            "python": py_ver.strip(),
            "concir_rustc_stable": stable_rustc.strip(),
            "spn_rustc_nightly": spn_rustc.strip(),
        },
        "r2_baseline_sha256": R2_BASELINE_SHA256,
        "binaries": {
            "concir_backend_name": concir_bin.name if concir_bin else None,
            "concir_backend_relpath": _rel_or_name(concir_bin),
            "concir_backend_sha256": _sha256_file(concir_bin),
            "spn_name": spn_bin.name if spn_bin else None,
            "spn_relpath": _rel_or_name(spn_bin),
            "spn_sha256": _sha256_file(spn_bin),
        },
    }
    return _write_json(dest / "versions_and_toolchains.json", payload)


def _export_vacuity(dest: Path, client: ConcirClient) -> Path:
    cmp = compare_r2_vs_r3_vacuity(client=client)
    ev = FrozenEvaluator()
    tasks = {t["task_id"]: t for t in _task_fixtures()}

    def _eval(task_obj: dict[str, Any], scir: dict[str, Any], contract: dict[str, Any] | None = None) -> dict[str, Any]:
        c = copy.deepcopy(contract or task_obj["frozen_contract"])
        gen = GeneratorTaskInput(task_obj["task_id"], task_obj["nl_spec"], {}, [], "v8-r3", "export_r3")
        spec = FrozenEvaluationSpec(task_obj["task_id"], c, requirements_clauses=task_obj["clauses"])
        return ev.evaluate_cir_candidate(
            arm_id="A0_direct_gen",
            model_id="offline_scripted_fixture",
            gen_input=gen,
            eval_spec=spec,
            candidate_cir=scir,
            method_accepted=True,
            client=client,
            data_source_kind="offline_scripted_fixture",
            tool_version="v8-r3",
        )

    t1 = tasks["task_lock_order"]
    t1_removed = copy.deepcopy(t1["safe_scir"])
    for fn in t1_removed["modules"][0]["functions"][1:]:
        fn["body"] = [{"sid": "s1", "kind": "return"}]
    t1_early = copy.deepcopy(t1["safe_scir"])
    t1_early["modules"][0]["functions"][1]["body"] = [
        {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
        {"sid": "s2", "kind": "mutex_unlock", "resource": "a"},
        {"sid": "s3", "kind": "mutex_lock", "resource": "b"},
        {"sid": "s4", "kind": "mutex_unlock", "resource": "b"},
        {"sid": "s5", "kind": "return"},
    ]
    t1_branch = copy.deepcopy(t1["safe_scir"])
    t1_branch["modules"][0]["resources"].append({"name": "flag", "kind": "var", "type": "Var", "base": "Bool", "init": False})
    t1_branch["modules"][0]["functions"][1]["body"] = [
        {"sid": "s1", "kind": "branch", "cond": "flag == true", "then": "s2", "else": "s6"},
        {"sid": "s2", "kind": "mutex_lock", "resource": "a"},
        {"sid": "s3", "kind": "mutex_lock", "resource": "b"},
        {"sid": "s4", "kind": "mutex_unlock", "resource": "b"},
        {"sid": "s5", "kind": "mutex_unlock", "resource": "a"},
        {"sid": "s6", "kind": "return"},
    ]
    t1_trunc_c = copy.deepcopy(t1["frozen_contract"])
    t1_trunc_c["bounds"] = {"max_states": 3}

    t2 = tasks["task_channel_handshake"]
    t2_removed = copy.deepcopy(t2["safe_scir"])
    for fn in t2_removed["modules"][0]["functions"][1:]:
        fn["body"] = [{"sid": "s1", "kind": "return"}]
    t2_one = copy.deepcopy(t2["safe_scir"])
    t2_one["modules"][0]["functions"][2]["body"] = [{"sid": "s1", "kind": "return"}]
    t2_v7 = copy.deepcopy(t2["safe_scir"])
    t2_v7["modules"][0]["functions"][1]["body"][0]["value"] = "7"

    payload = {
        "schema": "concir-r3-vacuity-evidence/1",
        "provenance": "real_concir_explore_on_scripted_scir_variants",
        "r2_vs_r3": cmp,
        "task_lock_order_variants": {
            "safe": _eval(t1, t1["safe_scir"]),
            "abba_buggy": _eval(t1, t1["buggy_scir"]),
            "removed_actions": _eval(t1, t1_removed),
            "early_release": _eval(t1, t1_early),
            "branch_skip": _eval(t1, t1_branch),
            "truncated_max_states_3": _eval(t1, t1["safe_scir"], contract=t1_trunc_c),
        },
        "task_channel_handshake_variants": {
            "safe": _eval(t2, t2["safe_scir"]),
            "value_7_unspecified": _eval(t2, t2_v7),
            "removed_actions": _eval(t2, t2_removed),
            "one_sided_send_only": _eval(t2, t2_one),
        },
    }
    return _write_json(dest / "r3_vacuity_comparison.json", payload)


def _export_scoring(dest: Path, client: ConcirClient, spn_bin: Path | None) -> Path:
    task = _task_fixtures()[0]
    gen = GeneratorTaskInput(task["task_id"], task["nl_spec"], {}, [], "v8-r3", "export_r3")
    ev = FrozenEvaluator()

    c_conj = {
        "name": "conj",
        "properties": [
            {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
            {"id": "other", "kind": "safety", "invariant": {"kind": "mutex_free", "resource": "main::a"}, "req": ["G1"]},
        ],
    }
    row_conj = ev.evaluate_cir_candidate(
        arm_id="A5_v8_full",
        model_id="test",
        gen_input=gen,
        eval_spec=FrozenEvaluationSpec(task["task_id"], c_conj, requirements_clauses={"G1": "dl and a free"}),
        candidate_cir=task["safe_scir"],
        method_accepted=True,
        client=client,
        tool_version="v8-r3",
    )
    row_rej = ev.evaluate_cir_candidate(
        arm_id="A0_direct_gen",
        model_id="test",
        gen_input=gen,
        eval_spec=FrozenEvaluationSpec(task["task_id"], c_conj, requirements_clauses={"G1": "dl and a free"}),
        candidate_cir=task["safe_scir"],
        method_accepted=False,
        client=client,
        tool_version="v8-r3",
    )
    c_unmap = {
        "name": "unmap",
        "properties": [
            {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
            {"id": "G2", "kind": "always_reachable", "goal": {"kind": "function_completed", "function": "main::w1"}, "req": ["G2"]},
        ],
    }
    row_unmap = ev.evaluate_cir_candidate(
        arm_id="A5_v8_full",
        model_id="test",
        gen_input=gen,
        eval_spec=FrozenEvaluationSpec(task["task_id"], c_unmap, requirements_clauses={"G1": "dl", "G2": "w1", "G3": "unmapped"}),
        candidate_cir=task["safe_scir"],
        method_accepted=True,
        client=client,
        tool_version="v8-r3",
    )

    rust_cases: dict[str, Any] = {}
    if spn_bin is not None:
        spec = {
            "program": "rust_eval",
            "version": "4.0.0",
            "entry": "main::main",
            "modules": [{
                "name": "main",
                "resources": [
                    {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                ],
                "functions": [
                    {"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"}, {"sid": "s2", "kind": "join", "handle": "h1"}, {"sid": "s3", "kind": "return"}]},
                    {"name": "w1", "kind": "normal", "body": [{"sid": "s1", "kind": "mutex_lock", "resource": "a"}, {"sid": "s2", "kind": "mutex_lock", "resource": "b"}, {"sid": "s3", "kind": "mutex_unlock", "resource": "b"}, {"sid": "s4", "kind": "mutex_unlock", "resource": "a"}, {"sid": "s5", "kind": "return"}]},
                ],
            }],
        }
        contract = {
            "name": "c",
            "properties": [{"id": "dl", "kind": "deadlock_free"}],
            "preserved": [{"kind": "reachable", "description": "joint", "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]}}],
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            def _mk(name: str, rs: str) -> Path:
                cdir = root / name
                (cdir / "src").mkdir(parents=True, exist_ok=True)
                (cdir / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
                (cdir / "src" / "main.rs").write_text(rs, encoding="utf-8")
                return cdir
            joint_rs = 'use std::sync::{Arc, Mutex};\nstruct S { a: Mutex<()>, b: Mutex<()> }\nfn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\nfn main() { let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) }); let s1 = Arc::clone(&s); std::thread::spawn(move || w1(s1)).join().unwrap(); }\n'
            c_joint = _mk("joint", joint_rs)
            c_early = _mk("early", joint_rs.replace("let _a = s.a.lock().unwrap();", "{ let _a = s.a.lock().unwrap(); }"))
            c_bad = _mk("bad", 'fn main() { let x: i32 = "oops"; }\n')
            dangling_err = None
            try:
                evaluate_rust_crate_against_clauses(crate_dir=c_joint, spec_program=spec, frozen_contract=contract, clauses=["safety", "acquire", "ghost"], clause_to_predicates={"safety": ["dl"], "acquire": ["joint"], "ghost": ["nonexistent_id"]}, concir_client=client, spn_binary=spn_bin, strict_mapping=True)
            except ValueError as exc:
                dangling_err = str(exc)
            c_safety = {
                "name": "c_safety",
                "properties": [
                    {"id": "dl", "kind": "deadlock_free"},
                    {"id": "no_joint", "kind": "safety", "invariant": {"kind": "never_holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]}},
                ],
                "preserved": [],
            }
            c_ren = copy.deepcopy(contract)
            c_ren["preserved"][0]["description"] = "deadlock_joint"
            rust_cases = {
                "provenance": "real_spn_extraction_and_concir_verify_refinement",
                "strict_dangling_rejected": dangling_err,
                "lenient_unmapped": evaluate_rust_crate_against_clauses(crate_dir=c_joint, spec_program=spec, frozen_contract=contract, clauses=["safety", "acquire", "ghost"], clause_to_predicates={"safety": ["dl"], "acquire": ["joint"], "ghost": ["nonexistent_id"]}, concir_client=client, spn_binary=spn_bin, strict_mapping=False),
                "joint_safety_never_holds_all_fail": evaluate_rust_crate_against_clauses(crate_dir=c_joint, spec_program=spec, frozen_contract=c_safety, clauses=["safety", "no_joint"], clause_to_predicates={"safety": ["dl"], "no_joint": ["no_joint"]}, concir_client=client, spn_binary=spn_bin),
                "early_renamed_deadlock_joint_invariant": evaluate_rust_crate_against_clauses(crate_dir=c_early, spec_program=spec, frozen_contract=c_ren, clauses=["safety", "acquire"], clause_to_predicates={"safety": ["dl"], "acquire": ["deadlock_joint"]}, concir_client=client, spn_binary=spn_bin),
                "fail_compile_zero_coverage": evaluate_rust_crate_against_clauses(crate_dir=c_bad, spec_program=spec, frozen_contract=contract, clauses=["safety", "acquire"], clause_to_predicates={"safety": ["dl"], "acquire": ["joint"]}, concir_client=client, spn_binary=spn_bin, arm_id="A5_v8_full", method_accepted=True),
            }

    return _write_json(
        dest / "r3_rust_and_clause_scoring.json",
        {
            "schema": "concir-r3-scoring-evidence/1",
            "evaluator_version": EVALUATOR_VERSION,
            "cir_clause_cases": {
                "two_pred_one_clause_conjunctive": row_conj,
                "method_rejected_keeps_candidate_verdicts": row_rej,
                "two_of_three_unmapped_fraction": row_unmap,
            },
            "rust_clause_cases": rust_cases,
        },
    )


def _export_plan_impl_dynamic(dest: Path, client: ConcirClient, spn_bin: Path | None) -> Path:
    s = _sample_intent_json(workers=2)
    s["contract"]["properties"][1]["non_vacuous"] = True
    drop_nv = copy.deepcopy(s)
    drop_nv["contract"]["properties"][1]["non_vacuous"] = False
    t = copy.deepcopy(_task_fixtures()[0]["intent_raw"])
    swap_mod = copy.deepcopy(t)
    swap_mod["entities"]["roles"][1] = "other::w2"
    swap_mod["subtasks"][1].update(module="other", target_functions=["other::w2"])
    dangling_scir = copy.deepcopy(t)
    dangling_scir["requirement_mappings"][0]["scir_targets"] = ["main::w1", "main::ghost_fn"]

    # Real cross-module summarize + modular verify_refinement when SPN is available
    real_cross_mod: dict[str, Any] = {}
    if spn_bin is not None:
        cross_spec = {
            "program": "cross_mod",
            "version": "4.0.0",
            "entry": "main::main",
            "modules": [
                {
                    "name": "mod_a",
                    "provides": {"resources": ["m_a"], "functions": ["helper_a"]},
                    "requires": {"resources": [], "functions": []},
                    "resources": [{"name": "m_a", "kind": "sync", "type": "Mutex", "mode": "Sync"}],
                    "functions": [{"name": "helper_a", "kind": "normal", "body": [{"sid": "s1", "kind": "mutex_lock", "resource": "m_a"}, {"sid": "s2", "kind": "mutex_unlock", "resource": "m_a"}, {"sid": "s3", "kind": "return"}]}],
                },
                {
                    "name": "main",
                    "provides": {"resources": [], "functions": ["main"]},
                    "requires": {"resources": [], "functions": ["mod_a::helper_a"]},
                    "resources": [],
                    "functions": [{"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "call", "func": "mod_a::helper_a", "args": []}, {"sid": "s2", "kind": "return"}]}],
                },
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "cross.cir.json"
            sp.write_text(json.dumps(cross_spec), encoding="utf-8")
            sum_r = client.summarize(sp)
            real_cross_mod = {
                "provenance": "real_concir_summarize_multi_module",
                "kind": sum_r.kind,
                "status": sum_r.status,
                "modules": [m.get("name") for m in (sum_r.payload or {}).get("modules", [])],
                "cross_module_lock_cycle": (sum_r.payload or {}).get("cross_module_lock_cycle"),
            }

    # P0-3a: Plan gates (unattended + allow_requirement_change rejection & bundle hash binding)
    plan_gates: dict[str, Any] = {"provenance": "real_concir_and_planning_workflow"}
    s_live = copy.deepcopy(s)
    s_live["contract"]["properties"][1] = {
        "id": "p_live",
        "kind": "always_reachable",
        "goal": {"kind": "function_completed", "function": "main::w1"},
        "req": ["G2"],
    }
    weak_intent = copy.deepcopy(s_live)
    weak_intent["contract"]["properties"][1]["kind"] = "reachability"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        p_client = ConcirClient(client.binary, workdir=root / "plan_calls")
        base_bundle = create_plan(
            "Two workers transfer safely.",
            client=p_client,
            out_dir=root / "base",
            approve=True,
            unattended=True,
            intent_provider=ScriptedProvider([{"text": json.dumps(s_live)}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
        )
        plan_gates["unattended_approval_source"] = base_bundle.approval_source
        try:
            revise_plan(
                base_bundle,
                "weaken",
                client=p_client,
                out_dir=root / "conflict",
                allow_requirement_change=True,
                unattended=True,
                approve=True,
                intent_provider=ScriptedProvider([{"text": json.dumps(weak_intent)}]),
                scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
            )
            plan_gates["unattended_req_change_rejected"] = False
        except ValueError as exc:
            plan_gates["unattended_req_change_rejected"] = True
            plan_gates["unattended_req_change_error"] = str(exc)

        tampered = PlanBundle.load(root / "base")
        tampered.authorized_intent = copy.deepcopy(weak_intent)
        try:
            revise_plan(
                tampered,
                "retry",
                client=p_client,
                out_dir=root / "tampered",
                unattended=True,
                approve=True,
                intent_provider=ScriptedProvider([{"text": json.dumps(weak_intent)}]),
                scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
            )
            plan_gates["tampered_hash_rejected_revise"] = False
        except ValueError as exc:
            plan_gates["tampered_hash_rejected_revise"] = True
            plan_gates["tampered_hash_error"] = str(exc)
        res_blocked = build_approved_plan(
            root / "base",
            client=p_client,
            out_dir=root / "build_ok",
            hole_provider=ScriptedProvider([{"text": "{}"}]),
        )
        plan_gates["clean_bundle_build_status"] = res_blocked.status

    # P0-3b: Impl net attribution (constructed graphs + real SPN multi-instance + mocked modular summary)
    impl_net_checks: dict[str, Any] = {}
    _, base_net = _split_lock_model_and_net()
    base_net["states"][-1]["completed_functions"] = ["main::w1"]
    for tr in base_net["transitions"]:
        tr["fn_def_path"] = "main::w1"
    inst_spec = {
        "program": "rust_eval",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [{
            "name": "main",
            "resources": [
                {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
            ],
            "functions": [
                {"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"}, {"sid": "s2", "kind": "join", "handle": "h1"}, {"sid": "s3", "kind": "return"}]},
                {"name": "w1", "kind": "normal", "body": [{"sid": "s1", "kind": "mutex_lock", "resource": "a"}, {"sid": "s2", "kind": "mutex_lock", "resource": "b"}, {"sid": "s3", "kind": "mutex_unlock", "resource": "b"}, {"sid": "s4", "kind": "mutex_unlock", "resource": "a"}, {"sid": "s5", "kind": "return"}]},
            ],
        }],
    }
    inst_contract = {
        "name": "inst_check",
        "properties": [{"id": "dl", "kind": "deadlock_free"}],
        "preserved": [{"kind": "reachable", "description": "joint", "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]}}],
    }
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sp_inst = root / "spec.json"
        cp_inst = root / "contract.json"
        sp_inst.write_text(json.dumps(inst_spec), encoding="utf-8")
        cp_inst.write_text(json.dumps(inst_contract), encoding="utf-8")
        for label, holders, incomplete in [
            ("constructed_explicit_split", [{"instance_id": "i1", "function": "main::w1", "held_locks": ["main::a"]}, {"instance_id": "i2", "function": "main::w1", "held_locks": ["main::b"]}], None),
            ("constructed_missing_instance", None, None),
            ("constructed_duplicate_instance_id", [{"instance_id": "i1", "function": "main::w1", "held_locks": ["main::a"]}, {"instance_id": "i1", "function": "main::w1", "held_locks": ["main::b"]}], None),
        ]:
            n = copy.deepcopy(base_net)
            if incomplete is not None:
                n["lock_attribution_complete"] = incomplete
            if holders is not None:
                n["states"][2]["lock_holders"] = holders
            np = root / f"{label}.json"
            np.write_text(json.dumps(n), encoding="utf-8")
            rr = client.verify_refinement(sp_inst, np, contract_path=cp_inst)
            impl_net_checks[label] = {
                "provenance": "constructed_impl_graph",
                "outcome": rr.status,
                "impl_net_valid": (rr.payload or {}).get("impl_net_valid"),
                "extraction_warnings": (rr.payload or {}).get("extraction_warnings"),
            }
        if spn_bin is not None:
            rust_two_w1 = (
                "use std::sync::{Arc, Mutex};\n"
                "struct S { a: Mutex<()>, b: Mutex<()> }\n"
                "fn w1(s: Arc<S>, take_a: bool) {\n"
                "    if take_a { let _a = s.a.lock().unwrap(); }\n"
                "    else { let _b = s.b.lock().unwrap(); }\n"
                "}\n"
                "fn main() {\n"
                "    let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) });\n"
                "    let s1 = Arc::clone(&s); let s2 = Arc::clone(&s);\n"
                "    let h1 = std::thread::spawn(move || w1(s1, true));\n"
                "    let h2 = std::thread::spawn(move || w1(s2, false));\n"
                "    h1.join().unwrap(); h2.join().unwrap();\n"
                "}\n"
            )
            real_multi = _export_real_spn_impl_net(spn_bin, root / "multi_spn", rust_two_w1)
            mp = root / "real_multi.json"
            mp.write_text(json.dumps(real_multi), encoding="utf-8")
            spec_multi = {
                "program": "rust_two_w1_spec",
                "version": "4.0.0",
                "entry": "main::main",
                "modules": [{
                    "name": "main",
                    "resources": [
                        {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                        {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                        {"name": "flag", "kind": "var", "type": "Var", "base": "Bool", "init": True},
                    ],
                    "functions": [
                        {"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"}, {"sid": "s2", "kind": "spawn", "func": "w1", "handle": "h2"}, {"sid": "s3", "kind": "write_shared", "resource": "flag", "expr": "false"}, {"sid": "s4", "kind": "write_shared", "resource": "flag", "expr": "true"}, {"sid": "s5", "kind": "write_shared", "resource": "flag", "expr": "false"}, {"sid": "s6", "kind": "join", "handle": "h1"}, {"sid": "s7", "kind": "join", "handle": "h2"}, {"sid": "s8", "kind": "return"}]},
                        {"name": "w1", "kind": "normal", "body": [{"sid": "s1", "kind": "branch", "cond": "flag == true", "then": "s2", "else": "s5"}, {"sid": "s2", "kind": "mutex_lock", "resource": "a"}, {"sid": "s3", "kind": "mutex_unlock", "resource": "a"}, {"sid": "s4", "kind": "goto", "target": "s8"}, {"sid": "s5", "kind": "mutex_lock", "resource": "b"}, {"sid": "s6", "kind": "mutex_unlock", "resource": "b"}, {"sid": "s7", "kind": "goto", "target": "s8"}, {"sid": "s8", "kind": "return"}]},
                    ],
                }],
            }
            sp_multi = root / "spec_multi.json"
            sp_multi.write_text(json.dumps(spec_multi), encoding="utf-8")
            rr_multi = client.verify_refinement(sp_multi, mp, contract_path=cp_inst)
            impl_net_checks["real_spn_multi_instance_rust"] = {
                "provenance": "real_rust_spn_extraction",
                "spn_single_instance_functions": real_multi.get("single_instance_functions"),
                "spn_lock_attribution_complete": real_multi.get("lock_attribution_complete"),
                "outcome": rr_multi.status,
                "check_statuses": (rr_multi.payload or {}).get("check_statuses"),
                "extraction_warnings": (rr_multi.payload or {}).get("extraction_warnings"),
            }

        # Mocked modular summary propagation
        mod_spec = root / "mod_spec.json"
        mod_cmap = root / "mod_cmap.json"
        mod_spec.write_text(json.dumps({
            "program": "mod_check",
            "version": "4.0.0",
            "entry": "first::main",
            "modules": [
                {"name": "first", "resources": [], "functions": [{"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "return"}]}]},
                {"name": "second", "resources": [], "functions": []},
            ],
        }), encoding="utf-8")
        mod_cmap.write_text("{}", encoding="utf-8")
        good_rep = StaticVerificationReport(status="pass", plugin="fixture")
        mod_cases: dict[str, Any] = {"provenance": "mocked_module_summary"}
        for mkind, mstatus, label in [("semantic", "unknown", "global_unknown"), ("error", "tool_error", "global_tool_error")]:
            mc = mock.Mock()
            mc.summarize.return_value = SimpleNamespace(kind=mkind, status=mstatus, payload={}, error="summary failed" if mkind == "error" else None)
            with mock.patch.object(SpnMirRefinementPlugin, "_run_spn_and_refinement", return_value=good_rep):
                mrep = SpnMirRefinementPlugin(client=mc, modular=True).verify(skeleton_dir=root, filled_dir=root, spec_path=mod_spec, codegen_map_path=mod_cmap)
            mod_cases[label] = {"status": mrep.status, "global_lock_order_acyclic": mrep.checks.get("global_lock_order_acyclic")}
        mc_p = mock.Mock()
        mc_p.summarize.return_value = SimpleNamespace(kind="semantic", status="pass", payload={}, error=None)
        with mock.patch.object(SpnMirRefinementPlugin, "_run_spn_and_refinement", return_value=good_rep):
            prep = SpnMirRefinementPlugin(client=mc_p, modular=True, focus_modules=["first"]).verify(skeleton_dir=root, filled_dir=root, spec_path=mod_spec, codegen_map_path=mod_cmap)
        mod_cases["partial_modules"] = {
            "status": prep.status,
            "verification_scope": prep.metadata.get("verification_scope"),
            "is_global_verdict": prep.metadata.get("is_global_verdict"),
            "unchecked_modules": prep.metadata.get("unchecked_modules"),
        }
        impl_net_checks["modular_summary_propagation"] = mod_cases

    # Real native E2E conformance + empty trace check + controlled mutations
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        empty_jsonl = root / "empty.jsonl"
        empty_jsonl.write_text("", encoding="utf-8")
        spec_p = root / "spec.cir.json"
        spec_p.write_text(json.dumps(_task_fixtures()[0]["safe_scir"]), encoding="utf-8")
        empty_conform = dynamic.conform_all(
            spec_p,
            [dynamic.TraceRun("native", 0, str(empty_jsonl), False, 0, 1)],
            binary=client.binary,
            planned_native_runs=1,
            planned_miri_seeds=0,
        )
        observed_runs: list[tuple[Path, list[dynamic.TraceRun]]] = []
        real_conform = dynamic.conform_all

        def _capture_conform(program: Path, traces: list[dynamic.TraceRun], **kwargs: Any) -> dict[str, Any]:
            observed_runs.append((program, traces))
            return real_conform(program, traces, **kwargs)

        with mock.patch("concplan.pipeline.e2e.conform_all", side_effect=_capture_conform):
            ok_e2e = run_e2e_pipeline(
                requirements="G1: deadlock_free across lock_a and lock_b. G2: w1 completes.",
                contract=_sample_intent_json(workers=2)["contract"],
                client=ConcirClient(client.binary, workdir=root / "calls"),
                cir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "2", "h_w2": "2"})}]),
                out_dir=root / "native_ok",
                run_dynamic_conform=True,
                native_runs=2,
                miri_seeds=0,
                codegen_mode="mechanical",
                max_escalations=0,
            )
        prog_path, trace_runs = observed_runs[0]
        tr0 = trace_runs[0]
        rep_dup = real_conform(prog_path, [tr0, tr0], binary=client.binary, planned_native_runs=2, planned_miri_seeds=0)
        rep_kind = real_conform(prog_path, [tr0], binary=client.binary, planned_native_runs=0, planned_miri_seeds=1)
        rep_exit = real_conform(prog_path, [replace(tr0, exit_code=101)], binary=client.binary, planned_native_runs=1, planned_miri_seeds=0)
        dyn_mutations = {
            "provenance": "controlled_metadata_mutation_on_real_trace",
            "duplicate_index": {"passed": rep_dup["passed"], "verdict": rep_dup["verdict"], "duplicate_run": rep_dup["duplicate_run"]},
            "wrong_kind_native_as_miri": {"passed": rep_kind["passed"], "verdict": rep_kind["verdict"], "wrong_kind": rep_kind["wrong_kind"]},
            "nonzero_exit_101": {"passed": rep_exit["passed"], "verdict": rep_exit["verdict"], "nonzero_exit": rep_exit["nonzero_exit"]},
        }

    payload = {
        "schema": "concir-r3-plan-impl-dynamic/1",
        "diff_checks": {
            "non_vacuous_drop_preserved": diff_intent_contracts(s, drop_nv).preserves_requirements,
            "cross_module_worker_swap_preserved": diff_intent_contracts(t, swap_mod).preserves_requirements,
            "dangling_scir_target_preserved": diff_intent_contracts(t, dangling_scir).preserves_requirements,
        },
        "plan_gates": plan_gates,
        "impl_net_attribution": impl_net_checks,
        "real_cross_module_summarize": real_cross_mod,
        "dynamic_checks": {
            "real_empty_jsonl_conform": empty_conform,
            "dynamic_controlled_mutations": dyn_mutations,
            "real_native_2run_e2e": {
                "provenance": "real_compiled_rust_native_traces",
                "status": ok_e2e.status,
                "dynamic_conformance_status": ok_e2e.dynamic_conformance_status,
                "dynamic_report": ok_e2e.dynamic_report,
            },
        },
    }
    return _write_json(dest / "r3_plan_impl_dynamic.json", payload)


def _export_matrix_and_ablations(dest: Path, client: ConcirClient, spn_bin: Path | None) -> Path:
    cf_out = run_offline_control_flow_matrix(client=client, out_dir=dest / "offline_control_flow")
    ab_out = run_ablation_scenarios(client=client, out_dir=dest / "ablations")
    rust_out: dict[str, Any] = {}
    if spn_bin is not None:
        rust_out = run_rust_common_eval_matrix(client=client, spn_binary=spn_bin, out_dir=dest / "rust_matrix")

    r2_res_path = ROOT / "docs" / "review" / "r2_evidence" / "offline_control_flow" / "offline_control_flow_results.json"
    fairness_mutations: dict[str, Any] = {}
    if r2_res_path.is_file():
        data = json.loads(r2_res_path.read_text(encoding="utf-8-sig"))
        original = data["records"]
        manifest = data["manifest"]
        fairness_mutations["baseline_comparable"] = validate_matrix_fairness(original, manifest=manifest)["comparable"]
        for label in ("rep", "model", "plus", "unexecuted", "no_hash", "overspend", "mixed_source"):
            mut = copy.deepcopy(original)
            if label == "rep":
                mut[0]["rep"] = 888
            elif label == "model":
                mut[0]["model_id"] = "other_model"
            elif label == "plus":
                mut.append({**mut[0], "rep": 777})
            elif label == "unexecuted":
                mut[0]["evaluator_status"] = "not_executed"
                mut[0]["rf_all_contribution"] = None
            elif label == "no_hash":
                for r in mut:
                    r.pop("contract_sha256", None)
            elif label == "overspend":
                mut[0]["actual_consumption"]["calls"] = 999
            elif label == "mixed_source":
                mut[0]["data_source_kind"] = "other_source"
            chk = validate_matrix_fairness(mut, manifest=manifest)
            fairness_mutations[label] = {"comparable": chk["comparable"], "errors": chk["errors"]}

    disjoint_a0 = [
        {"task_id": "t1", "arm_id": "A0_direct_gen", "model_id": "m1", "rep": 0, "evaluator_version": "e_r3", "contract_sha256": "c1", "data_source_kind": "live_eval", "evaluator_status": "fail", "rf_all_contribution": 0.0},
        {"task_id": "t2", "arm_id": "A0_direct_gen", "model_id": "m1", "rep": 0, "evaluator_version": "e_r3", "contract_sha256": "c2", "data_source_kind": "live_eval", "evaluator_status": "fail", "rf_all_contribution": 0.0},
    ]
    disjoint_a5 = [{**r, "arm_id": "A5_v8_full", "model_id": "different", "rep": 888, "rf_all_contribution": 1.0} for r in disjoint_a0]
    disjoint_boot = {
        "provenance": "controlled_metadata_mutation",
        **paired_task_cluster_bootstrap(disjoint_a0, disjoint_a5, iters=50),
    }

    a9_rejection: dict[str, Any] = {"provenance": "controlled_invalid_a9_fixture"}
    with tempfile.TemporaryDirectory() as td:
        p_bad = Path(td) / "garbage.json"
        p_bad.write_text(json.dumps({"schema": "concir-external-agent-artifact/1", "candidate_rust_files": {"x": "not a crate"}}), encoding="utf-8")
        try:
            import_external_agent_artifact(p_bad, task_id="requested")
            a9_rejection["rejected"] = False
        except ValueError as exc:
            a9_rejection["rejected"] = True
            a9_rejection["error"] = str(exc)

    return _write_json(
        dest / "r3_matrix_and_ablations.json",
        {
            "schema": "concir-r3-matrix-ablations/1",
            "offline_control_flow_fairness": cf_out["fairness"],
            "offline_control_flow_boot": cf_out["boot_a5_vs_a0"],
            "fairness_mutations_on_r2_evidence": fairness_mutations,
            "disjoint_pair_bootstrap": disjoint_boot,
            "a9_strict_import_rejection": a9_rejection,
            "ablation_scenarios_summary": {
                k: {
                    arm: {
                        "evaluator_status": rec.get("evaluator_status"),
                        "method_accepted": rec.get("method_accepted"),
                        "clause_rc": rec.get("clause_rc"),
                        "clause_rf": rec.get("clause_rf"),
                        "calls": (rec.get("actual_consumption") or {}).get("calls"),
                        "gen_input_sha256": rec.get("gen_input_sha256"),
                    }
                    for arm, rec in v["arms"].items()
                }
                for k, v in ab_out["scenarios"].items()
            },
            "rust_common_matrix_summary": {
                "arm_invariance_verified": rust_out.get("arm_invariance_verified"),
                "records": [
                    {
                        "arm_id": r["arm_id"],
                        "variant": r["variant"],
                        "method_accepted": r["method_accepted"],
                        "rc": r["rc"],
                        "rf": r["rf"],
                        "clause_statuses": r["clause_statuses"],
                    }
                    for r in rust_out.get("records", [])
                ],
            },
        },
    )


def _export_end_to_end_trace(dest: Path, client: ConcirClient, spn_bin: Path | None) -> Path:
    task = _task_fixtures()[0]
    spec_obj = task["safe_scir"]
    contract_obj = task["frozen_contract"]
    eval_spec = FrozenEvaluationSpec(
        task_id=task["task_id"],
        frozen_contract=contract_obj,
        requirements_clauses=task["clauses"],
    )
    cmap = build_clause_predicate_map(eval_spec, strict=True)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sp = root / "spec.cir.json"
        cp = root / "contract.json"
        sp.write_text(json.dumps(spec_obj, indent=2), encoding="utf-8")
        cp.write_text(json.dumps(contract_obj, indent=2), encoding="utf-8")
        explore_res = client.explore(sp, cp)
        g3_model_prop = next(
            (p for p in (explore_res.payload or {}).get("properties", []) if p.get("id") == "G3"),
            None,
        )

        rust_trace: dict[str, Any] = {}
        if spn_bin is not None:
            cdir = root / "crate"
            (cdir / "src").mkdir(parents=True, exist_ok=True)
            (cdir / "Cargo.toml").write_text('[package]\nname = "e2e_trace"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
            (cdir / "src" / "main.rs").write_text(
                'use std::sync::{Arc, Mutex};\n'
                'struct S { a: Mutex<()>, b: Mutex<()> }\n'
                'fn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n'
                'fn w2(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n'
                'fn main() {\n'
                '  let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) });\n'
                '  let s1 = Arc::clone(&s); let s2 = Arc::clone(&s);\n'
                '  let h1 = std::thread::spawn(move || w1(s1));\n'
                '  let h2 = std::thread::spawn(move || w2(s2));\n'
                '  h1.join().unwrap(); h2.join().unwrap();\n'
                '}\n',
                encoding="utf-8",
            )
            rust_eval = evaluate_rust_crate_against_clauses(
                crate_dir=cdir,
                spec_program=spec_obj,
                frozen_contract={
                    "name": "e2e_impl_subset",
                    "properties": [{"id": "G1", "kind": "deadlock_free", "req": ["G1"]}],
                    "preserved": [
                        {
                            "id": "G3",
                            "kind": "reachable",
                            "description": "w1 holds a and b jointly",
                            "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                            "req": ["G3"],
                        }
                    ],
                },
                clauses=["G1", "G3"],
                clause_to_predicates={"G1": ["G1"], "G3": ["G3"]},
                concir_client=client,
                spn_binary=spn_bin,
                arm_id="A5_v8_full",
                method_accepted=True,
                out_dir=root / "rust_eval_work",
            )
            impl_net_path = root / "rust_eval_work" / "impl_net.json"
            impl_net = json.loads(impl_net_path.read_text(encoding="utf-8")) if impl_net_path.is_file() else {}
            sample_joint_state = next(
                (st for st in impl_net.get("states", []) if len(st.get("held_locks") or []) == 2),
                None,
            )
            rust_trace = {
                "rust_crate_main_rs": (cdir / "src" / "main.rs").read_text(encoding="utf-8"),
                "spn_single_instance_functions": impl_net.get("single_instance_functions"),
                "spn_lock_attribution_complete": impl_net.get("lock_attribution_complete"),
                "spn_sample_joint_state": sample_joint_state,
                "verify_refinement_obligation_results": (rust_eval.get("refinement_report") or {}).get("obligation_results"),
                "final_rust_clause_scores": {
                    "rc": rust_eval.get("rc"),
                    "rf": rust_eval.get("rf"),
                    "clause_statuses": rust_eval.get("clause_statuses"),
                },
            }

    w1_body = next(fn["body"] for fn in spec_obj["modules"][0]["functions"] if fn["name"] == "w1")
    return _write_json(
        dest / "r3_end_to_end_trace.json",
        {
            "schema": "concir-r3-end-to-end-trace/1",
            "task_id": task["task_id"],
            "nl_requirement": task["nl_spec"],
            "clause_id": "G3",
            "clause_text": task["clauses"]["G3"],
            "predicate_id": "G3",
            "contract_property_spec": next(p for p in contract_obj["properties"] if p["id"] == "G3"),
            "clause_to_predicate_map": cmap,
            "scir_w1_statements_with_sids": w1_body,
            "model_explore_result": {
                "outcome": explore_res.status,
                "states_explored": (explore_res.payload or {}).get("states_explored"),
                "g3_property_result": g3_model_prop,
            },
            "impl_spn_and_refinement": rust_trace,
        },
    )


def _export_manifest_and_diff(dest: Path, baseline_path: Path) -> Path:
    repos = {
        "parent": ROOT,
        "backends/concir": ROOT / "backends" / "concir",
        "backends/unipn": ROOT / "backends" / "unipn",
        "backends/spn": ROOT / "backends" / "spn",
    }
    ignore_prefixes = (
        ".venv/",
        "target/",
        "__pycache__/",
        ".pytest_cache/",
        "docs/review/r1_evidence/",
        "docs/review/r2_evidence/",
        "docs/review/r3_evidence/",
    )

    def _keep(rel: str) -> bool:
        norm = rel.replace("\\", "/")
        if any(norm.startswith(px) or f"/{px}" in norm for px in ignore_prefixes):
            return False
        if norm.endswith(".pyc") or norm.endswith(".env") or norm == ".env":
            return False
        return True

    manifest_repos: dict[str, Any] = {}
    patch_chunks: list[str] = []
    baseline_data = {}
    baseline_ref: str | None = None
    if baseline_path.is_file():
        baseline_data = json.loads(baseline_path.read_text(encoding="utf-8-sig"))
        _write_json(dest / "r2_baseline_inventory.json", baseline_data)
        baseline_ref = "r2_baseline_inventory.json"
    base_repos = baseline_data.get("repos") or {}

    all_added_refs: list[str] = []
    all_modified_refs: list[str] = []

    for label, rpath in repos.items():
        _, head, _ = _run_text(["git", "rev-parse", "HEAD"], cwd=rpath)
        _, mod_out, _ = _run_text(["git", "diff", "--name-only", "HEAD"], cwd=rpath)
        _, untr_out, _ = _run_text(["git", "ls-files", "--others", "--exclude-standard"], cwd=rpath)
        _, ls_out, _ = _run_text(["git", "ls-files"], cwd=rpath)

        modified_tracked = [ln.strip() for ln in mod_out.splitlines() if ln.strip() and _keep(ln.strip()) and (rpath / ln.strip()).is_file()]
        untracked_now = sorted({ln.strip() for ln in untr_out.splitlines() if ln.strip() and _keep(ln.strip()) and (rpath / ln.strip()).is_file()})
        all_now = sorted({ln.strip() for ln in ls_out.splitlines() if ln.strip() and _keep(ln.strip()) and (rpath / ln.strip()).is_file()} | set(untracked_now))

        base_entry = base_repos.get(label) or {}
        base_files_meta = base_entry.get("files") or {}
        base_files = {k for k in base_files_meta.keys() if _keep(k)}

        added_since_r2 = sorted(set(all_now) - base_files) if base_files else untracked_now
        modified_since_r2 = sorted(
            f for f in (set(all_now) & base_files)
            if _sha256_file(rpath / f) != (base_files_meta.get(f) or {}).get("sha256")
        ) if base_files else []
        deleted_since_r2 = sorted(base_files - set(all_now)) if base_files else []

        for f in added_since_r2:
            all_added_refs.append(f"{label}/{f}")
        for f in modified_tracked:
            all_modified_refs.append(f"{label}/{f}")

        manifest_repos[label] = {
            "head": head.strip(),
            "modified_tracked": modified_tracked,
            "untracked_files": untracked_now,
            "added_since_r2_baseline": added_since_r2,
            "modified_since_r2_baseline": modified_since_r2,
            "deleted_since_r2_baseline": deleted_since_r2,
            "total_files": len(all_now),
        }
        _, diff_txt, _ = _run_text(["git", "diff", "HEAD"], cwd=rpath)
        if diff_txt.strip():
            patch_chunks.append(f"===== GIT DIFF ({label}) =====\n{diff_txt}")
        # Explicitly include untracked newly added R3 source/test/script/doc files so nothing is lost.
        for uf in untracked_now:
            fpath = rpath / uf
            if fpath.is_file() and fpath.suffix.lower() in {".py", ".ps1", ".rs", ".toml", ".json", ".md"} and fpath.stat().st_size < 256_000:
                patch_chunks.append(
                    f"===== UNTRACKED NEW FILE ({label}/{uf}) =====\n{fpath.read_text(encoding='utf-8', errors='replace')}\n"
                )

    patch_text = _sanitize_text("\n".join(patch_chunks))
    patch_file = dest / "r3_changes.patch"
    patch_file.write_text(patch_text, encoding="utf-8")
    missing_from_patch = [
        ref for ref in all_added_refs
        if f"===== UNTRACKED NEW FILE ({ref}) =====" not in patch_text and ref.split("/", 1)[1] not in patch_text
    ]
    return _write_json(
        dest / "file_manifest_and_diff.json",
        {
            "schema": "concir-r3-manifest-diff/1",
            "r2_baseline_inventory": baseline_ref,
            "patch_bundle_file": "r3_changes.patch",
            "r3_changes_patch_sha256": _sha256_file(patch_file),
            "recovery_check": {
                "all_added_files_accounted": len(missing_from_patch) == 0,
                "missing_from_patch": missing_from_patch,
                "added_count": len(all_added_refs),
                "modified_tracked_count": len(all_modified_refs),
            },
            "repos": manifest_repos,
        },
    )


def _run_hygiene_and_boundary_check(evidence_dir: Path, baseline_path: Path) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    scanned = 0
    for path in sorted(evidence_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.name in ("hygiene_report.json", "versions_and_toolchains.json", "file_manifest_and_diff.json", "r3_changes.patch"):
            continue
        if path.suffix.lower() not in (".json", ".csv", ".md", ".rs", ".txt"):
            continue
        scanned += 1
        txt = path.read_text(encoding="utf-8", errors="replace")
        for label, pat in _SECRET_AND_PATH_PATTERNS:
            if pat.search(txt):
                findings.append({"file": path.relative_to(evidence_dir).as_posix(), "pattern": label})

    # Verify untouched boundaries against third_party and R1/R2 baseline hashes.
    _, st_tp, _ = _run_text(["git", "status", "--short", "--", "backends/third_party"], cwd=ROOT)
    third_party_dirty = [ln for ln in st_tp.splitlines() if ln.strip()]

    protected_prefixes = (
        "docs/review/R1_TOOL_REPORT.md",
        "docs/review/R2_TOOL_REPORT.md",
        "docs/review/r1_evidence/",
        "docs/review/r2_evidence/",
    )
    r12_checked = 0
    r12_mismatches: list[dict[str, str]] = []
    if baseline_path.is_file():
        b_files = ((json.loads(baseline_path.read_text(encoding="utf-8-sig")).get("repos") or {}).get("parent") or {}).get("files") or {}
        expected_prot = {k: (v or {}).get("sha256") for k, v in b_files.items() if k.startswith(protected_prefixes)}
        r12_checked = len(expected_prot)
        for rel, exp_sha in sorted(expected_prot.items()):
            cur_sha = _sha256_file(ROOT / rel)
            if cur_sha != exp_sha:
                r12_mismatches.append({"file": rel, "expected_sha256": str(exp_sha), "actual_sha256": str(cur_sha)})
        for ev_dir_name in ("docs/review/r1_evidence", "docs/review/r2_evidence"):
            ev_dir = ROOT / ev_dir_name
            if ev_dir.is_dir():
                for disk_f in sorted(ev_dir.rglob("*")):
                    if disk_f.is_file():
                        rel = disk_f.relative_to(ROOT).as_posix()
                        if rel not in expected_prot:
                            r12_mismatches.append({"file": rel, "expected_sha256": "<absent>", "actual_sha256": str(_sha256_file(disk_f))})

    paper_repo = Path(r"E:\PaperRepo\papers\ConcPlanVerify")
    paper_dirty: list[str] = []
    if paper_repo.exists() and (paper_repo / ".git").exists():
        _, st_p, _ = _run_text(["git", "status", "--short"], cwd=paper_repo)
        paper_dirty = [ln for ln in st_p.splitlines() if ln.strip()]

    report = {
        "schema": "concir-r3-hygiene-report/1",
        "files_scanned": scanned,
        "clean": len(findings) == 0 and len(r12_mismatches) == 0 and len(third_party_dirty) == 0 and len(paper_dirty) == 0,
        "findings": findings,
        "protected_r1_r2_checked_count": r12_checked,
        "protected_r1_r2_mismatches": r12_mismatches,
        "third_party_dirty": third_party_dirty,
        "paper_repo_exists": paper_repo.exists(),
        "paper_repo_dirty": paper_dirty,
        "live_llm_calls_made": 0,
    }
    (evidence_dir / "hygiene_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def export_all(out_dir: Path | str, *, baseline_inventory: Path | None = None) -> dict[str, Any]:
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    concir_bin = find_concir_backend()
    if concir_bin is None:
        raise FileNotFoundError("concir-backend binary required")
    spn_bin = find_spn()

    with tempfile.TemporaryDirectory() as td:
        client = ConcirClient(concir_bin, workdir=Path(td) / "calls")
        vac_p = _export_vacuity(dest, client)
        score_p = _export_scoring(dest, client, spn_bin)
        plan_p = _export_plan_impl_dynamic(dest, client, spn_bin)
        mat_p = _export_matrix_and_ablations(dest, client, spn_bin)
        e2e_p = _export_end_to_end_trace(dest, client, spn_bin)

    ver_p = _export_versions(dest)
    man_p = _export_manifest_and_diff(dest, baseline_inventory or DEFAULT_R2_BASELINE_INVENTORY)
    for sub_json in ("rust_matrix/rust_common_eval_matrix.json", "ablations/ablation_scenarios.json", "offline_control_flow/offline_control_flow_results.json"):
        sj = dest / sub_json
        if sj.is_file():
            try:
                _write_json(sj, json.loads(sj.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                pass
    hyg = _run_hygiene_and_boundary_check(dest, baseline_inventory or DEFAULT_R2_BASELINE_INVENTORY)
    return {
        "evidence_dir": str(dest),
        "versions": str(ver_p),
        "vacuity": str(vac_p),
        "scoring": str(score_p),
        "plan_impl_dynamic": str(plan_p),
        "matrix_and_ablations": str(mat_p),
        "end_to_end_trace": str(e2e_p),
        "manifest_and_diff": str(man_p),
        "hygiene_clean": hyg["clean"],
        "hygiene_findings": hyg["findings"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "docs" / "review" / "r3_evidence")
    ap.add_argument("--baseline-inventory", type=Path, default=DEFAULT_R2_BASELINE_INVENTORY)
    args = ap.parse_args()
    summary = export_all(args.out_dir, baseline_inventory=args.baseline_inventory)
    print(json.dumps(summary, indent=2))
    return 0 if summary["hygiene_clean"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
