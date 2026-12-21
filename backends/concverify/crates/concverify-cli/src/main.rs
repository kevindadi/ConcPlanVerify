use protocol_engine::{
    contract::{ContractSpec, validate_contract_value},
    model_check::{enrich_report_timelines, read_source_line, verify_sync},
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
use sync_ir::{
    ast::Program,
    scir::lower_program,
    summarize::summarize_program,
    sync::{MirFacts, Schema, SoundnessBoundary, SyncIR},
};
type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
fn read(p: &str) -> Result<Value> {
    Ok(serde_json::from_slice(&fs::read(p)?)?)
}
fn opt<'a>(a: &'a [String], k: &str) -> Option<&'a str> {
    a.windows(2).find(|w| w[0] == k).map(|w| w[1].as_str())
}
fn has_flag(a: &[String], k: &str) -> bool {
    a.iter().any(|s| s == k)
}
fn load(p: &str) -> Result<SyncIR> {
    let val = read(p)?;
    if val.get("schema").and_then(Value::as_str) == Some("concverify-sync-ir/1") {
        return Ok(serde_json::from_value(val)?);
    }
    let program: Program = serde_json::from_value(val)?;
    Ok(SyncIR {
        schema: Schema::V1,
        program,
        sections: vec![],
        initializations: vec![],
        facts: MirFacts {
            soundness_boundary: SoundnessBoundary {
                unsafe_free: true,
                alias_complete: true,
                color_complete: true,
                unmodeled_ops: vec![],
            },
            ..Default::default()
        },
        locations: Default::default(),
    })
}
fn extract(
    project: &str,
    out: &Path,
    map: Option<&str>,
    entry: Option<&str>,
    lib_service: Option<&str>,
) -> Result<SyncIR> {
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
    if let Some(e) = entry {
        flags += &format!(" --entry \"{e}\"");
    }
    if let Some(ls) = lib_service {
        flags += &format!(" --lib-service \"{ls}\"");
    }
    let mut cargo_args = vec!["run", "nightly-2026-11-25", "cargo", "check", "--offline"];
    if lib_service.is_some() {
        cargo_args.push("--lib");
    }
    cargo_args.push("--target-dir");
    let output = Command::new("rustup")
        .args(cargo_args)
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

struct DomainCheckResult {
    rows: Vec<domain_smt::ResultRow>,
    complete: bool,
    has_fail: bool,
    reason: Option<&'static str>,
    init_status: &'static str,
}

fn run_domain_checks(
    ir: &SyncIR,
    invariants: &[sync_ir::sync::DomainInvariant],
    solver: &str,
    dir: &Path,
    require_init: bool,
    project_dir: Option<&Path>,
) -> DomainCheckResult {
    if invariants.is_empty() {
        return DomainCheckResult {
            rows: vec![],
            complete: true,
            has_fail: false,
            reason: None,
            init_status: "not_instantiated",
        };
    }
    let boundary = &ir.facts.soundness_boundary;
    if !boundary.complete()
        || ir.facts.o3_data_guards.iter().any(|g| {
            g.required_lock
                .as_ref()
                .is_none_or(|k| !g.definitely_held_locks.contains(k))
        })
    {
        return DomainCheckResult {
            rows: vec![],
            complete: false,
            has_fail: false,
            reason: Some("missing_sections_or_incomplete_guard_evidence"),
            init_status: "incomplete",
        };
    }

    let mut rows = vec![];
    let mut complete = true;
    let mut reason = None;
    let mut any_init_fail = false;
    let mut any_init_incomplete = false;
    let mut any_init_pass = false;
    let mut any_init_missing = false;

    for invariant in invariants {
        let matched_sections: Vec<_> = ir
            .sections
            .iter()
            .filter(|s| invariant.matches(s))
            .collect();
        let matched_structs: std::collections::BTreeSet<&str> = matched_sections
            .iter()
            .flat_map(|s| s.struct_names.iter().map(String::as_str))
            .collect();
        if matched_sections.is_empty() {
            complete = false;
            reason = Some("no_matching_section");
        } else {
            for s in matched_sections {
                rows.extend(domain_smt::verify(s, invariant, solver, dir));
            }
        }

        if invariant.has_init_obligation() {
            let unscoped_init = invariant.scope().locks.is_empty()
                && invariant.scope().structs.is_empty();
            let mut matched_init = false;
            for init in &ir.initializations {
                let matches = invariant.matches_init(init)
                    || (unscoped_init
                        && !init.complete
                        && init
                            .struct_names
                            .iter()
                            .any(|s| matched_structs.contains(s.as_str())));
                if !matches {
                    continue;
                }
                if let Some(init_row) = domain_smt::verify_init(init, invariant, solver, dir) {
                    matched_init = true;
                    match init_row.verdict.as_str() {
                        "FAIL" => any_init_fail = true,
                        "PASS" => any_init_pass = true,
                        _ => any_init_incomplete = true,
                    }
                    rows.push(init_row);
                }
            }
            if !matched_init {
                any_init_missing = true;
                if require_init {
                    any_init_incomplete = true;
                    complete = false;
                    reason = Some("missing_initialization");
                    rows.push(domain_smt::ResultRow {
                        function: String::new(),
                        id: invariant.id().to_string(),
                        verdict: "UNKNOWN".into(),
                        complete: false,
                        reason: "missing_initialization".into(),
                        exit: Some(sync_ir::sync::ExitKind::Init),
                        span: None,
                        model: Default::default(),
                        query: None,
                        counterexample: None,
                    });
                }
            }
        }
    }

    for row in &mut rows {
        if row.verdict == "FAIL"
            && let Some(sp) = row.span.as_ref()
            && let Some(cx) = row.counterexample.as_mut()
            && cx.source_line.is_none()
        {
            cx.source_line = read_source_line(project_dir, sp);
        }
    }

    if rows.iter().any(|r| !r.complete) {
        complete = false;
    }
    let has_fail = rows.iter().any(|r| r.verdict == "FAIL");
    let init_status = if any_init_fail {
        "failed"
    } else if any_init_incomplete {
        "incomplete"
    } else if any_init_missing {
        "not_instantiated"
    } else if any_init_pass {
        "verified"
    } else {
        "verified"
    };

    DomainCheckResult {
        rows,
        complete,
        has_fail,
        reason,
        init_status,
    }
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
    let cli_entry = opt(a, "--entry");
    let cli_lib_service = opt(a, "--lib-service").or_else(|| has_flag(a, "--lib-service").then_some("auto"));
    if cmd == "extract-mir" {
        let ir = extract(
            flag("--project-dir")?,
            &out,
            opt(a, "--codegen-map"),
            cli_entry,
            cli_lib_service,
        )?;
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
    if cmd == "validate-contract" {
        let doc = read(arg(1)?)?;
        let req_doc = opt(a, "--requirements").map(read).transpose()?;
        let strict_entities = !has_flag(a, "--no-strict-entities");
        let require_non_vacuous = !has_flag(a, "--no-require-non-vacuous");
        let normalize = has_flag(a, "--normalize");
        let sanity = validate_contract_value(
            &doc,
            req_doc.as_ref(),
            strict_entities,
            require_non_vacuous,
            normalize,
        );
        let ok = sanity.ok;
        let explanation = serde_json::from_value::<ContractSpec>(doc.clone())
            .ok()
            .map(|c| c.explain());
        let payload = json!({"validation": sanity, "explanation": explanation});
        if let Some(out_file) = opt(a, "--output").or_else(|| opt(a, "--out")) {
            let p = Path::new(out_file);
            if let Some(parent) = p.parent() {
                fs::create_dir_all(parent)?;
            }
            fs::write(p, serde_json::to_vec_pretty(&payload["validation"])?)?;
        }
        return Ok(response(if ok { "PASS" } else { "FAIL" }, true, payload));
    }
    if cmd == "explain-contract" {
        let mut doc = read(arg(1)?)?;
        if doc.get("domain_invariants").is_some() && doc.get("properties").is_none() {
            doc["properties"] = json!([]);
        }
        let contract: ContractSpec = match serde_json::from_value(doc) {
            Ok(c) => c,
            Err(e) => {
                return Ok(response(
                    "INVALID",
                    true,
                    json!({"valid": false, "error": e.to_string()}),
                ));
            }
        };
        let explanation = contract.explain();
        if let Some(out_file) = opt(a, "--output").or_else(|| opt(a, "--out")) {
            let p = Path::new(out_file);
            if let Some(parent) = p.parent() {
                fs::create_dir_all(parent)?;
            }
            fs::write(p, serde_json::to_vec_pretty(&explanation)?)?;
        }
        return Ok(response("PASS", true, json!({"explanation": explanation})));
    }
    let file = match cmd {
        "explore" | "repair" | "verify-domain" => Some(arg(2)?),
        "verify-refinement" | "analyze-crate" => opt(a, "--contract"),
        "check" | "codegen" | "lower" | "support" | "summarize" => None,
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
    let mut ir = match cmd {
        "analyze-crate" => extract(
            arg(1)?,
            &out,
            opt(a, "--codegen-map"),
            cli_entry,
            cli_lib_service,
        )?,
        "verify-refinement" => load(
            opt(a, "--impl")
                .or_else(|| opt(a, "--impl-net"))
                .ok_or("missing --impl")?,
        )?,
        _ => load(arg(1)?)?,
    };
    if cmd == "lower" {
        let tm = match lower_program(&mut ir.program) {
            Ok(tm) => tm,
            Err(e) => return Ok(response("INVALID", true, json!({"error": e}))),
        };
        if let Some(out_file) = opt(a, "--out").or_else(|| opt(a, "--output")) {
            let p = Path::new(out_file);
            if let Some(parent) = p.parent() {
                fs::create_dir_all(parent)?;
            }
            fs::write(p, serde_json::to_vec_pretty(&ir.program)?)?;
        }
        if let Some(tm_file) = opt(a, "--trace-map") {
            let p = Path::new(tm_file);
            if let Some(parent) = p.parent() {
                fs::create_dir_all(parent)?;
            }
            fs::write(p, serde_json::to_vec_pretty(&tm)?)?;
        }
        return Ok(response("PASS", true, json!({"program": ir.program, "trace_map": tm})));
    }
    if ir.program.has_structured_bodies() {
        ir.program.ensure_lowered()?;
    }
    if cmd == "support" {
        if !ir.facts.soundness_boundary.complete() {
            return Ok(response(
                "UNKNOWN",
                false,
                json!({"supported": false, "soundness_boundary": ir.facts.soundness_boundary}),
            ));
        }
        let report = sync_ir::validate::validate(&ir.program);
        if !report.valid {
            return Ok(response("INVALID", true, json!({"supported": false, "validation": report})));
        }
        let sem = match lower(&ir.program) {
            Ok(s) => s,
            Err(e) => return Ok(response("UNSUPPORTED", true, json!({"supported": false, "error": format!("{e:?}")}))),
        };
        let unsupported = sem.unsupported();
        let ok = unsupported.is_empty();
        return Ok(response(
            if ok { "PASS" } else { "UNSUPPORTED" },
            true,
            json!({"supported": ok, "unsupported": unsupported}),
        ));
    }
    if cmd == "summarize" {
        let summary = match summarize_program(&ir.program, opt(a, "--module")) {
            Ok(s) => s,
            Err(e) => return Ok(response("INVALID", true, json!({"error": e}))),
        };
        if let Some(out_file) = opt(a, "--out").or_else(|| opt(a, "--output")) {
            let p = Path::new(out_file);
            if let Some(parent) = p.parent() {
                fs::create_dir_all(parent)?;
            }
            fs::write(p, serde_json::to_vec_pretty(&summary)?)?;
        }
        let v = if summary.cross_module_lock_cycle { "FAIL" } else { "PASS" };
        return Ok(response(v, true, json!({"summary": summary})));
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
            if opt(a, "--mode").is_some_and(|m| m != "anchor") {
                return Ok(response(
                    "UNSUPPORTED",
                    true,
                    json!({"reason": "only_anchor_codegen_supported"}),
                ));
            }
            let sem = lower(&ir.program).map_err(|e| format!("{e:?}"))?;
            let g = codegen::generate_with_mode(&sem, codegen::CodegenMode::Anchor)?;
            codegen::write_project(Path::new(flag("--out")?), &g)?;
            return Ok(response("PASS", true, json!({"validation":report,"codegen_map":g.map})));
        }
        return Ok(response("PASS", true, json!({"validation":report})));
    }
    if cmd == "verify-refinement" {
        let write_ref_out = |val: &Value| -> Result<()> {
            if let Some(out_file) = opt(a, "--out").or_else(|| opt(a, "--output")) {
                let p = Path::new(out_file);
                if let Some(parent) = p.parent() {
                    fs::create_dir_all(parent)?;
                }
                fs::write(p, serde_json::to_vec_pretty(val)?)?;
            }
            Ok(())
        };
        let spec = load(flag("--spec")?)?;
        let facts = &ir.facts;
        if facts.o1_purity.iter().any(|p| !p.pure)
            || !facts.lock_across_await.is_empty()
            || !facts.toctou_splits.is_empty()
            || facts
                .soundness_boundary
                .unmodeled_ops
                .iter()
                .any(|u| u.reason.starts_with("unresolved_anchor_protocol:"))
            || facts.o3_data_guards.iter().any(|g| {
                g.required_lock
                    .as_ref()
                    .is_some_and(|r| !g.definitely_held_locks.contains(r))
            })
        {
            let resp = response(
                "FAIL",
                false,
                json!({"facts":facts,"reason":"implementation_static_violation"}),
            );
            write_ref_out(&resp)?;
            return Ok(resp);
        }
        let project_dir: Option<PathBuf> = opt(a, "--project-dir")
            .map(PathBuf::from)
            .or_else(|| opt(a, "--codegen-map").and_then(|p| Path::new(p).parent().map(Path::to_path_buf)));
        let mut report = {
            let mut impl_contract = contract.clone();
            let spec_resource_names: std::collections::BTreeSet<String> = spec
                .program
                .modules
                .iter()
                .flat_map(|m| {
                    m.resources.iter().flat_map(move |r| {
                        [r.name.clone(), format!("{}::{}", m.name, r.name)]
                    })
                })
                .collect();
            if let Ok(ir_sem) = lower(&ir.program) {
                let mut kept_props = Vec::new();
                for p in &contract.properties {
                    let probe = ContractSpec {
                        name: contract.name.clone(),
                        properties: vec![p.clone()],
                        preserved: vec![],
                        domain_invariants: vec![],
                        bounds: contract.bounds.clone(),
                        assumptions: contract.assumptions.clone(),
                        allowed_scope: contract.allowed_scope.clone(),
                    };
                    match probe.resolve(&ir_sem) {
                        Ok(_) => kept_props.push(p.clone()),
                        Err(e) => {
                            let msg = e.to_string();
                            let is_spec_res = spec_resource_names
                                .iter()
                                .any(|rn| msg.contains(&format!("'{rn}'")));
                            if !is_spec_res {
                                kept_props.push(p.clone());
                            }
                        }
                    }
                }
                let mut kept_pres = Vec::new();
                for pr in &contract.preserved {
                    let probe = ContractSpec {
                        name: contract.name.clone(),
                        properties: vec![],
                        preserved: vec![pr.clone()],
                        domain_invariants: vec![],
                        bounds: contract.bounds.clone(),
                        assumptions: contract.assumptions.clone(),
                        allowed_scope: contract.allowed_scope.clone(),
                    };
                    match probe.resolve(&ir_sem) {
                        Ok(_) => kept_pres.push(pr.clone()),
                        Err(e) => {
                            let msg = e.to_string();
                            let is_spec_res = spec_resource_names
                                .iter()
                                .any(|rn| msg.contains(&format!("'{rn}'")));
                            if !is_spec_res {
                                kept_pres.push(pr.clone());
                            }
                        }
                    }
                }
                impl_contract.properties = kept_props;
                impl_contract.preserved = kept_pres;
            }
            if impl_contract.properties.is_empty() {
                impl_contract.properties = serde_json::from_value(json!([
                    {"kind":"deadlock_free","id":"deadlock"},
                    {"kind":"health","id":"health","checks":["partial_deadlock","lost_wakeup","double_lock","resource_leak"]}
                ]))?;
            }
            verify_sync(&ir, &impl_contract, false)
        };
        enrich_report_timelines(&mut report, &ir.locations, project_dir.as_deref());
        if matches!(report.outcome, Outcome::Invalid | Outcome::Unsupported) {
            let resp = response(
                report.outcome.as_str(),
                report.complete,
                json!({"protocol":report,"facts":ir.facts}),
            );
            write_ref_out(&resp)?;
            return Ok(resp);
        }

        let mut any_fail = report.outcome == Outcome::Fail;
        let mut complete = report.complete && report.outcome != Outcome::Unknown;
        let mut reason = if report.outcome == Outcome::Unknown {
            Some("protocol_incomplete")
        } else {
            None
        };

        let simulation = if report.outcome == Outcome::Pass && report.complete {
            let map = opt(a, "--codegen-map").map(read).transpose()?;
            match refinement::sync::compare_mapped(
                &ir,
                &spec,
                &(&contract.bounds).into(),
                map.as_ref(),
            ) {
                Err(o) => {
                    if o == Outcome::Fail {
                        any_fail = true;
                    } else {
                        complete = false;
                        if reason.is_none() {
                            reason = Some("refinement_graph_incomplete");
                        }
                    }
                    Value::Null
                }
                Ok(r) => {
                    let sim_ok = r.simulated
                        && r.lock_divergences.is_empty()
                        && (r.deadlocked_impl_states.is_empty() || r.spec_has_deadlock);
                    if !sim_ok {
                        any_fail = true;
                    }
                    serde_json::to_value(&r)?
                }
            }
        } else {
            Value::Null
        };

        let dir = opt(a, "--query-dir")
            .map(PathBuf::from)
            .unwrap_or_else(|| tmp.join("queries"));
        let require_init = has_flag(a, "--require-init");
        let dom = run_domain_checks(
            &ir,
            &invariants,
            opt(a, "--solver").unwrap_or("auto"),
            &dir,
            require_init,
            project_dir.as_deref(),
        );
        if dom.has_fail {
            any_fail = true;
        }
        if !dom.complete {
            complete = false;
        }
        if reason.is_none() {
            reason = dom.reason;
        }

        let verdict = if any_fail {
            "FAIL"
        } else if !complete {
            "UNKNOWN"
        } else {
            "PASS"
        };
        let resp = response(
            verdict,
            complete,
            json!({
                "simulation": simulation,
                "protocol": report,
                "domain": dom.rows,
                "facts": ir.facts,
                "init_status": dom.init_status,
                "reason": reason,
            }),
        );
        write_ref_out(&resp)?;
        return Ok(resp);
    }
    if cmd == "repair" {
        if !ir.facts.soundness_boundary.complete() || !invariants.is_empty() {
            return Ok(response(
                "UNKNOWN",
                false,
                json!({"reason":"repair_requires_complete_protocol"}),
            ));
        }
        let initial = verify_sync(&ir, &contract, true);
        if initial.outcome == Outcome::Pass && initial.complete {
            let rep = json!({
                "outcome": "already_satisfied",
                "candidates_tried": 0,
                "rounds": [],
                "accepted_program": ir.program,
            });
            if let Some(art) = opt(a, "--artifact") {
                let p = Path::new(art);
                if let Some(parent) = p.parent() {
                    fs::create_dir_all(parent)?;
                }
                fs::write(p, serde_json::to_vec_pretty(&rep)?)?;
            }
            return Ok(response("PASS", true, json!({"repair": rep, "program": ir.program})));
        }
        if matches!(initial.outcome, Outcome::Invalid | Outcome::Unsupported) {
            let r_out = if initial.outcome == Outcome::Invalid { "invalid" } else { "unsupported" };
            return Ok(response(
                initial.outcome.as_str(),
                true,
                json!({"repair": {"outcome": r_out, "candidates_tried": 0, "rounds": []}, "protocol": initial}),
            ));
        }
        let budget = opt(a, "--verification-budget")
            .or_else(|| opt(a, "--candidate-budget"))
            .and_then(|s| s.parse::<usize>().ok())
            .unwrap_or(8);
        let mut provider = LockOrderEnumerator::new(&ir.program, &contract.allowed_scope);
        let r = repair::run_repair(&ir.program, &contract, &mut provider, budget);
        let mut rep_val = serde_json::to_value(&r)?;
        if let Some(ref prog) = r.accepted_program {
            rep_val["accepted_program"] = serde_json::to_value(prog)?;
        }
        if let Some(art) = opt(a, "--artifact") {
            let p = Path::new(art);
            if let Some(parent) = p.parent() {
                fs::create_dir_all(parent)?;
            }
            fs::write(p, serde_json::to_vec_pretty(&rep_val)?)?;
        }
        let v = match r.outcome {
            RepairOutcome::Repaired | RepairOutcome::AlreadySatisfied => "PASS",
            RepairOutcome::InvalidConfig | RepairOutcome::Invalid => "INVALID",
            RepairOutcome::Unsupported => "UNSUPPORTED",
            RepairOutcome::NoAcceptableCandidate | RepairOutcome::BudgetExhausted => "FAIL",
            _ => "UNKNOWN",
        };
        return Ok(response(
            v,
            v == "PASS" || v == "FAIL",
            json!({"repair":rep_val,"program":r.accepted_program}),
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
    let project_dir: Option<PathBuf> = if cmd == "analyze-crate" {
        Some(PathBuf::from(arg(1)?))
    } else if let Some(pd) = opt(a, "--project-dir") {
        Some(PathBuf::from(pd))
    } else if cmd == "verify-domain" {
        Path::new(arg(1)?).parent().map(Path::to_path_buf)
    } else {
        None
    };
    let protocol = (cmd != "verify-domain").then(|| {
        let mut rep = verify_sync(&ir, &contract, !a.iter().any(|s| s == "--no-por"));
        enrich_report_timelines(&mut rep, &ir.locations, project_dir.as_deref());
        rep
    });
    let mut verdict = protocol.as_ref().map_or(Outcome::Pass, |r| r.outcome);
    let mut complete = protocol.as_ref().is_none_or(|r| r.complete);
    let mut reason = if verdict == Outcome::Unknown {
        Some("protocol_incomplete")
    } else {
        None
    };
    let dir = opt(a, "--query-dir")
        .map(PathBuf::from)
        .unwrap_or_else(|| tmp.join("queries"));
    let require_init = has_flag(a, "--require-init");
    let dom = run_domain_checks(
        &ir,
        &invariants,
        opt(a, "--solver").unwrap_or("auto"),
        &dir,
        require_init,
        project_dir.as_deref(),
    );
    if !dom.complete {
        complete = false;
    }
    if dom.has_fail {
        verdict = Outcome::Fail;
    }
    if reason.is_none() {
        reason = dom.reason;
    }
    if verdict == Outcome::Pass && !complete {
        verdict = Outcome::Unknown;
    }
    Ok(response(
        verdict.as_str(),
        complete,
        json!({"sync_ir_path":if cmd=="analyze-crate"{Some(&out)}else{None},"protocol":protocol,"domain":dom.rows,"init_status":dom.init_status,"facts":ir.facts,"locations":ir.locations,"reason":reason}),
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
