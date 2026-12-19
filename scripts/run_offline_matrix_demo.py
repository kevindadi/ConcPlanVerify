#!/usr/bin/env python3
"""Offline, zero-network dry-run of the Section 5 experiment matrix on real local ConcIR backend."""

from __future__ import annotations

import argparse
import csv
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from concplan.core.concir_client import ConcirClient  # noqa: E402
from concplan.core.toolchain import find_concir_backend  # noqa: E402
from concplan.eval.benchmark_catalog import (  # noqa: E402
    PROMPT_TRANSFORM_VERSION,
    load_v8_examples_catalog,
)
from concplan.eval.experiment_matrix import (  # noqa: E402
    EVALUATION_ARMS,
    enumerate_experiment_matrix,
    import_external_agent_artifact,
    paired_task_cluster_bootstrap,
    validate_matrix_fairness,
)
from concplan.eval.frozen_evaluator import (  # noqa: E402
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
)


def _fixture_specs() -> list[tuple[GeneratorTaskInput, FrozenEvaluationSpec, dict[str, Any], dict[str, Any]]]:
    """Return deterministic offline fixtures (safe vs buggy candidates, evaluator-isolated)."""
    spec_ok = {
        "program": "demo_account_transfer",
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
                            {"sid": "s6", "kind": "mutex_lock", "resource": "a"},
                            {"sid": "s7", "kind": "mutex_lock", "resource": "b"},
                            {"sid": "s8", "kind": "mutex_unlock", "resource": "b"},
                            {"sid": "s9", "kind": "mutex_unlock", "resource": "a"},
                            {"sid": "s10", "kind": "return"},
                        ],
                    },
                    {
                        "name": "w2",
                        "kind": "normal",
                        "body": [
                            {"sid": "s11", "kind": "mutex_lock", "resource": "a"},
                            {"sid": "s12", "kind": "mutex_lock", "resource": "b"},
                            {"sid": "s13", "kind": "mutex_unlock", "resource": "b"},
                            {"sid": "s14", "kind": "mutex_unlock", "resource": "a"},
                            {"sid": "s15", "kind": "return"},
                        ],
                    },
                ],
            }
        ],
    }
    spec_buggy = json.loads(json.dumps(spec_ok))
    # ABBA inversion on w2 triggers deadlock.
    spec_buggy["modules"][0]["functions"][2]["body"][0]["resource"] = "b"
    spec_buggy["modules"][0]["functions"][2]["body"][1]["resource"] = "a"
    spec_buggy["modules"][0]["functions"][2]["body"][2]["resource"] = "a"
    spec_buggy["modules"][0]["functions"][2]["body"][3]["resource"] = "b"

    contract = {
        "name": "demo_account_transfer_contract",
        "properties": [
            {"id": "G1", "kind": "deadlock_free"},
            {"id": "G2", "kind": "always_reachable", "goal": {"kind": "function_completed", "function": "main::w1"}},
        ],
    }
    gen_in = GeneratorTaskInput(
        task_id="account_transfer",
        requirements_text="Transfer atomically between locks a and b across w1 and w2 without deadlock.",
        budget_cap={"max_model_calls": 4},
        allowed_feedback_channels=["scir_explore"],
        tool_version="v8-r1",
        prompt_transform_version=PROMPT_TRANSFORM_VERSION,
    )
    eval_spec = FrozenEvaluationSpec(
        task_id="account_transfer",
        frozen_contract=contract,
    )
    return [(gen_in, eval_spec, spec_ok, spec_buggy)]


def run_offline_matrix_demo(out_dir: Path | str) -> dict[str, Any]:
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    concir_bin = find_concir_backend()
    if concir_bin is None:
        raise FileNotFoundError("concir-backend binary required for offline matrix demo")

    catalog = load_v8_examples_catalog(ROOT)
    matrix = enumerate_experiment_matrix(catalog=catalog, models=["offline_scripted_fixture"], reps=1)

    evaluator = FrozenEvaluator()
    fixtures = _fixture_specs()
    eval_records: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory() as tmp:
        client = ConcirClient(concir_bin, workdir=Path(tmp) / "calls")
        for gen_in, eval_spec, spec_ok, spec_buggy in fixtures:
            for arm in EVALUATION_ARMS:
                if arm.arm_id == "A9_external_agent":
                    ext = import_external_agent_artifact(None, task_id=gen_in.task_id)
                    eval_records.append(
                        {
                            "task_id": gen_in.task_id,
                            "arm_id": arm.arm_id,
                            "model_id": "external_agent_unrun",
                            "data_source_kind": "offline_scripted_fixture",
                            "tool_version": "v8-r1",
                            "evaluator_version": evaluator.evaluator_version,
                            "contract_sha256": eval_spec.contract_sha256,
                            "budget_cap": dict(arm.budget_policy),
                            "actual_consumption": {"calls": 0, "input_tokens": None, "output_tokens": None},
                            "method_accepted": False,
                            "emitted_candidate": False,
                            "evaluator_status": ext.status,
                            "evaluable": False,
                            "requirement_coverage": None,
                            "rf_all_contribution": None,
                            "unknown_reason": "external agent not executed in offline dry-run",
                            "properties": [],
                        }
                    )
                    continue

                arm_gen = GeneratorTaskInput(
                    task_id=gen_in.task_id,
                    requirements_text=gen_in.requirements_text,
                    budget_cap=dict(arm.budget_policy),
                    allowed_feedback_channels=list(arm.generation_feedback_channels),
                    tool_version="v8-r1",
                    prompt_transform_version=PROMPT_TRANSFORM_VERSION,
                )
                use_ok = arm.generation_gates_enabled.get("explore", False)
                cand = spec_ok if use_ok else spec_buggy
                rec = evaluator.evaluate_cir_candidate(
                    arm_id=arm.arm_id,
                    model_id="offline_scripted_fixture",
                    gen_input=arm_gen,
                    eval_spec=eval_spec,
                    candidate_cir=cand,
                    method_accepted=use_ok,
                    actual_consumption={"calls": 1, "input_tokens": 0, "output_tokens": 0},
                    client=client,
                    data_source_kind="offline_scripted_fixture",
                    tool_version="v8-r1",
                )
                eval_records.append(rec)

    fairness = validate_matrix_fairness(eval_records)
    boot_demo = paired_task_cluster_bootstrap(
        [r for r in eval_records if r["arm_id"] == "A0_direct_gen"],
        [r for r in eval_records if r["arm_id"] == "A5_v8_full"],
        iters=500,
        seed=7,
    )

    matrix_path = dest / "matrix_manifest.json"
    results_path = dest / "results.json"
    csv_path = dest / "summary.csv"
    fairness_path = dest / "fairness_check.json"

    matrix_path.write_text(json.dumps(matrix, indent=2) + "\n", encoding="utf-8")
    results_path.write_text(
        json.dumps(
            {
                "schema": "concir-offline-matrix-demo/1",
                "data_source_kind": "offline_scripted_fixture",
                "is_real_model_experiment": False,
                "boot_a5_vs_a0_demo": boot_demo,
                "records": eval_records,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    fairness_path.write_text(json.dumps(fairness, indent=2) + "\n", encoding="utf-8")

    csv_fields = [
        "task_id",
        "arm_id",
        "model_id",
        "data_source_kind",
        "tool_version",
        "evaluator_version",
        "method_accepted",
        "emitted_candidate",
        "evaluator_status",
        "evaluable",
        "requirement_coverage",
        "rf_all_contribution",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=csv_fields)
        w.writeheader()
        for r in eval_records:
            w.writerow({k: r.get(k) for k in csv_fields})

    return {
        "matrix_manifest": str(matrix_path),
        "results": str(results_path),
        "summary_csv": str(csv_path),
        "fairness_check": str(fairness_path),
        "fair": fairness["fair"],
        "record_count": len(eval_records),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "docs" / "review" / "r1_evidence" / "offline_matrix_demo",
    )
    args = ap.parse_args()
    out = run_offline_matrix_demo(args.out_dir)
    print(json.dumps(out, indent=2))
    return 0 if out["fair"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
