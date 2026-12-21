use protocol_engine::{
    contract::{ContractSpec, validate_contract_value},
    model_check::verify_sync,
    refinement,
    repair::{self, RepairOutcome, candidates::LockOrderEnumerator},
    sem::{outcome::Outcome, program::lower},
};
use serde_json::{Value, json};
use std::{
    env, fs,
    path::{Path, PathBuf},
    process::Command,
};
use sync_ir::sync::SyncIR;
type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
fn read(p: &str) -> Result<Value> {
    Ok(serde_json::from_slice(&fs::read(p)?)?)
}
fn opt<'a>(a: &'a [String], k: &str) -> Option<&'a str> {
    a.windows(2).find(|w| w[0] == k).map(|w| w[1].as_str())
}
fn load(p: &str) -> Result<SyncIR> {
    Ok(serde_json::from_value(read(p)?)?)
}
fn extract(project: &str, out: &Path, map: Option<&str>) -> Result<SyncIR> {
    let bin = env::var_os("CONCVERIFY_MIR").map(PathBuf::from).unwrap_or(
        env::current_exe()?.with_file_name(format!("concverify-mir{}", env::consts::EXE_SUFFIX)),
    );
    let tmp = env::temp_dir().join(format!(
        "concverify-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    ));
    fs::create_dir(&tmp)?;
    let path = tmp.join("mir.json");
    let mut flags = format!("--out \"{}\"", path.display());
    if let Some(m) = map {
        flags += &format!(" --codegen-map \"{}\"", fs::canonicalize(m)?.display())
    }
    let output = Command::new("rustup")
        .args([
            "run",
            "nightly-2026-11-25",
            "cargo",
            "check",
            "--offline",
            "--target-dir",
        ])
        .arg(tmp.join("build"))
        .current_dir(project)
        .env("RUSTC_WRAPPER", bin.canonicalize()?)
        .env("CONCVERIFY_MIR_FLAGS", flags)
        .output()?;
    let data = fs::read(path);
    let _ = fs::remove_dir_all(&tmp);
    if !output.status.success() {
        return Err(String::from_utf8_lossy(&output.stderr).into_owned().into());
    }
    let bytes = data?;
    let ir = serde_json::from_slice(&bytes)?;
    if let Some(parent) = out.parent() {
        fs::create_dir_all(parent)?
    }
    fs::write(out, bytes)?;
    Ok(ir)
}
fn response(v: &str, complete: bool, mut data: Value) -> Value {
    data["verdict"] = v.into();
    data["complete"] = complete.into();
    data
}
fn run(a: &[String]) -> Result<Value> {
    let arg = |i: usize| a.get(i).map(String::as_str).ok_or("missing argument");
    let flag = |k| opt(a, k).ok_or("missing required option");
    let cmd = arg(0)?;
    if opt(a, "--solver").is_some_and(|name| !matches!(name, "z3" | "cvc5" | "auto")) {
        return Err("invalid solver".into());
    }
    let tmp = env::temp_dir().join(format!(
        "concverify-report-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    ));
    let out = opt(a, "--out")
        .map(PathBuf::from)
        .unwrap_or_else(|| tmp.join("sync_ir.json"));
    if cmd == "extract-mir" {
        let ir = extract(flag("--project-dir")?, &out, opt(a, "--codegen-map"))?;
        let boundary = &ir.facts.soundness_boundary;
        return Ok(response(
            if boundary.complete() {
                "PASS"
            } else {
                "UNKNOWN"
            },
            boundary.complete(),
            json!({"out":out,"soundness_boundary":boundary}),
        ));
    }
    let file = match cmd {
        "validate-contract" | "explain-contract" => Some(arg(1)?),
        "explore" | "repair" | "verify-domain" => Some(arg(2)?),
        "verify-refinement" => Some(flag("--contract")?),
        "analyze-crate" => opt(a, "--contract"),
        "check" | "codegen" => None,
        _ => return Err("unknown command".into()),
    };
    let mut doc = if let Some(p) = file {
        read(p)?
    } else {
        json!({"name":"protocol","properties":[{"kind":"deadlock_free","id":"deadlock"},{"kind":"health","id":"health","checks":["partial_deadlock","lost_wakeup","double_lock","resource_leak"]}]})
    };
    if doc.get("domain_invariants").is_some() && doc.get("properties").is_none() {
        doc["properties"] = json!([]);
    }
    let mut contract: ContractSpec = serde_json::from_value(doc.clone())?;
    let invariants = std::mem::take(&mut contract.domain_invariants);
    let mut ids = std::collections::BTreeSet::new();
    for item in doc["properties"]
        .as_array()
        .into_iter()
        .flatten()
        .chain(doc["domain_invariants"].as_array().into_iter().flatten())
    {
        if !item["id"]
            .as_str()
            .is_some_and(|id| !id.trim().is_empty() && ids.insert(id))
        {
            return Ok(response(
                "INVALID",
                false,
                json!({"reason":"missing_or_duplicate_property_id"}),
            ));
        }
    }
    if contract.properties.is_empty() && invariants.is_empty() {
        return Ok(response(
            "INVALID",
            false,
            json!({"reason":"empty_contract"}),
        ));
    }
    if matches!(cmd, "validate-contract" | "explain-contract") {
        let sanity = validate_contract_value(&doc, None, false, false, false);
        let ok = sanity.ok;
        return Ok(response(
            if ok { "PASS" } else { "INVALID" },
            true,
            json!({"validation":sanity,"explanation":contract.explain(),"domain_invariants":invariants}),
        ));
    }
    let mut ir = match cmd {
        "analyze-crate" => extract(arg(1)?, &out, opt(a, "--codegen-map"))?,
        "verify-refinement" => load(flag("--impl")?)?,
        _ => load(arg(1)?)?,
    };
    if ir.program.has_structured_bodies() {
        ir.program.ensure_lowered()?;
    }
    if cmd == "check" || cmd == "codegen" {
        if !ir.facts.soundness_boundary.complete() {
            return Ok(response(
                "UNKNOWN",
                false,
                json!({"soundness_boundary":ir.facts.soundness_boundary}),
            ));
        }
        let report = sync_ir::validate::validate(&ir.program);
        if !report.valid {
            return Ok(response("INVALID", true, json!({"validation":report})));
        }
        if cmd == "codegen" {
            let sem = lower(&ir.program).map_err(|e| format!("{e:?}"))?;
            let g = codegen::generate_with_mode(&sem, codegen::CodegenMode::Anchor)?;
            codegen::write_project(Path::new(flag("--out")?), &g)?;
        }
        return Ok(response("PASS", true, json!({"validation":report})));
    }
    if cmd == "verify-refinement" {
        if !invariants.is_empty() {
            return Ok(response(
                "UNKNOWN",
                false,
                json!({"reason":"domain_refinement_not_supported"}),
            ));
        }
        let spec = load(flag("--spec")?)?;
        let facts = &ir.facts;
        if facts.o1_purity.iter().any(|p| !p.pure)
            || !facts.lock_across_await.is_empty()
            || !facts.toctou_splits.is_empty()
            || facts.o3_data_guards.iter().any(|g| {
                g.required_lock
                    .as_ref()
                    .is_some_and(|r| !g.definitely_held_locks.contains(r))
            })
        {
            return Ok(response(
                "FAIL",
                false,
                json!({"facts":facts,"reason":"implementation_static_violation"}),
            ));
        }
        let report = verify_sync(&ir, &contract, false);
        if report.outcome != Outcome::Pass || !report.complete {
            return Ok(response(
                report.outcome.as_str(),
                report.complete,
                json!({"protocol":report,"facts":ir.facts}),
            ));
        }
        let map = opt(a, "--codegen-map").map(read).transpose()?;
        return Ok(
            match refinement::sync::compare_mapped(
                &ir,
                &spec,
                &(&contract.bounds).into(),
                map.as_ref(),
            ) {
                Err(o) => response(
                    o.as_str(),
                    false,
                    json!({"reason":"refinement_graph_incomplete"}),
                ),
                Ok(r) => response(
                    if r.simulated
                        && r.lock_divergences.is_empty()
                        && (r.deadlocked_impl_states.is_empty() || r.spec_has_deadlock)
                    {
                        "PASS"
                    } else {
                        "FAIL"
                    },
                    true,
                    json!({"simulation":r,"protocol":report}),
                ),
            },
        );
    }
    if cmd == "repair" {
        if !ir.facts.soundness_boundary.complete() || !invariants.is_empty() {
            return Ok(response(
                "UNKNOWN",
                false,
                json!({"reason":"repair_requires_complete_protocol"}),
            ));
        }
        let mut provider = LockOrderEnumerator::new(&ir.program, &contract.allowed_scope);
        let r = repair::run_repair(&ir.program, &contract, &mut provider, 8);
        let v = match r.outcome {
            RepairOutcome::Repaired | RepairOutcome::AlreadySatisfied => "PASS",
            RepairOutcome::InvalidConfig | RepairOutcome::Invalid => "INVALID",
            RepairOutcome::Unsupported => "UNSUPPORTED",
            _ => "UNKNOWN",
        };
        return Ok(response(
            v,
            v == "PASS",
            json!({"repair":r,"program":r.accepted_program}),
        ));
    }
    if cmd == "verify-domain" && invariants.is_empty() {
        return Err("missing domain_invariants".into());
    }
    if contract.properties.is_empty() {
        contract.properties = serde_json::from_value(
            json!([{"kind":"deadlock_free","id":"deadlock"},{"kind":"health","id":"health","checks":["partial_deadlock","lost_wakeup","double_lock","resource_leak"]}]),
        )?;
    }
    let protocol = (cmd != "verify-domain")
        .then(|| verify_sync(&ir, &contract, !a.iter().any(|s| s == "--no-por")));
    let mut verdict = protocol.as_ref().map_or(Outcome::Pass, |r| r.outcome);
    let mut complete = protocol.as_ref().is_none_or(|r| r.complete);
    let mut rows = vec![];
    let mut reason = if verdict == Outcome::Unknown {
        Some("protocol_incomplete")
    } else {
        None
    };
    let boundary = &ir.facts.soundness_boundary;
    if !invariants.is_empty() {
        if !boundary.unsafe_free
            || !boundary.alias_complete
            || !boundary.color_complete
            || !boundary.unmodeled_ops.is_empty()
            || ir.facts.o3_data_guards.iter().any(|g| {
                g.required_lock
                    .as_ref()
                    .is_none_or(|k| !g.definitely_held_locks.contains(k))
            })
        {
            reason = Some("missing_sections_or_incomplete_guard_evidence");
            complete = false;
        } else {
            let dir = opt(a, "--query-dir")
                .map(PathBuf::from)
                .unwrap_or_else(|| tmp.join("queries"));
            for invariant in &invariants {
                let mut matched = false;
                for s in ir.sections.iter().filter(|s| invariant.matches(s)) {
                    matched = true;
                    rows.extend(domain_smt::verify(
                        s,
                        invariant,
                        opt(a, "--solver").unwrap_or("auto"),
                        &dir,
                    ));
                }
                if !matched {
                    complete = false;
                    reason = Some("no_matching_section");
                }
            }
            if rows.iter().any(|r| !r.complete) {
                complete = false;
            }
            if rows.iter().any(|r| r.verdict == "FAIL") {
                verdict = Outcome::Fail;
            }
        }
    }
    if verdict == Outcome::Pass && !complete {
        verdict = Outcome::Unknown;
    }
    Ok(response(
        verdict.as_str(),
        complete,
        json!({"sync_ir_path":if cmd=="analyze-crate"{Some(&out)}else{None},"protocol":protocol,"domain":rows,"facts":ir.facts,"locations":ir.locations,"reason":reason}),
    ))
}
fn main() {
    let args = env::args().skip(1).collect::<Vec<_>>();
    let result = run(&args).unwrap_or_else(|e| {
        response(
            if e.is::<serde_json::Error>() {
                "INVALID"
            } else {
                "ERROR"
            },
            false,
            json!({"reason":e.to_string()}),
        )
    });
    println!("{result}");
    std::process::exit(match result["verdict"].as_str() {
        Some("PASS") => 0,
        Some("FAIL") => 1,
        Some("UNKNOWN") => 3,
        Some("INVALID") => 4,
        Some("UNSUPPORTED") => 5,
        _ => 2,
    });
}
