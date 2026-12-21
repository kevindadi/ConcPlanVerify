use protocol_engine::{model_check::verify_sync, sem::outcome::Outcome};
use std::{fs, process::Command};
use sync_ir::sync::*;
fn check(ir: &SyncIR) -> Outcome {
    let c = serde_json::from_str(
        r#"{"name":"protocol","properties":[{"kind":"deadlock_free","id":"dl"}]}"#,
    )
    .unwrap();
    verify_sync(ir, &c, true).outcome
}
fn extract(label: &str, source: &str) -> SyncIR {
    let dir = std::env::temp_dir().join(format!("concverify-{}-{label}", std::process::id()));
    fs::create_dir_all(dir.join("src")).unwrap();
    fs::write(
        dir.join("Cargo.toml"),
        "[workspace]\n[package]\nname='probe'\nversion='0.1.0'\nedition='2024'",
    )
    .unwrap();
    fs::write(dir.join("src/main.rs"), source).unwrap();
    fs::write(
        dir.join("map.json"),
        if label == "helper" {
            r#"{"hole_ranges":{"business":{"file":"main.rs","start_line":5,"end_line":5}}}"#
        } else {
            "{}"
        },
    )
    .unwrap();
    let result = Command::new(env!("CARGO"))
        .current_dir(&dir)
        .args(["check", "--offline"])
        .env("RUSTC_WRAPPER", env!("CARGO_BIN_EXE_concverify-mir"))
        .env(
            "CONCVERIFY_MIR_FLAGS",
            "--out sync.json --codegen-map map.json",
        )
        .output()
        .unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let ir = serde_json::from_slice(&fs::read(dir.join("sync.json")).unwrap()).unwrap();
    fs::remove_dir_all(dir).unwrap();
    ir
}
const WORKERS: &str = r#"
use std::sync::{Arc,Mutex};
struct S{a:Mutex<u64>,b:Mutex<u64>}
fn w1(s:Arc<S>){
 let _x=s.a.lock().unwrap();
 let _y=s.b.lock().unwrap();
}
fn w2(s:Arc<S>){
 let _x=s.b.lock().unwrap();
 let _y=s.a.lock().unwrap();
}
fn main(){
 let s=Arc::new(S{a:Mutex::new(5),b:Mutex::new(0)});
 let t=s.clone();
 let h=std::thread::spawn(move||w1(t));
 let k=std::thread::spawn(move||w2(s));
 h.join().unwrap();k.join().unwrap();
}
"#;
#[test]
fn workers() {
    for (case, src, expected) in [
        ("same", WORKERS.replace("w2(s)", "w1(s)"), Outcome::Pass),
        ("abba", WORKERS.into(), Outcome::Fail),
    ] {
        let ir = extract(case, &src);
        let c = serde_json::from_str(
            r#"{"name":"workers","properties":[{"kind":"deadlock_free","id":"dl"}]}"#,
        )
        .unwrap();
        let report = verify_sync(&ir, &c, true);
        if expected == Outcome::Fail {
            assert!(
                report
                    .diagnostics
                    .iter()
                    .any(|d| !d.causal_trace.is_empty())
            );
            assert!(
                ir.locations
                    .values()
                    .any(|p| p.file.ends_with("main.rs") && p.line == 5)
            );
        }
        assert_eq!(
            report.outcome, expected,
            "{:?} {report:?}",
            ir.facts.soundness_boundary
        );
    }
}
#[test]
fn suspended() {
    let ir = extract(
        "suspend",
        r#"async fn pending(){}
 async fn worker(m:&std::sync::Mutex<u32>){
 let g=m.lock().unwrap();
 pending().await;
 drop(g);
 }
 fn main(){}"#,
    );
    assert_eq!(
        check(&ir),
        Outcome::Fail,
        "{:?}",
        ir.facts.soundness_boundary
    );
    assert_eq!(ir.facts.lock_across_await[0].yield_span.line, 4);
}

#[test]
fn helper_in_macro() {
    let ir = extract(
        "helper",
        r#"use std::sync::Mutex;
 fn inner(m:&Mutex<u32>){let _g=m.lock().unwrap();}
 macro_rules! hidden {($m:expr)=>{inner($m)}}
 fn main(){let m=Mutex::new(0);
 hidden!(&m);
 }"#,
    );
    assert_eq!(check(&ir), Outcome::Fail);
    let p = &ir.facts.o1_purity[0];
    assert_eq!(p.chain[1], "inner");
    assert_eq!(p.span.line, 5);
    assert!(!p.pure);
}
#[test]
fn dynamic_alias() {
    let ir = extract(
        "dynamic",
        r#"use std::sync::{Arc,Mutex};
 fn f(v:Vec<Arc<Mutex<u64>>>,i:usize){let _g=v[i].lock().unwrap();}
 fn main(){}"#,
    );
    assert_eq!(check(&ir), Outcome::Unknown);
    assert!(!ir.facts.soundness_boundary.alias_complete);
}
#[test]
fn split() {
    let ir = extract(
        "split",
        r#"fn main(){let m=std::sync::Mutex::new(5);
 let g=m.lock().unwrap();
 let x=*g;
 drop(g);
 if x>0{*m.lock().unwrap()-=1;}
 }"#,
    );
    assert_eq!(check(&ir), Outcome::Fail);
    let a = &ir.facts.toctou_splits[0];
    assert_eq!(
        (
            a.read_span.line,
            a.drop_span.line,
            a.reacquire_span.line,
            a.write_span.line
        ),
        (3, 4, 5, 5)
    );
}
#[test]
fn exits() {
    let ir = extract(
        "exits",
        r#"use std::sync::Mutex;
 struct Pair{a:i64,b:i64}
 fn transfer(m:&Mutex<Pair>,amt:i64,ok:Result<(),()>)->Result<(),()>{
 let mut g=m.lock().unwrap();
 g.a-=amt;
 ok?;
 g.b+=amt;
 Ok(())
 }
 fn main(){}"#,
    );
    let sec = &ir.sections[0];
    assert!(sec.blocks.iter().any(|b| matches!(
        b.next,
        Terminator::Exit(Exit {
            kind: ExitKind::UnwindExit,
            ..
        })
    )));
    assert!(sec.complete, "{sec:?}");
    assert!(sec.blocks.iter().any(|b| matches!(
        b.next,
        Terminator::Exit(Exit {
            kind: ExitKind::EarlyReturnErr,
            ..
        })
    )));
}

#[test]
fn unsafe_boundary() {
    let ir = extract(
        "unsafe",
        r#"fn main(){unsafe {std::hint::unreachable_unchecked()}}"#,
    );
    assert!(!ir.facts.soundness_boundary.unsafe_free);
    assert_eq!(check(&ir), Outcome::Unknown);
}
fn conservation() -> DomainInvariant {
    let sum = |a, b| Expr::Bin(Binary::Add, Box::new(a), Box::new(b));
    DomainInvariant::Conservation {
        scope: Default::default(),
        id: "sum".into(),
        expr_lhs: sum(Expr::Var("a".into()), Expr::Var("b".into())),
        expr_rhs: sum(Expr::Pre("a".into()), Expr::Pre("b".into())),
    }
}
fn domain(label: &str, src: &str, inv: DomainInvariant) -> Vec<domain_smt::ResultRow> {
    let ir = extract(label, src);
    let s = &ir.sections[0];
    assert!(s.complete, "{s:?}");
    domain_smt::verify(
        s,
        &inv,
        "auto",
        &std::env::temp_dir().join("concverify-tests"),
    )
}
const TRANSFER: &str = r#"use std::sync::Mutex;
 struct Pair{a:u64,b:u64}
 fn transfer(m:&Mutex<Pair>,amt:u64,ok:Result<(),()>)->Result<(),()>{
 let mut g=m.lock().unwrap();
 if g.a>=amt && g.b<=100 && amt<=100 {
 g.a-=amt;
 g.b+=amt;
 }
 Ok(())
 }
 fn main(){}"#;
#[test]
fn valid_transfer() {
    let rows = domain("valid", TRANSFER, conservation());
    assert!(rows.iter().all(|r| r.verdict == "PASS"), "{rows:?}");
}
#[test]
fn buggy_transfer() {
    let rows = domain("buggy", &TRANSFER.replace("b+=amt", "b+=0"), conservation());
    assert!(
        rows.iter()
            .any(|r| r.verdict == "FAIL" && r.model["amt"] != "0"),
        "{rows:?}"
    );
}
#[test]
fn error_transfer() {
    let rows = domain(
        "error",
        &TRANSFER.replace("g.b+=", "ok?;g.b+="),
        conservation(),
    );
    assert!(
        rows.iter()
            .any(|r| r.verdict == "FAIL" && matches!(r.exit, Some(ExitKind::EarlyReturnErr))),
        "{rows:?}"
    );
}
const LEASE: &str = r#"use std::sync::Mutex;
 struct Pool{active:u64}
 fn take(m:&Mutex<Pool>,cap:u64){
 let mut g=m.lock().unwrap();
 if g.active<cap {g.active+=1;}
 }
 fn main(){}"#;
fn bounds() -> DomainInvariant {
    DomainInvariant::Bounds {
        scope: Default::default(),
        id: "leases".into(),
        expr: Expr::Var("active".into()),
        min: Expr::Int(0),
        max: Expr::Var("cap".into()),
    }
}
#[test]
fn leases() {
    let rows = domain("lease", LEASE, bounds());
    assert!(rows.iter().all(|r| r.verdict == "PASS"), "{rows:?}");
}
#[test]
fn missing_guard() {
    let rows = domain("unguarded", &LEASE.replace("if g.active<cap", ""), bounds());
    assert!(
        rows.iter()
            .any(|r| r.verdict == "FAIL" && r.model["active"] == r.model["cap"]),
        "{rows:?}"
    );
}
#[test]
fn missing_solver() {
    let ir = extract("missing", LEASE);
    let inv = DomainInvariant::Predicate {
        scope: Default::default(),
        id: "nonlinear".into(),
        pre: None,
        post: Expr::Bin(
            Binary::Eq,
            Box::new(Expr::Bin(
                Binary::Mul,
                Box::new(Expr::Var("active".into())),
                Box::new(Expr::Var("cap".into())),
            )),
            Box::new(Expr::Int(0)),
        ),
        check_err_exits: true,
    };
    let rows = domain_smt::verify(
        &ir.sections[0],
        &inv,
        "nonexistent-concverify-solver",
        &std::env::temp_dir().join("concverify-tests"),
    );
    assert!(
        rows.iter().all(|r| r.verdict == "UNKNOWN"
            && r.reason == "solver_unavailable"
            && r.query.as_ref().unwrap().exists()),
        "{rows:?}"
    );
}

#[test]
fn readers() {
    let ir = extract(
        "readers",
        r#"fn main(){
 let m=std::sync::RwLock::new(0);
 let _read=m.read().unwrap();
 }"#,
    );
    assert_eq!(check(&ir), Outcome::Pass, "{:?}", ir.facts);
}

#[test]
fn checked_and_saturating() {
    let rows = domain(
        "idioms",
        r#"use std::sync::Mutex;
 struct Pool{active:u64}
 fn f(m:&Mutex<Pool>)->Option<()>{
 let mut g=m.lock().unwrap();
 g.active=g.active.checked_add(1)?;
 g.active=g.active.saturating_sub(1);
 Some(())
 }
 fn main(){}"#,
        DomainInvariant::Conservation {
            scope: Default::default(),
            id: "cancel".into(),
            expr_lhs: Expr::Var("active".into()),
            expr_rhs: Expr::Pre("active".into()),
        },
    );
    assert!(rows.iter().all(|r| r.verdict == "PASS"), "{rows:?}");
    assert!(
        rows.iter()
            .any(|r| matches!(r.exit, Some(ExitKind::EarlyReturnErr)))
    );
}

#[test]
fn finite_channel_retains_payload_and_boundary() {
    let ir = extract(
        "channel",
        r#"fn main(){
 let (tx,rx)=std::sync::mpsc::sync_channel(1);
 tx.send(42).unwrap();
 let _msg=rx.recv().unwrap();
 }"#,
    );
    let ops = &ir.program.modules[0].functions[0].body;
    assert!(
        ops.iter()
            .any(|s| matches!(&s.op,sync_ir::ast::Op::ChannelSend{value,..} if value=="42")),
        "{ir:?}"
    );
    assert_eq!(check(&ir), Outcome::Unknown);
}

#[test]
fn validator_residual() {
    let src = TRANSFER
        .replace("ok:Result<(),()>", "ok:bool")
        .replace("g.b+=", "validate(ok)?;g.b+=")
        + "\nfn validate(ok:bool)->Result<(),()>{if ok{Ok(())}else{Err(())}}";
    let rows = domain("validator", &src, conservation());
    assert!(
        rows.iter().any(|r| r.verdict == "FAIL"
            && matches!(r.exit, Some(ExitKind::EarlyReturnErr))
            && r.model["ok"] == "false"),
        "{rows:?}"
    );
}
#[test]
fn explicit_drop() {
    let ir = extract(
        "explicit",
        r#"fn main(){
 let m=std::sync::Mutex::new(1u64);
 let mut g=m.lock().unwrap();
 *g=2;
 drop(g);
 }"#,
    );
    assert!(ir.sections[0].blocks.iter().any(|b| matches!(
        b.next,
        Terminator::Exit(Exit {
            kind: ExitKind::DropExit,
            ..
        })
    )));
}

const PAIR: &str = r#"use std::sync::{Mutex,Condvar,Arc};
fn main(){
 let p=Arc::new((Mutex::new(false),Condvar::new()));
 let pair=p.clone();
 let h=std::thread::spawn(move||{let mut g=p.0.lock().unwrap();*g=true;p.1.notify_one();});
 let mut g=pair.0.lock().unwrap();
 while !*g {g=pair.1.wait(g).unwrap();}
 h.join().unwrap();
}"#;
#[test]
fn condition() {
    for (case, src, expected) in [
        ("wake", PAIR.to_string(), Outcome::Pass),
        ("lost", PAIR.replace("p.1.notify_one();", ""), Outcome::Fail),
    ] {
        let ir = extract(case, &src);
        let c=serde_json::from_str(r#"{"name":"c","properties":[{"kind":"deadlock_free","id":"dl"},{"kind":"health","id":"health","checks":["lost_wakeup","partial_deadlock","resource_leak","double_lock"]}]}"#).unwrap();
        let r = verify_sync(&ir, &c, true);
        assert_eq!(
            r.outcome, expected,
            "{case} {:?} {:?} {:?}",
            r.invalid, ir.facts.soundness_boundary, ir.program
        );
    }
}
const TWO: &str = r#"use std::sync::Mutex;
fn transfer(a:&Mutex<u64>,b:&Mutex<u64>,amt:u64,ok:Result<(),()>)->Result<(),()>{
 let mut ga=a.lock().unwrap();let mut gb=b.lock().expect("ok");
 if *ga>=amt && *gb<=100 && amt<=100{*ga-=amt; *gb+=amt;}
 Ok(())
}
fn main(){}"#;
#[test]
fn nested() {
    for (case, src) in [
        ("valid2", TWO.to_string()),
        ("broken2", TWO.replace("gb+=amt", "gb+=0")),
        ("err2", TWO.replace("*gb+=", "ok?;*gb+=")),
    ] {
        let ir = extract(case, &src);
        assert_eq!(ir.sections.len(), 1, "{:?}", ir.sections);
        let sec = &ir.sections[0];
        assert!(sec.complete && sec.locks == ["a", "b"], "{sec:?}");
        let rows = domain_smt::verify(
            sec,
            &conservation(),
            "auto",
            &std::env::temp_dir().join("concverify-tests"),
        );
        if case == "valid2" {
            assert!(rows.iter().all(|r| r.verdict == "PASS"), "{rows:?}")
        } else {
            assert!(
                rows.iter().any(|r| r.verdict == "FAIL"
                    && r.model["amt"] != "0"
                    && (case != "err2" || matches!(r.exit, Some(ExitKind::EarlyReturnErr)))),
                "{rows:?}"
            )
        }
    }
}
#[test]
fn idioms() {
    for (label, body) in [
        ("iflet", "if let Ok(mut g)=m.lock(){*g+=1;}"),
        ("matching", "match m.lock(){Ok(mut g)=>*g+=1,Err(_)=>()}"),
        ("question", "let mut g=m.lock()?;*g+=1;"),
    ] {
        let src = format!(
            "use std::sync::*; fn f(m:&Mutex<u64>)->Result<(),PoisonError<MutexGuard<'_,u64>>>{{ {body} Ok(()) }} fn main(){{}}"
        );
        let ir = extract(label, &src);
        assert!(ir.sections[0].complete, "{label} {:?}", ir.sections);
        assert_eq!(
            check(&ir),
            Outcome::Pass,
            "{label} {:?}",
            sync_ir::validate::validate(&ir.program)
        );
    }
}

#[test]
fn release_workflows() {
    use serde_json::{Value, json};
    let base = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap();
    let cli = base
        .join("target/release")
        .join(format!("concverify{}", std::env::consts::EXE_SUFFIX));
    if !cli.is_file() {
        assert!(
            Command::new("rustup")
                .current_dir(&base)
                .args([
                    "run",
                    "stable",
                    "cargo",
                    "build",
                    "--offline",
                    "--release",
                    "--bin",
                    "concverify"
                ])
                .status()
                .unwrap()
                .success()
        );
    }
    let root = base.join("target").join(format!(
        "workflow-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir(&root).unwrap();
    let program: Value = serde_json::from_str(include_str!("fixtures/abba.json")).unwrap();
    let ir = json!({"schema":"concverify-sync-ir/1","program":program,"locations":{},"sections":[],"facts":{"effects":{},"o1_purity":[],"o3_data_guards":[],"lock_across_await":[],"toctou_splits":[],"soundness_boundary":{"unsafe_free":true,"alias_complete":true,"color_complete":true,"unmodeled_ops":[]}}});
    fs::write(root.join("ir.json"), ir.to_string()).unwrap();
    fs::write(root.join("c.json"), include_str!("fixtures/deadlock.json")).unwrap();
    let run = |args: &str, code: i32| {
        let output = Command::new(&cli)
            .env("CONCVERIFY_MIR", env!("CARGO_BIN_EXE_concverify-mir"))
            .current_dir(&root)
            .args(args.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(code),
            "{args}: {}",
            String::from_utf8_lossy(&output.stdout)
        );
        let result: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(
            result["verdict"],
            ["PASS", "FAIL", "ERROR", "UNKNOWN", "INVALID", "UNSUPPORTED"][code as usize]
        );
        result
    };

    let mut fixed = ir;
    fixed["program"]["modules"][0]["functions"][2]["body"] =
        fixed["program"]["modules"][0]["functions"][1]["body"].clone();
    fs::write(root.join("spec.json"), fixed.to_string()).unwrap();
    run("explore spec.json c.json", 0);
    run("codegen spec.json --out anchor", 0);
    let source = root.join("anchor/src/main.rs");
    let original = fs::read_to_string(&source).unwrap();
    let mut map: Value =
        serde_json::from_slice(&fs::read(root.join("anchor/codegen.json")).unwrap()).unwrap();
    for hole in map["fn_holes"].as_array().unwrap().clone() {
        map["fn_hole_ranges"][hole["id"].as_str().unwrap()] = hole.clone();
    }
    let mut filled=original.replace("let _ = &shared;", "let _a=shared.r_main__a.lock().unwrap(); let v=1; let _b=shared.r_main__b.lock().unwrap(); let _=v;");
    assert_ne!(original, filled);
    let mut lines = filled.lines().map(String::from).collect::<Vec<_>>();
    let i = lines
        .iter()
        .rposition(|line| line.contains("let _a="))
        .unwrap();
    lines[i] = lines[i].replace("let _=v;", "\n let _=v;");
    map["hole_ranges"]["pure"] = json!({"file":"src/main.rs","start_line":i+2,"end_line":i+2});
    fs::write(root.join("anchor/codegen.json"), map.to_string()).unwrap();
    filled = lines.join("\n");
    let extract =
        "extract-mir --project-dir anchor --out mir.json --codegen-map anchor/codegen.json";
    let refine = "verify-refinement --spec spec.json --impl mir.json --contract c.json --codegen-map anchor/codegen.json";
    fs::write(&source, &filled).unwrap();
    run(extract, 0);
    let imp: SyncIR = serde_json::from_slice(&fs::read(root.join("mir.json")).unwrap()).unwrap();
    assert!(imp.facts.o1_purity.iter().all(|p| p.pure));
    run(refine, 0);
    let mut bad = serde_json::to_value(&imp).unwrap();
    bad["facts"]["o1_purity"] = json!([{"hole_id":"impure","pure":false,"chain":["t1","helper"],"span":{"file":"src/main.rs","line":1,"col":1,"end_line":1,"end_col":1}}]);
    fs::write(root.join("bad.json"), bad.to_string()).unwrap();
    run(&refine.replace("mir.json", "bad.json"), 1);
    fs::write(root.join("never.json"),r#"{"name":"never","properties":[{"id":"never","kind":"unreachable","bad":{"kind":"function_completed","function":"main::t1"}}]}"#).unwrap();
    run(
        &refine.replace("--contract c.json", "--contract never.json"),
        1,
    );
    lines[i] = lines[i]
        .replace("__a", "__tmp")
        .replace("__b", "__a")
        .replace("__tmp", "__b");
    fs::write(&source, lines.join("\n")).unwrap();
    run(extract, 0);
    run(refine, 1);
    fs::create_dir_all(root.join("probe/src")).unwrap();
    fs::write(
        root.join("probe/Cargo.toml"),
        "[workspace]\n[package]\nname='probe'\nversion='0.1.0'\nedition='2024'",
    )
    .unwrap();
    let write = |s: &str| fs::write(root.join("probe/src/main.rs"), s).unwrap();
    write(PAIR);
    assert_eq!(run("analyze-crate probe", 0)["complete"], true);
    write(&PAIR.replace("p.1.notify_one();", ""));
    run("analyze-crate probe", 1);
    let mut inv = json!(conservation());
    let contract = |v: &Value| {
        fs::write(
            root.join("d.json"),
            json!({"name":"sum","domain_invariants":[v]}).to_string(),
        )
        .unwrap()
    };
    let analyze = "analyze-crate probe --out model.json --contract d.json";
    let verify = "verify-domain model.json d.json";
    let both = TRANSFER.replace(".unwrap()", ".expect(\"ok\")")
        + "\nstruct Metrics{hits:u64} fn bump(m:&Mutex<Metrics>){let mut g=m.lock().unwrap();g.hits+=1;}";
    for scope in [json!({}), json!({"structs":["Pair"]})] {
        inv["scope"] = scope;
        contract(&inv);
        write(&both);
        assert_eq!(run(analyze, 0)["complete"], true);
        run(verify, 0);
        write(&both.replace("b+=amt", "b+=0"));
        run(analyze, 1);
        run(verify, 1);
    }
    inv["scope"] = json!({"structs":["NonExistent"]});
    contract(&inv);
    assert_eq!(run(verify, 3)["reason"], "no_matching_section");
    assert!(!root.join("concplan-out").exists());
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn atomic_orderings() {
    let ir = extract(
        "atomics",
        r#"use std::sync::atomic::{AtomicU64,Ordering::*};
 static X:AtomicU64=AtomicU64::new(0);
 fn main(){
 let h=std::thread::spawn(||{X.store(2,Release);X.fetch_add(1,AcqRel);});
 X.load(Acquire);X.load(Relaxed);let _=X.compare_exchange(3,4,SeqCst,Relaxed);
 h.join().unwrap();
 }"#,
    );
    let c=serde_json::from_str(r#"{"name":"atom","properties":[{"kind":"health","id":"weak","checks":["weak_ordering_hazard"]}]}"#).unwrap();
    let report = verify_sync(&ir, &c, false);
    assert_eq!(
        report.outcome,
        Outcome::Fail,
        "{:?} {:?} {:?}",
        report.invalid,
        ir.facts.soundness_boundary,
        ir.program
    );
}

#[test]
fn scalar_wait() {
    let src = PAIR
        .replace("new(false)", "new(0u64)")
        .replace("*g=true", "*g=1")
        .replace("!*g", "*g==0");
    let ir = extract("numeric", &src);
    assert_eq!(
        check(&ir),
        Outcome::Pass,
        "{:?}",
        ir.facts.soundness_boundary
    );
}

fn ensure_release_cli() -> std::path::PathBuf {
    let base = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap();
    let cli = base
        .join("target/release")
        .join(format!("concverify{}", std::env::consts::EXE_SUFFIX));
    if !cli.is_file() {
        assert!(
            Command::new("rustup")
                .current_dir(&base)
                .args([
                    "run",
                    "stable",
                    "cargo",
                    "build",
                    "--offline",
                    "--release",
                    "--bin",
                    "concverify"
                ])
                .status()
                .unwrap()
                .success()
        );
    }
    cli
}

#[test]
fn init_base_case_pass_fail_unknown() {
    use serde_json::{Value, json};
    let cli = ensure_release_cli();
    let root = std::env::temp_dir().join(format!(
        "concverify-init-tests-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir_all(&root).unwrap();

    let contract_val = json!({
        "name": "pool_bounds",
        "domain_invariants": [{
            "kind": "bounds",
            "id": "pool_cap",
            "expr": {"Var": "active"},
            "min": {"Int": 0},
            "max": {"Var": "cap"}
        }]
    });
    let inv: DomainInvariant =
        serde_json::from_value(contract_val["domain_invariants"][0].clone()).unwrap();
    fs::write(root.join("contract.json"), contract_val.to_string()).unwrap();

    let run_cli = |args: &str, code: i32| -> Value {
        let output = Command::new(&cli)
            .env("CONCVERIFY_MIR", env!("CARGO_BIN_EXE_concverify-mir"))
            .current_dir(&root)
            .args(args.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(code),
            "{args}: stdout={} stderr={}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        let result: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(
            result["verdict"],
            ["PASS", "FAIL", "ERROR", "UNKNOWN", "INVALID", "UNSUPPORTED"][code as usize]
        );
        result
    };

    // 1. Base-case PASS: Mutex::new(Pool { active: 0, cap: 5 }) with --require-init
    let pass_src = r#"use std::sync::Mutex;
struct Pool { active: u64, cap: u64 }
fn take(m: &Mutex<Pool>) {
    let mut g = m.lock().unwrap();
    if g.active < g.cap {
        g.active += 1;
    }
}
fn main() {
    let m = Mutex::new(Pool { active: 0, cap: 5 });
    take(&m);
}
"#;
    let pass_ir = extract("init_pass", pass_src);
    assert_eq!(pass_ir.initializations.len(), 1, "{:?}", pass_ir.initializations);
    let init = &pass_ir.initializations[0];
    assert!(init.complete, "{init:?}");
    assert_eq!(init.struct_names, vec!["Pool"]);
    assert_eq!(init.values.get("active"), Some(&Expr::Int(0)));
    assert_eq!(init.values.get("cap"), Some(&Expr::Int(5)));
    let row = domain_smt::verify_init(init, &inv, "auto", &root.join("q")).unwrap();
    assert_eq!(row.verdict, "PASS", "{row:?}");
    assert_eq!(row.exit, Some(ExitKind::Init));

    fs::write(
        root.join("pass_ir.json"),
        serde_json::to_vec(&pass_ir).unwrap(),
    )
    .unwrap();
    let res = run_cli("verify-domain pass_ir.json contract.json --require-init", 0);
    assert_eq!(res["complete"], true);
    assert_eq!(res["init_status"], "verified");
    assert!(
        res["domain"]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["exit"] == "Init" && r["verdict"] == "PASS"),
        "{res}"
    );

    // 2. Base-case FAIL: Mutex::new(Pool { active: 10, cap: 5 }) even though take preserves invariant
    let fail_src = pass_src.replace("active: 0, cap: 5", "active: 10, cap: 5");
    let fail_ir = extract("init_fail", &fail_src);
    assert_eq!(fail_ir.initializations.len(), 1);
    let init_bad = &fail_ir.initializations[0];
    assert!(init_bad.complete, "{init_bad:?}");
    let sec_rows = domain_smt::verify(&fail_ir.sections[0], &inv, "auto", &root.join("q"));
    assert!(sec_rows.iter().all(|r| r.verdict == "PASS"), "{sec_rows:?}");
    let bad_row = domain_smt::verify_init(init_bad, &inv, "auto", &root.join("q")).unwrap();
    assert_eq!(bad_row.verdict, "FAIL", "{bad_row:?}");
    assert_eq!(bad_row.exit, Some(ExitKind::Init));
    assert_eq!(bad_row.model.get("active").map(String::as_str), Some("10"));
    assert_eq!(bad_row.model.get("cap").map(String::as_str), Some("5"));

    fs::write(
        root.join("fail_ir.json"),
        serde_json::to_vec(&fail_ir).unwrap(),
    )
    .unwrap();
    let res = run_cli("verify-domain fail_ir.json contract.json", 1);
    assert_eq!(res["init_status"], "failed");
    assert!(
        res["domain"]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["exit"] == "Init" && r["verdict"] == "FAIL"),
        "{res}"
    );

    // 3. Base-case UNKNOWN: Mutex::new(Pool { active: arg, cap: 5 }) with non-constant initializer
    let dyn_src = r#"use std::sync::Mutex;
struct Pool { active: u64, cap: u64 }
fn take(m: &Mutex<Pool>) {
    let mut g = m.lock().unwrap();
    if g.active < g.cap {
        g.active += 1;
    }
}
fn make(arg: u64) -> Mutex<Pool> {
    Mutex::new(Pool { active: arg, cap: 5 })
}
fn main() {
    let m = make(0);
    take(&m);
}
"#;
    let dyn_ir = extract("init_dyn", dyn_src);
    let dyn_init = dyn_ir
        .initializations
        .iter()
        .find(|i| i.function == "make")
        .expect("missing make init");
    assert!(!dyn_init.complete, "{dyn_init:?}");
    assert!(!dyn_init.values.contains_key("active"), "{dyn_init:?}");
    assert_eq!(dyn_init.values.get("cap"), Some(&Expr::Int(5)));
    let dyn_row = domain_smt::verify_init(dyn_init, &inv, "auto", &root.join("q")).unwrap();
    assert_eq!(dyn_row.verdict, "UNKNOWN", "{dyn_row:?}");
    assert_eq!(dyn_row.reason, "incomplete_init");
    assert_eq!(dyn_row.exit, Some(ExitKind::Init));

    fs::write(
        root.join("dyn_ir.json"),
        serde_json::to_vec(&dyn_ir).unwrap(),
    )
    .unwrap();
    let res = run_cli("verify-domain dyn_ir.json contract.json", 3);
    assert_eq!(res["complete"], false);
    assert_eq!(res["init_status"], "incomplete");

    // 4. Library-only crate with no Mutex::new: PASS without --require-init, UNKNOWN with --require-init
    let lib_src = r#"use std::sync::Mutex;
struct Pool { active: u64, cap: u64 }
fn take(m: &Mutex<Pool>) {
    let mut g = m.lock().unwrap();
    if g.active < g.cap {
        g.active += 1;
    }
}
fn main() {}
"#;
    let lib_ir = extract("init_lib", lib_src);
    assert!(lib_ir.initializations.is_empty());
    fs::write(
        root.join("lib_ir.json"),
        serde_json::to_vec(&lib_ir).unwrap(),
    )
    .unwrap();
    let res_opt = run_cli("verify-domain lib_ir.json contract.json", 0);
    assert_eq!(res_opt["init_status"], "not_instantiated");
    let res_req = run_cli("verify-domain lib_ir.json contract.json --require-init", 3);
    assert_eq!(res_req["init_status"], "incomplete");
    assert_eq!(res_req["reason"], "missing_initialization");

    fs::remove_dir_all(root).unwrap();
}

#[test]
fn verify_refinement_with_domain_invariants() {
    use serde_json::{Value, json};
    let cli = ensure_release_cli();
    let root = std::env::temp_dir().join(format!(
        "concverify-refine-domain-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir_all(&root).unwrap();

    // Spec with one mutex `pool` protecting two scalar vars `active` (0) and `cap` (5).
    let spec_program = json!({
        "program": "pool_spec",
        "version": "3.5.0",
        "modules": [{
            "name": "main",
            "provides": {"resources": ["pool", "active", "cap"], "functions": ["main", "w1", "w2"]},
            "resources": [
                {"name": "pool", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                {"name": "active", "kind": "var", "type": "Var", "base": "Int", "init": 0},
                {"name": "cap", "kind": "var", "type": "Var", "base": "Int", "init": 5}
            ],
            "protection": [
                {"var": "active", "lock": "pool"},
                {"var": "cap", "lock": "pool"}
            ],
            "functions": [
                {"name": "main", "kind": "normal", "body": [
                    {"sid": "s1", "kind": "scope", "funcs": ["w1", "w2"]},
                    {"sid": "s2", "kind": "return"}
                ]},
                {"name": "w1", "kind": "normal", "form": "closure", "body": [
                    {"sid": "s1", "kind": "mutex_lock", "resource": "pool"},
                    {"sid": "s2", "kind": "mutex_unlock", "resource": "pool"},
                    {"sid": "s3", "kind": "return"}
                ]},
                {"name": "w2", "kind": "normal", "form": "closure", "body": [
                    {"sid": "s1", "kind": "mutex_lock", "resource": "pool"},
                    {"sid": "s2", "kind": "mutex_unlock", "resource": "pool"},
                    {"sid": "s3", "kind": "return"}
                ]}
            ]
        }],
        "entry": "main::main"
    });
    let spec_ir = json!({
        "schema": "concverify-sync-ir/1",
        "program": spec_program,
        "locations": {},
        "sections": [],
        "initializations": [],
        "facts": {
            "effects": {},
            "o1_purity": [],
            "o3_data_guards": [],
            "lock_across_await": [],
            "toctou_splits": [],
            "soundness_boundary": {
                "unsafe_free": true,
                "alias_complete": true,
                "color_complete": true,
                "unmodeled_ops": []
            }
        }
    });
    fs::write(root.join("spec.json"), spec_ir.to_string()).unwrap();

    let combined_contract = json!({
        "name": "pool_protocol_and_domain",
        "properties": [
            {"kind": "deadlock_free", "id": "dl"}
        ],
        "domain_invariants": [
            {
                "kind": "bounds",
                "id": "pool_bounds",
                "expr": {"Var": "active"},
                "min": {"Int": 0},
                "max": {"Var": "cap"}
            }
        ]
    });
    fs::write(root.join("contract.json"), combined_contract.to_string()).unwrap();

    let run_cli = |args: &str, code: i32| -> Value {
        let output = Command::new(&cli)
            .env("CONCVERIFY_MIR", env!("CARGO_BIN_EXE_concverify-mir"))
            .current_dir(&root)
            .args(args.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(
            output.status.code(),
            Some(code),
            "{args}: stdout={} stderr={}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
        let result: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(
            result["verdict"],
            ["PASS", "FAIL", "ERROR", "UNKNOWN", "INVALID", "UNSUPPORTED"][code as usize]
        );
        result
    };

    run_cli("validate-contract contract.json", 0);
    run_cli("codegen spec.json --out anchor", 0);

    let source_path = root.join("anchor/src/main.rs");
    let template = fs::read_to_string(&source_path).unwrap();
    let mut map: Value =
        serde_json::from_slice(&fs::read(root.join("anchor/codegen.json")).unwrap()).unwrap();
    for hole in map["fn_holes"].as_array().unwrap().clone() {
        map["fn_hole_ranges"][hole["id"].as_str().unwrap()] = hole.clone();
    }
    fs::write(root.join("anchor/codegen.json"), map.to_string()).unwrap();

    // Case 1: PASS on checked Anchor crate (protocol + bounds + init base case)
    let pass_body = "let mut g = shared.r_main__pool.lock().unwrap(); if g.active < g.cap { g.active += 1; }";
    let pass_src = template.replace("let _ = &shared;", pass_body);
    assert_ne!(template, pass_src);
    fs::write(&source_path, &pass_src).unwrap();
    run_cli(
        "extract-mir --project-dir anchor --out mir_pass.json --codegen-map anchor/codegen.json",
        0,
    );
    let pass_res = run_cli(
        "verify-refinement --spec spec.json --impl mir_pass.json --contract contract.json --codegen-map anchor/codegen.json --require-init --out ref_pass.json",
        0,
    );
    assert_eq!(pass_res["complete"], true);
    assert_eq!(pass_res["init_status"], "verified");
    assert!(pass_res["simulation"]["simulated"].as_bool() == Some(true));
    assert!(
        pass_res["domain"]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["exit"] == "Init" && r["verdict"] == "PASS"),
        "{pass_res}"
    );
    assert!(root.join("ref_pass.json").is_file());

    // Case 2: FAIL on violated bound (off-by-one guard `<=` allows active > cap)
    let bad_body = "let mut g = shared.r_main__pool.lock().unwrap(); if g.active <= g.cap { g.active = g.active.saturating_add(1); }";
    let bad_src = template.replace("let _ = &shared;", bad_body);
    fs::write(&source_path, &bad_src).unwrap();
    run_cli(
        "extract-mir --project-dir anchor --out mir_bad.json --codegen-map anchor/codegen.json",
        0,
    );
    let bad_res = run_cli(
        "verify-refinement --spec spec.json --impl mir_bad.json --contract contract.json --codegen-map anchor/codegen.json --require-init",
        1,
    );
    assert!(
        bad_res["domain"]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["verdict"] == "FAIL"),
        "{bad_res}"
    );

    // Case 3: FAIL on unwind-unsafe arithmetic (normal exit preserves active <= cap,
    // but overflow panic on `g.cap += 2` after `g.active += 2` leaves active > cap)
    let unwind_body = "let mut g = shared.r_main__pool.lock().unwrap(); g.active += 2; g.cap += 2;";
    let unwind_src = template.replace("let _ = &shared;", unwind_body);
    fs::write(&source_path, &unwind_src).unwrap();
    run_cli(
        "extract-mir --project-dir anchor --out mir_unwind.json --codegen-map anchor/codegen.json",
        0,
    );
    let unwind_res = run_cli(
        "verify-refinement --spec spec.json --impl mir_unwind.json --contract contract.json --codegen-map anchor/codegen.json --require-init",
        1,
    );
    assert!(
        unwind_res["domain"]
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["verdict"] == "FAIL" && r["exit"] == "UnwindExit"),
        "{unwind_res}"
    );

    fs::remove_dir_all(root).unwrap();
}

#[test]
fn cross_fn_parameterized_abba_deadlock() {
    use serde_json::Value;
    let abba_src = r#"use std::sync::{Arc, Mutex};
fn transfer_locks(x: &Mutex<u64>, y: &Mutex<u64>) {
    let mut gx = x.lock().unwrap();
    let mut gy = y.lock().unwrap();
    *gx = *gx;
    *gy = *gy;
}
fn main() {
    let a = Arc::new(Mutex::new(1u64));
    let b = Arc::new(Mutex::new(2u64));
    let a1 = a.clone();
    let b1 = b.clone();
    let h1 = std::thread::spawn(move || transfer_locks(&a1, &b1));
    let h2 = std::thread::spawn(move || transfer_locks(&b, &a));
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let pass_src = abba_src.replace("transfer_locks(&b, &a)", "transfer_locks(&a, &b)");

    let cli = ensure_release_cli();
    let root = std::env::temp_dir().join(format!(
        "concverify-param-abba-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let crate_dir = root.join("probe");
    fs::create_dir_all(crate_dir.join("src")).unwrap();
    fs::write(
        crate_dir.join("Cargo.toml"),
        "[workspace]\n[package]\nname='probe'\nversion='0.1.0'\nedition='2024'",
    )
    .unwrap();

    // Deadlock case via real analyze-crate CLI (verifies source_line & interleaving_timeline)
    fs::write(crate_dir.join("src/main.rs"), abba_src).unwrap();
    let out = Command::new(&cli)
        .env("CONCVERIFY_MIR", env!("CARGO_BIN_EXE_concverify-mir"))
        .args(["analyze-crate", crate_dir.to_str().unwrap()])
        .output()
        .unwrap();
    assert_eq!(
        out.status.code(),
        Some(1),
        "stdout={} stderr={}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(report["verdict"], "FAIL", "{report}");
    assert_eq!(
        report["facts"]["soundness_boundary"]["alias_complete"], true,
        "{report}"
    );
    let diags = report["protocol"]["diagnostics"].as_array().unwrap();
    assert!(
        diags.iter().any(|d| {
            d["triage_category"] == "lock_order_deadlock"
                && d["interleaving_timeline"]
                    .as_array()
                    .is_some_and(|tl| !tl.is_empty() && tl.iter().any(|s| s["source_line"].is_string()))
        }),
        "{report}"
    );

    // Consistent order case -> PASS, complete == true
    fs::write(crate_dir.join("src/main.rs"), &pass_src).unwrap();
    let ir_pass = extract("param_abba_pass", &pass_src);
    assert!(ir_pass.facts.soundness_boundary.alias_complete, "{:?}", ir_pass.facts.soundness_boundary);
    assert_eq!(check(&ir_pass), Outcome::Pass, "{:?}", ir_pass.program);

    fs::remove_dir_all(root).unwrap();
}

#[test]
fn struct_field_alias_disambiguation() {
    let src = r#"use std::sync::{Arc, Mutex};
struct Vault { left: Mutex<u64>, right: Mutex<u64> }
fn lock_left_then_right(v: &Vault) {
    let _l = v.left.lock().unwrap();
    let _r = v.right.lock().unwrap();
}
fn lock_right(v: &Vault) {
    let _r = v.right.lock().unwrap();
}
fn main() {
    let v = Arc::new(Vault { left: Mutex::new(0), right: Mutex::new(0) });
    let v1 = v.clone();
    let h1 = std::thread::spawn(move || lock_left_then_right(&v1));
    let h2 = std::thread::spawn(move || lock_right(&v));
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir = extract("vault_fields", src);
    assert!(
        ir.facts.soundness_boundary.alias_complete,
        "{:?}",
        ir.facts.soundness_boundary
    );
    let res_names: Vec<&str> = ir.program.modules[0]
        .resources
        .iter()
        .map(|r| r.name.as_str())
        .collect();
    assert!(
        res_names.contains(&"lock_left") && res_names.contains(&"lock_right"),
        "{res_names:?}"
    );
    assert_eq!(check(&ir), Outcome::Pass, "{:?}", ir.program);
}

#[test]
fn section_inlines_local_method_and_catches_unwind() {
    use serde_json::{Value, json};
    let buggy_src = r#"use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
impl Pair {
    fn debit(&mut self, amt: u64) {
        self.a -= amt;
    }
    fn credit(&mut self, amt: u64) {
        self.b += amt;
    }
}
fn transfer(m: &Mutex<Pair>, amt: u64) {
    let mut g = m.lock().unwrap();
    if g.a >= amt {
        g.debit(amt);
        g.credit(amt);
    }
}
fn main() {
    let m = Mutex::new(Pair { a: 10, b: 20 });
    transfer(&m, 5);
}
"#;
    let fixed_src = r#"use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
impl Pair {
    fn try_transfer(&mut self, amt: u64) -> Option<()> {
        let na = self.a.checked_sub(amt)?;
        let nb = self.b.checked_add(amt)?;
        self.a = na;
        self.b = nb;
        Some(())
    }
}
fn transfer(m: &Mutex<Pair>, amt: u64) -> Option<()> {
    let mut g = m.lock().unwrap();
    g.try_transfer(amt)
}
fn main() {
    let m = Mutex::new(Pair { a: 10, b: 20 });
    let _ = transfer(&m, 5);
}
"#;
    let cli = ensure_release_cli();
    let root = std::env::temp_dir().join(format!(
        "concverify-inline-sec-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    let crate_dir = root.join("probe");
    fs::create_dir_all(crate_dir.join("src")).unwrap();
    fs::write(
        crate_dir.join("Cargo.toml"),
        "[workspace]\n[package]\nname='probe'\nversion='0.1.0'\nedition='2024'",
    )
    .unwrap();
    let contract = json!({
        "name": "pair_conservation",
        "domain_invariants": [{
            "kind": "conservation",
            "id": "sum_ok",
            "scope": {"structs": ["Pair"]},
            "expr_lhs": {"Bin": ["Add", {"Var": "a"}, {"Var": "b"}]},
            "expr_rhs": {"Bin": ["Add", {"Pre": "a"}, {"Pre": "b"}]}
        }]
    });
    fs::write(root.join("c.json"), contract.to_string()).unwrap();

    // Buggy: UnwindExit inside callee `Pair::credit` with counterexample summaries & source_line
    fs::write(crate_dir.join("src/main.rs"), buggy_src).unwrap();
    let out = Command::new(&cli)
        .env("CONCVERIFY_MIR", env!("CARGO_BIN_EXE_concverify-mir"))
        .args([
            "analyze-crate",
            crate_dir.to_str().unwrap(),
            "--contract",
            root.join("c.json").to_str().unwrap(),
            "--require-init",
        ])
        .output()
        .unwrap();
    assert_eq!(
        out.status.code(),
        Some(1),
        "stdout={} stderr={}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let buggy_rep: Value = serde_json::from_slice(&out.stdout).unwrap();
    let unwind_fail = buggy_rep["domain"]
        .as_array()
        .unwrap()
        .iter()
        .find(|r| r["verdict"] == "FAIL" && r["exit"] == "UnwindExit")
        .unwrap_or_else(|| panic!("expected UnwindExit fail: {buggy_rep}"));
    let cx = &unwind_fail["counterexample"];
    assert!(cx["pre_summary"].as_str().is_some_and(|s| s.starts_with("pre:")), "{unwind_fail}");
    assert!(cx["post_summary"].as_str().is_some_and(|s| s.contains("UnwindExit")), "{unwind_fail}");
    assert!(cx["source_line"].as_str().is_some_and(|s| s.contains("self.b += amt")), "{unwind_fail}");

    // Checked: PASS, complete == true
    fs::write(crate_dir.join("src/main.rs"), fixed_src).unwrap();
    let out_ok = Command::new(&cli)
        .env("CONCVERIFY_MIR", env!("CARGO_BIN_EXE_concverify-mir"))
        .args([
            "analyze-crate",
            crate_dir.to_str().unwrap(),
            "--contract",
            root.join("c.json").to_str().unwrap(),
            "--require-init",
        ])
        .output()
        .unwrap();
    assert_eq!(
        out_ok.status.code(),
        Some(0),
        "stdout={} stderr={}",
        String::from_utf8_lossy(&out_ok.stdout),
        String::from_utf8_lossy(&out_ok.stderr)
    );
    let ok_rep: Value = serde_json::from_slice(&out_ok.stdout).unwrap();
    assert_eq!(ok_rep["complete"], true, "{ok_rep}");

    fs::remove_dir_all(root).unwrap();
}

#[test]
fn init_state_through_constructor_helper() {
    use serde_json::{Value, json};
    let make_src = |a: i64, b: i64| {
        format!(
            r#"use std::sync::Mutex;
struct Pair {{ a: i64, b: i64 }}
impl Pair {{
    fn new(a: i64, b: i64) -> Self {{
        Self {{ a, b }}
    }}
}}
fn touch(m: &Mutex<Pair>) {{
    let mut g = m.lock().unwrap();
    if g.a >= 0 {{
        g.a = g.a;
    }}
}}
fn main() {{
    let m = Mutex::new(Pair::new({a}, {b}));
    touch(&m);
}}
"#
        )
    };
    let good_ir = extract("ctor_good", &make_src(10, 20));
    let good_init = &good_ir.initializations[0];
    assert!(good_init.complete, "{good_init:?}");
    assert_eq!(good_init.values.get("a"), Some(&Expr::Int(10)));
    assert_eq!(good_init.values.get("b"), Some(&Expr::Int(20)));

    let bad_ir = extract("ctor_bad", &make_src(-1, 5));
    let bad_init = &bad_ir.initializations[0];
    assert!(bad_init.complete, "{bad_init:?}");
    assert_eq!(bad_init.values.get("a"), Some(&Expr::Int(-1)));

    let cli = ensure_release_cli();
    let root = std::env::temp_dir().join(format!(
        "concverify-ctor-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir_all(&root).unwrap();
    let contract = json!({
        "name": "nonneg_a",
        "domain_invariants": [{
            "kind": "bounds",
            "id": "a_nonneg",
            "expr": {"Var": "a"},
            "min": {"Int": 0},
            "max": {"Int": 100}
        }]
    });
    fs::write(root.join("c.json"), contract.to_string()).unwrap();
    fs::write(root.join("bad.json"), serde_json::to_vec(&bad_ir).unwrap()).unwrap();
    let out = Command::new(&cli)
        .args(["verify-domain", root.join("bad.json").to_str().unwrap(), root.join("c.json").to_str().unwrap(), "--require-init"])
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(1), "{}", String::from_utf8_lossy(&out.stdout));
    let rep: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert!(
        rep["domain"].as_array().unwrap().iter().any(|r| r["exit"] == "Init" && r["verdict"] == "FAIL"),
        "{rep}"
    );
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn std_thread_scope_verified() {
    let pass_src = r#"use std::sync::Mutex;
fn main() {
    let a = Mutex::new(0u64);
    let b = Mutex::new(0u64);
    std::thread::scope(|s| {
        s.spawn(|| {
            let _ga = a.lock().unwrap();
            let _gb = b.lock().unwrap();
        });
        s.spawn(|| {
            let _ga = a.lock().unwrap();
            let _gb = b.lock().unwrap();
        });
    });
}
"#;
    let abba_src = r#"use std::sync::Mutex;
fn main() {
    let a = Mutex::new(0u64);
    let b = Mutex::new(0u64);
    std::thread::scope(|s| {
        s.spawn(|| {
            let _ga = a.lock().unwrap();
            let _gb = b.lock().unwrap();
        });
        s.spawn(|| {
            let _gb = b.lock().unwrap();
            let _ga = a.lock().unwrap();
        });
    });
}
"#;
    let ir_pass = extract("scope_pass", pass_src);
    assert!(
        ir_pass.facts.soundness_boundary.complete(),
        "{:?}",
        ir_pass.facts.soundness_boundary
    );
    assert_eq!(check(&ir_pass), Outcome::Pass, "{:?}", ir_pass.program);

    let ir_abba = extract("scope_abba", abba_src);
    assert!(
        ir_abba.facts.soundness_boundary.complete(),
        "{:?}",
        ir_abba.facts.soundness_boundary
    );
    assert_eq!(check(&ir_abba), Outcome::Fail, "{:?}", ir_abba.program);
}

#[test]
fn std_sync_barrier_pass_and_deadlock() {
    let make_src = |parties: usize| {
        format!(
            r#"use std::sync::{{Arc, Barrier}};
fn main() {{
    let bar = Arc::new(Barrier::new({parties}));
    let b1 = bar.clone();
    let h1 = std::thread::spawn(move || {{
        b1.wait();
    }});
    let h2 = std::thread::spawn(move || {{
        bar.wait();
    }});
    h1.join().unwrap();
    h2.join().unwrap();
}}
"#
        )
    };
    let ir_pass = extract("barrier_pass", &make_src(2));
    assert!(
        ir_pass.facts.soundness_boundary.complete(),
        "{:?}",
        ir_pass.facts.soundness_boundary
    );
    assert_eq!(check(&ir_pass), Outcome::Pass, "{:?}", ir_pass.program);

    let ir_dl = extract("barrier_dl", &make_src(3));
    assert!(
        ir_dl.facts.soundness_boundary.complete(),
        "{:?}",
        ir_dl.facts.soundness_boundary
    );
    assert_eq!(check(&ir_dl), Outcome::Fail, "{:?}", ir_dl.program);
}

#[test]
fn try_lock_branch_no_false_unlock() {
    let src = r#"use std::sync::Mutex;
fn main() {
    let m = Mutex::new(0u64);
    if let Ok(mut g) = m.try_lock() {
        *g += 1;
    }
}
"#;
    let ir = extract("try_lock", src);
    assert!(
        ir.facts.soundness_boundary.complete(),
        "{:?}",
        ir.facts.soundness_boundary
    );
    assert_eq!(check(&ir), Outcome::Pass, "{:?}", ir.program);
}

#[test]
fn multi_channel_distinct_instances() {
    let src = r#"use std::sync::mpsc;
fn main() {
    let (req_tx, req_rx) = mpsc::sync_channel(1);
    let (resp_tx, resp_rx) = mpsc::sync_channel(1);
    req_tx.send(1).unwrap();
    let _q = req_rx.recv().unwrap();
    resp_tx.send(2).unwrap();
    let _r = resp_rx.recv().unwrap();
}
"#;
    let ir = extract("multi_chan", src);
    assert!(
        ir.facts.soundness_boundary.alias_complete,
        "{:?}",
        ir.facts.soundness_boundary
    );
    let chans: Vec<&str> = ir.program.modules[0]
        .resources
        .iter()
        .filter(|r| r.res_type == "Channel")
        .map(|r| r.name.as_str())
        .collect();
    assert_eq!(chans.len(), 2, "{chans:?}");
    assert!(!chans.contains(&"mailbox"), "{chans:?}");
}

#[test]
fn atomic_fetch_sub_swap_and_weak_cas() {
    let src = r#"use std::sync::atomic::{AtomicU64, Ordering::*};
static CNT: AtomicU64 = AtomicU64::new(10);
fn main() {
    let _ = CNT.fetch_sub(1, AcqRel);
    let _ = CNT.swap(5, SeqCst);
    let _ = CNT.compare_exchange_weak(5, 6, AcqRel, Relaxed);
}
"#;
    let ir = extract("atom_extra", src);
    assert!(
        ir.facts.soundness_boundary.complete(),
        "{:?}",
        ir.facts.soundness_boundary
    );
    let body = &ir.program.modules[0].functions[0].body;
    let has_nondet_branch = body.iter().any(|s| {
        matches!(
            s.op,
            sync_ir::ast::Op::Branch {
                nondeterministic: true,
                ..
            }
        )
    });
    assert!(has_nondet_branch, "{body:?}");
}

#[test]
fn poison_recovery_unwrap_or_else_is_sound_and_complete() {
    let src = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
struct Vault { a: u64, b: u64 }
fn transfer(m: &Mutex<Vault>, amt: u64) -> Option<()> {
    let mut g = m.lock().unwrap_or_else(|e| e.into_inner());
    let na = g.a.checked_sub(amt)?;
    let nb = g.b.checked_add(amt)?;
    g.a = na;
    g.b = nb;
    Some(())
}
fn main() {
    let m = Mutex::new(Vault { a: 10, b: 20 });
    let _ = transfer(&m, 5);
}
"#;
    let ir = extract("poison_recover_ok", src);
    assert!(
        ir.facts.soundness_boundary.complete(),
        "{:?}",
        ir.facts.soundness_boundary
    );
    assert_eq!(ir.sections.len(), 1);
    assert!(ir.sections[0].complete, "{:?}", ir.sections[0]);
    let rows = domain("poison_recover_ok_dom", src, conservation());
    assert!(!rows.is_empty() && rows.iter().all(|r| r.verdict == "PASS"), "{rows:?}");
}

#[test]
fn impure_unwrap_or_else_closure_stays_fail_closed() {
    let src = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
fn helper(other: &Mutex<u64>) { drop(other.lock()); }
fn main() {
    let m = Mutex::new(1u64);
    let o = Mutex::new(2u64);
    let mut g = m.lock().unwrap_or_else(|e| { helper(&o); e.into_inner() });
    *g += 1;
}
"#;
    let ir = extract("poison_recover_impure", src);
    assert!(
        !ir.facts.soundness_boundary.complete(),
        "impure unwrap_or_else closure must not be treated as transparent poison recovery: {:?}",
        ir.facts.soundness_boundary
    );
}

#[test]
fn match_lock_ok_err_and_option_ok_or_are_complete() {
    let src = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
struct Vault { a: u64, b: u64 }
fn transfer(m: &Mutex<Vault>, amt: u64) -> Result<(), &'static str> {
    let mut g = match m.lock() {
        Ok(guard) => guard,
        Err(_) => return Err("poisoned"),
    };
    let na = g.a.checked_sub(amt).ok_or("underflow")?;
    let nb = g.b.checked_add(amt).ok_or("overflow")?;
    g.a = na;
    g.b = nb;
    Ok(())
}
fn main() {
    let m = Mutex::new(Vault { a: 10, b: 20 });
    let _ = transfer(&m, 5);
}
"#;
    let ir = extract("match_lock_ok_or", src);
    assert!(
        ir.facts.soundness_boundary.complete(),
        "{:?}",
        ir.facts.soundness_boundary
    );
    assert_eq!(ir.sections.len(), 1);
    assert!(ir.sections[0].complete, "{:?}", ir.sections[0]);
    let rows = domain("match_lock_ok_or_dom", src, conservation());
    assert!(!rows.is_empty() && rows.iter().all(|r| r.verdict == "PASS"), "{rows:?}");
}

#[test]
fn readonly_struct_field_bound_does_not_report_missing_variable() {
    let src = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
struct Pool { a: u64, b: u64, limit: u64 }
fn transfer(m: &Mutex<Pool>, amt: u64) -> Option<()> {
    let mut g = m.lock().unwrap();
    let na = g.a.checked_sub(amt)?;
    let nb = g.b.checked_add(amt)?;
    g.a = na;
    g.b = nb;
    Some(())
}
fn main() {
    let m = Mutex::new(Pool { a: 10, b: 20, limit: 50 });
    let _ = transfer(&m, 5);
}
"#;
    let inv = DomainInvariant::Bounds {
        id: "a_le_limit".into(),
        scope: Default::default(),
        expr: Expr::Var("a".into()),
        min: Expr::Int(0),
        max: Expr::Var("limit".into()),
    };
    let rows = domain("readonly_field_bound", src, inv);
    assert!(
        !rows.is_empty() && rows.iter().all(|r| r.verdict == "PASS"),
        "untouched read-only field `limit` must stay bound to Pre(limit): {rows:?}"
    );
}

#[test]
fn safe_const_ptr_cast_preserves_unsafe_free() {
    let src = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
fn cmp_addr(a: &Mutex<u64>, b: &Mutex<u64>) -> bool {
    (a as *const Mutex<u64> as usize) < (b as *const Mutex<u64> as usize)
}
fn main() {
    let a = Mutex::new(1u64);
    let b = Mutex::new(2u64);
    let _ = cmp_addr(&a, &b);
}
"#;
    let ir = extract("safe_ptr_cast", src);
    assert!(
        ir.facts.soundness_boundary.unsafe_free,
        "safe `#![forbid(unsafe_code)]` pointer-to-usize cast must keep unsafe_free=true: {:?}",
        ir.facts.soundness_boundary
    );
}

// ──────────────────── mir-extractor v3 Bottleneck 1..8 Test Suite ────────────────────

fn extract_lib_cli(label: &str, files: &[(&str, &str)], extra_args: &[&str]) -> serde_json::Value {
    let cli = ensure_release_cli();
    let root = std::env::temp_dir().join(format!(
        "concverify-v3-{label}-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::create_dir_all(root.join("src")).unwrap();
    fs::write(
        root.join("Cargo.toml"),
        "[workspace]\n[package]\nname='svc_probe'\nversion='0.1.0'\nedition='2024'\n[lib]\npath='src/lib.rs'\n",
    )
    .unwrap();
    for (rel, contents) in files {
        let p = root.join(rel);
        if let Some(parent) = p.parent() {
            fs::create_dir_all(parent).unwrap();
        }
        fs::write(p, contents).unwrap();
    }
    let mut cmd = Command::new(&cli);
    cmd.env("CONCVERIFY_MIR", env!("CARGO_BIN_EXE_concverify-mir"))
        .args(["analyze-crate", root.to_str().unwrap()])
        .args(extra_args);
    let out = cmd.output().unwrap();
    let parsed: serde_json::Value = serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
        panic!(
            "CLI did not return valid JSON ({e}): stdout={} stderr={}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        )
    });
    let _ = fs::remove_dir_all(&root);
    parsed
}

// Bottleneck 1: Type-directed stdlib sync-relevance slicing + fail-closed adversarial checks
#[test]
fn v3_b1_benign_stdlib_logging_collections_and_yield_pass() {
    let src = r#"#![forbid(unsafe_code)]
use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex};
fn main() {
    let m = Arc::new(Mutex::new(0u64));
    let mut v = Vec::<u64>::new();
    v.push(1);
    v.push(2);
    let mut total = 0u64;
    for x in v {
        total += x;
    }
    let mut map = HashMap::<u64, String>::new();
    map.insert(total, String::from("ok"));
    let mut q = VecDeque::<u64>::new();
    q.push_back(total);
    let popped = q.pop_front();
    let is_empty = popped.is_none();
    assert_eq!(is_empty, false);
    let msg = format!("total={total}");
    println!("{msg}");
    std::thread::yield_now();
    let m1 = m.clone();
    let h1 = std::thread::spawn(move || {
        *m1.lock().unwrap() += 1;
    });
    let h2 = std::thread::spawn(move || {
        *m.lock().unwrap() += 2;
    });
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir = extract("v3_b1_benign", src);
    assert!(
        ir.facts.soundness_boundary.complete(),
        "benign stdlib ops must stay complete: {:?}",
        ir.facts.soundness_boundary
    );
    assert!(
        ir.facts.soundness_boundary.unmodeled_ops.is_empty(),
        "{:?}",
        ir.facts.soundness_boundary.unmodeled_ops
    );
    assert_eq!(check(&ir), Outcome::Pass, "{:?}", ir.program);
}

#[test]
fn v3_b1_adversarial_sync_display_park_and_fs_fail_closed() {
    let display_src = r#"#![forbid(unsafe_code)]
use std::fmt;
use std::sync::Mutex;
struct HiddenLock(Mutex<u64>);
impl fmt::Display for HiddenLock {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let g = self.0.lock().unwrap();
        write!(f, "{}", *g)
    }
}
fn main() {
    let w = HiddenLock(Mutex::new(1));
    let _s = format!("{w}");
}
"#;
    let ir_disp = extract("v3_b1_adv_display", display_src);
    assert!(
        !ir_disp.facts.soundness_boundary.complete(),
        "custom Display carrying a Mutex must NOT be silently skipped: {:?}",
        ir_disp.facts.soundness_boundary
    );
    assert_eq!(check(&ir_disp), Outcome::Unknown);

    let park_src = r#"#![forbid(unsafe_code)]
fn main() {
    std::thread::park();
}
"#;
    let ir_park = extract("v3_b1_adv_park", park_src);
    assert!(!ir_park.facts.soundness_boundary.complete());
    assert_eq!(check(&ir_park), Outcome::Unknown);

    let fs_src = r#"#![forbid(unsafe_code)]
fn main() {
    let _ = std::fs::read("nonexistent.txt");
}
"#;
    let ir_fs = extract("v3_b1_adv_fs", fs_src);
    assert!(!ir_fs.facts.soundness_boundary.complete());
    assert_eq!(check(&ir_fs), Outcome::Unknown);
}

// Bottleneck 2: Vec<JoinHandle<T>> + bounded spawn loop + .map().collect()
#[test]
fn v3_b2_vec_joinhandle_bounded_loop_and_map_collect() {
    let make_loop = |bar_n: usize| {
        format!(
            r#"#![forbid(unsafe_code)]
use std::sync::{{Arc, Barrier}};
const N: usize = 3;
fn main() {{
    let bar = Arc::new(Barrier::new({bar_n}));
    let mut handles = Vec::new();
    for _ in 0..N {{
        let b = bar.clone();
        handles.push(std::thread::spawn(move || {{
            b.wait();
        }}));
    }}
    for h in handles {{
        h.join().unwrap();
    }}
}}
"#
        )
    };
    let ir_pass = extract("v3_b2_loop_pass", &make_loop(3));
    assert!(
        ir_pass.facts.soundness_boundary.complete(),
        "{:?}",
        ir_pass.facts.soundness_boundary
    );
    assert_eq!(check(&ir_pass), Outcome::Pass, "{:?}", ir_pass.program);

    let ir_dl = extract("v3_b2_loop_dl", &make_loop(4));
    assert!(
        ir_dl.facts.soundness_boundary.complete(),
        "{:?}",
        ir_dl.facts.soundness_boundary
    );
    assert_eq!(check(&ir_dl), Outcome::Fail, "{:?}", ir_dl.program);

    let map_collect_src = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Barrier};
const N: usize = 2;
fn main() {
    let bar = Arc::new(Barrier::new(N));
    let handles: Vec<_> = (0..N)
        .map(|_| {
            let b = bar.clone();
            std::thread::spawn(move || {
                b.wait();
            })
        })
        .collect();
    for h in handles {
        h.join().unwrap();
    }
}
"#;
    let ir_mc = extract("v3_b2_map_collect", map_collect_src);
    assert!(
        ir_mc.facts.soundness_boundary.complete(),
        "{:?}",
        ir_mc.facts.soundness_boundary
    );
    assert_eq!(check(&ir_mc), Outcome::Pass, "{:?}", ir_mc.program);

    let dyn_src = r#"#![forbid(unsafe_code)]
fn run(n: usize) {
    let mut hs = Vec::new();
    for _ in 0..n {
        hs.push(std::thread::spawn(|| {}));
    }
    for h in hs {
        h.join().unwrap();
    }
}
fn main() {
    run(2);
}
"#;
    let ir_dyn = extract("v3_b2_dyn_bound", dyn_src);
    assert!(
        !ir_dyn.facts.soundness_boundary.color_complete,
        "dynamic loop bound must set color_complete=false: {:?}",
        ir_dyn.facts.soundness_boundary
    );
    assert_eq!(check(&ir_dyn), Outcome::Unknown);
}

// Bottleneck 3: Sharded lock collections + canonical ordering & adversarial violations
#[test]
fn v3_b3_sharded_locks_positive_and_adversarial() {
    let ordered_arr = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Mutex};
fn transfer(shards: &[Mutex<u64>; 4], i: usize, j: usize) {
    if i < j {
        let mut a = shards[i].lock().unwrap();
        let mut b = shards[j].lock().unwrap();
        *a = a.saturating_sub(1);
        *b = b.saturating_add(1);
    } else if j < i {
        let mut a = shards[j].lock().unwrap();
        let mut b = shards[i].lock().unwrap();
        *a = a.saturating_sub(1);
        *b = b.saturating_add(1);
    }
}
fn main() {
    let shards = Arc::new(std::array::from_fn::<Mutex<u64>, 4, _>(|_| Mutex::new(10)));
    let s1 = shards.clone();
    let h1 = std::thread::spawn(move || transfer(&s1, 0, 2));
    let h2 = std::thread::spawn(move || transfer(&shards, 2, 0));
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir_arr = extract("v3_b3_arr_ok", ordered_arr);
    assert!(
        ir_arr.facts.soundness_boundary.complete(),
        "{:?}",
        ir_arr.facts.soundness_boundary
    );
    assert_eq!(check(&ir_arr), Outcome::Pass, "{:?}", ir_arr.program);

    let ordered_vec = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Mutex};
fn transfer(shards: &Vec<Mutex<u64>>, i: usize, j: usize) {
    if i < j {
        let _a = shards[i].lock().unwrap();
        let _b = shards[j].lock().unwrap();
    } else if j < i {
        let _a = shards[j].lock().unwrap();
        let _b = shards[i].lock().unwrap();
    }
}
fn main() {
    let shards: Arc<Vec<Mutex<u64>>> = Arc::new((0..4).map(|_| Mutex::new(10)).collect());
    let s1 = shards.clone();
    let h1 = std::thread::spawn(move || transfer(&s1, 0, 3));
    let h2 = std::thread::spawn(move || transfer(&shards, 3, 0));
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir_vec = extract("v3_b3_vec_ok", ordered_vec);
    assert!(
        ir_vec.facts.soundness_boundary.complete(),
        "{:?}",
        ir_vec.facts.soundness_boundary
    );
    assert_eq!(check(&ir_vec), Outcome::Pass, "{:?}", ir_vec.program);

    let self_dl_src = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
fn bad_self(shards: &Vec<Mutex<u64>>, i: usize, j: usize) {
    let _a = shards[i].lock().unwrap();
    let _b = shards[j].lock().unwrap();
}
fn main() {
    let shards: Vec<Mutex<u64>> = (0..4).map(|_| Mutex::new(0)).collect();
    bad_self(&shards, 1, 1);
}
"#;
    let ir_self = extract("v3_b3_self_dl", self_dl_src);
    assert_eq!(check(&ir_self), Outcome::Fail, "{:?}", ir_self.program);

    let ne_abba_src = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Mutex};
fn bad_ne(shards: &Vec<Mutex<u64>>, i: usize, j: usize) {
    if i != j {
        let _a = shards[i].lock().unwrap();
        let _b = shards[j].lock().unwrap();
    }
}
fn main() {
    let shards: Arc<Vec<Mutex<u64>>> = Arc::new((0..4).map(|_| Mutex::new(0)).collect());
    let s1 = shards.clone();
    let h1 = std::thread::spawn(move || bad_ne(&s1, 0, 1));
    let h2 = std::thread::spawn(move || bad_ne(&shards, 1, 0));
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir_ne = extract("v3_b3_ne_abba", ne_abba_src);
    assert_eq!(check(&ir_ne), Outcome::Fail, "{:?}", ir_ne.program);

    let mod_src = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Mutex};
fn bad_mod(shards: &Vec<Mutex<u64>>, k1: usize, k2: usize) {
    if k1 < k2 {
        let a = k1 % 4;
        let b = k2 % 4;
        let _g1 = shards[a].lock().unwrap();
        let _g2 = shards[b].lock().unwrap();
    }
}
fn main() {
    let shards: Arc<Vec<Mutex<u64>>> = Arc::new((0..4).map(|_| Mutex::new(0)).collect());
    let s1 = shards.clone();
    let h1 = std::thread::spawn(move || bad_mod(&s1, 1, 4));
    let h2 = std::thread::spawn(move || bad_mod(&shards, 3, 4));
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir_mod = extract("v3_b3_mod", mod_src);
    assert_eq!(check(&ir_mod), Outcome::Fail, "{:?}", ir_mod.program);

    let cross_alias_src = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Mutex};
fn main() {
    let m = Arc::new(Mutex::new(0u64));
    let m2 = m.clone();
    let mut v = Vec::new();
    v.push(m);
    let _a = m2.lock().unwrap();
    let _b = v[0].lock().unwrap();
}
"#;
    let ir_alias = extract("v3_b3_cross_alias", cross_alias_src);
    assert!(
        !ir_alias.facts.soundness_boundary.alias_complete,
        "cross-aliased Arc<Mutex> in Vec must fail closed: {:?}",
        ir_alias.facts.soundness_boundary
    );
    assert_eq!(check(&ir_alias), Outcome::Unknown);
}

// Bottleneck 4: Poison-lock match `Ok(g) => g, Err(p) => p.into_inner()` + assert_eq! unwind
#[test]
fn v3_b4_poison_match_dual_branch_and_assert_unwind() {
    let ok_src = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
fn transfer(m: &Mutex<Pair>, amt: u64) {
    let mut g = match m.lock() {
        Ok(g) => g,
        Err(p) => p.into_inner(),
    };
    if g.a >= amt && g.b <= 100 && amt <= 100 {
        g.a -= amt;
        g.b += amt;
    }
}
fn main() {
    let m = Mutex::new(Pair { a: 50, b: 50 });
    transfer(&m, 10);
}
"#;
    let ir_ok = extract("v3_b4_ok", ok_src);
    assert!(
        ir_ok.facts.soundness_boundary.complete(),
        "{:?}",
        ir_ok.facts.soundness_boundary
    );
    assert!(
        ir_ok.facts.o3_data_guards.iter().all(|g| {
            g.required_lock
                .as_ref()
                .is_some_and(|req| g.definitely_held_locks.contains(req))
        }),
        "must-held lockset must include lock across poison match merge: {:?}",
        ir_ok.facts.o3_data_guards
    );
    assert_eq!(check(&ir_ok), Outcome::Pass);
    let rows_ok = domain("v3_b4_ok_dom", ok_src, conservation());
    assert!(
        !rows_ok.is_empty() && rows_ok.iter().all(|r| r.verdict == "PASS"),
        "{rows_ok:?}"
    );

    let buggy_after = ok_src.replace("g.b += amt;", "g.b += 0;");
    let rows_after = domain("v3_b4_bug_after", &buggy_after, conservation());
    assert!(rows_after.iter().any(|r| r.verdict == "FAIL"), "{rows_after:?}");

    let buggy_err_arm = ok_src.replace(
        "Err(p) => p.into_inner(),",
        "Err(p) => { let mut g = p.into_inner(); if g.a >= 1 { g.a -= 1; } g },",
    );
    let rows_err = domain("v3_b4_bug_err", &buggy_err_arm, conservation());
    assert!(rows_err.iter().any(|r| r.verdict == "FAIL"), "{rows_err:?}");

    let assert_unwind_src = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
fn transfer(m: &Mutex<Pair>, amt: u64) {
    let mut g = m.lock().unwrap();
    if g.a >= amt && g.b <= 100 && amt <= 100 {
        g.a -= amt;
        assert_eq!(amt, 0);
        g.b += amt;
    }
}
fn main() {}
"#;
    let rows_unwind = domain("v3_b4_assert_unwind", assert_unwind_src, conservation());
    assert!(
        rows_unwind
            .iter()
            .any(|r| r.verdict == "FAIL" && matches!(r.exit, Some(ExitKind::UnwindExit))),
        "assert_eq! after partial mutation must fail on UnwindExit: {rows_unwind:?}"
    );
}

// Bottleneck 5: Local closures (`Fn::call`, `FnMut::call_mut`, `FnOnce::call_once`)
#[test]
fn v3_b5_local_closures_pass_and_abba_fail() {
    let pass_src = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Mutex};
fn main() {
    let acc1 = Arc::new(Mutex::new(0u64));
    let m1 = Arc::new(Mutex::new(0u64));
    let m2 = Arc::new(Mutex::new(0u64));
    let add = |acc: &Arc<Mutex<u64>>, n: u64| {
        *acc.lock().unwrap() += n;
    };
    add(&acc1, 10);
    let a1 = m1.clone();
    let b1 = m2.clone();
    let step = move || {
        let _ga = a1.lock().unwrap();
        let _gb = b1.lock().unwrap();
    };
    step();
    let _ga = m1.lock().unwrap();
    let _gb = m2.lock().unwrap();
}
"#;
    let ir_pass = extract("v3_b5_ok", pass_src);
    assert!(
        ir_pass.facts.soundness_boundary.complete(),
        "{:?}",
        ir_pass.facts.soundness_boundary
    );
    assert_eq!(check(&ir_pass), Outcome::Pass, "{:?}", ir_pass.program);

    let abba_src = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Mutex};
fn main() {
    let m1 = Arc::new(Mutex::new(0u64));
    let m2 = Arc::new(Mutex::new(0u64));
    let lock_pair = |first: &Arc<Mutex<u64>>, second: &Arc<Mutex<u64>>| {
        let _a = first.lock().unwrap();
        let _b = second.lock().unwrap();
    };
    let a1 = m1.clone();
    let b1 = m2.clone();
    let h1 = std::thread::spawn(move || lock_pair(&a1, &b1));
    let h2 = std::thread::spawn(move || lock_pair(&m2, &m1));
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir_abba = extract("v3_b5_abba", abba_src);
    assert!(
        ir_abba.facts.soundness_boundary.complete(),
        "{:?}",
        ir_abba.facts.soundness_boundary
    );
    assert_eq!(check(&ir_abba), Outcome::Fail, "{:?}", ir_abba.program);
}

// Bottleneck 6: Compile-time const evaluation for Barrier / sync_channel
#[test]
fn v3_b6_const_folding_barrier_and_channel() {
    let make_src = |threads: usize| {
        let spawns = (0..threads)
            .map(|i| {
                format!(
                    "let b{i} = bar.clone(); let h{i} = std::thread::spawn(move || {{ b{i}.wait(); }});"
                )
            })
            .collect::<Vec<_>>()
            .join("\n    ");
        let joins = (0..threads)
            .map(|i| format!("h{i}.join().unwrap();"))
            .collect::<Vec<_>>()
            .join("\n    ");
        format!(
            r#"#![forbid(unsafe_code)]
use std::sync::{{Arc, Barrier, mpsc}};
const WORKERS: usize = 3;
struct Cfg;
impl Cfg {{
    const CAP: usize = 2;
}}
fn main() {{
    let bar = Arc::new(Barrier::new(WORKERS));
    let (tx, rx) = mpsc::sync_channel::<i32>(Cfg::CAP);
    tx.send(1).unwrap();
    let _ = rx.recv().unwrap();
    {spawns}
    {joins}
}}
"#
        )
    };
    let ir_pass = extract("v3_b6_const_ok", &make_src(3));
    assert!(
        !ir_pass
            .facts
            .soundness_boundary
            .unmodeled_ops
            .iter()
            .any(|u| u.reason == "dynamic_barrier_count" || u.reason == "unbounded_or_dynamic_channel"),
        "{:?}",
        ir_pass.facts.soundness_boundary
    );
    assert!(
        ir_pass.program.modules[0]
            .resources
            .iter()
            .any(|r| r.res_type == "Barrier" && r.count == Some(3)),
        "{:?}",
        ir_pass.program.modules[0].resources
    );
    assert!(
        ir_pass.program.modules[0]
            .resources
            .iter()
            .any(|r| r.res_type == "Channel" && r.capacity == Some(2)),
        "{:?}",
        ir_pass.program.modules[0].resources
    );
    // std::sync::mpsc intentionally keeps `channel_disconnect_semantics` fail-closed.
    assert_eq!(check(&ir_pass), Outcome::Unknown, "{:?}", ir_pass.program);

    let bar_only = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Barrier};
const WORKERS: usize = 3;
fn main() {
    let bar = Arc::new(Barrier::new(WORKERS));
    let b0 = bar.clone();
    let h0 = std::thread::spawn(move || { b0.wait(); });
    let b1 = bar.clone();
    let h1 = std::thread::spawn(move || { b1.wait(); });
    let b2 = bar.clone();
    let h2 = std::thread::spawn(move || { b2.wait(); });
    h0.join().unwrap();
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir_bar = extract("v3_b6_const_bar_only", bar_only);
    assert!(ir_bar.facts.soundness_boundary.complete(), "{:?}", ir_bar.facts.soundness_boundary);
    assert_eq!(check(&ir_bar), Outcome::Pass, "{:?}", ir_bar.program);

    let bar_dl = r#"#![forbid(unsafe_code)]
use std::sync::{Arc, Barrier};
const WORKERS: usize = 3;
fn main() {
    let bar = Arc::new(Barrier::new(WORKERS));
    let b0 = bar.clone();
    let h0 = std::thread::spawn(move || { b0.wait(); });
    let b1 = bar.clone();
    let h1 = std::thread::spawn(move || { b1.wait(); });
    h0.join().unwrap();
    h1.join().unwrap();
}
"#;
    let ir_fail = extract("v3_b6_const_dl", bar_dl);
    assert_eq!(check(&ir_fail), Outcome::Fail, "{:?}", ir_fail.program);
}

// Bottleneck 7: Rust 1.102 generic Atomic::<T> + weak ordering + AtomicPtr fail-closed
#[test]
fn v3_b7_generic_atomic_pass_weak_fail_and_ptr_unknown() {
    let ok_src = r#"#![forbid(unsafe_code)]
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
static FLAG: AtomicBool = AtomicBool::new(false);
static CNT: AtomicU64 = AtomicU64::new(0);
fn main() {
    let h1 = std::thread::spawn(|| {
        let _ = CNT.compare_exchange(0, 1, Ordering::AcqRel, Ordering::Acquire);
        FLAG.store(true, Ordering::Release);
    });
    let h2 = std::thread::spawn(|| {
        let _ = FLAG.load(Ordering::Acquire);
    });
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir_ok = extract("v3_b7_atomic_ok", ok_src);
    assert!(
        ir_ok.facts.soundness_boundary.complete(),
        "{:?}",
        ir_ok.facts.soundness_boundary
    );
    assert!(
        ir_ok.facts.soundness_boundary.unmodeled_ops.is_empty(),
        "{:?}",
        ir_ok.facts.soundness_boundary.unmodeled_ops
    );
    assert_eq!(check(&ir_ok), Outcome::Pass, "{:?}", ir_ok.program);

    let weak_src = r#"#![forbid(unsafe_code)]
use std::sync::atomic::{AtomicU64, Ordering};
static CNT: AtomicU64 = AtomicU64::new(0);
fn main() {
    let h1 = std::thread::spawn(|| {
        let _ = CNT.compare_exchange(0, 1, Ordering::Relaxed, Ordering::Relaxed);
    });
    let h2 = std::thread::spawn(|| {
        let _ = CNT.load(Ordering::Relaxed);
    });
    h1.join().unwrap();
    h2.join().unwrap();
}
"#;
    let ir_weak = extract("v3_b7_atomic_weak", weak_src);
    let weak_contract = serde_json::from_str(
        r#"{"name":"atom_weak","properties":[{"kind":"health","id":"weak","checks":["weak_ordering_hazard"]}]}"#,
    )
    .unwrap();
    assert_eq!(
        verify_sync(&ir_weak, &weak_contract, false).outcome,
        Outcome::Fail,
        "{:?}",
        ir_weak.program
    );

    let ptr_src = r#"#![forbid(unsafe_code)]
use std::sync::atomic::{AtomicPtr, Ordering};
fn main() {
    let p = AtomicPtr::new(std::ptr::null_mut::<u64>());
    let _ = p.load(Ordering::Acquire);
}
"#;
    let ir_ptr = extract("v3_b7_atomic_ptr", ptr_src);
    assert!(
        !ir_ptr.facts.soundness_boundary.complete(),
        "AtomicPtr must stay fail-closed: {:?}",
        ir_ptr.facts.soundness_boundary
    );
    assert_eq!(check(&ir_ptr), Outcome::Unknown);
}

// Bottleneck 8: Multi-module `src/lib.rs` + submodule `pub struct OrderService` / `QueueService`
#[test]
fn v3_b8_multi_module_lib_service_pass_condvar_and_abba() {
    let lib_rs = "pub mod service;\npub use service::OrderService;\n";
    let ok_service = r#"#![forbid(unsafe_code)]
use std::sync::Mutex;
pub struct OrderService {
    orders: Mutex<u64>,
    inventory: Mutex<u64>,
}
impl OrderService {
    pub fn new() -> Self {
        Self { orders: Mutex::new(0), inventory: Mutex::new(100) }
    }
    pub fn place_order(&self) {
        let mut o = self.orders.lock().unwrap();
        let mut inv = self.inventory.lock().unwrap();
        *o += 1;
        *inv = inv.saturating_sub(1);
    }
    pub fn restock(&self) {
        let _o = self.orders.lock().unwrap();
        let mut inv = self.inventory.lock().unwrap();
        *inv += 10;
    }
}
"#;
    let rep_ok = extract_lib_cli(
        "b8_order_ok",
        &[("src/lib.rs", lib_rs), ("src/service.rs", ok_service)],
        &["--lib-service", "OrderService"],
    );
    assert_eq!(rep_ok["verdict"], "PASS", "{rep_ok}");
    assert_eq!(rep_ok["complete"], true, "{rep_ok}");

    let abba_service = ok_service.replace(
        "let _o = self.orders.lock().unwrap();\n        let mut inv = self.inventory.lock().unwrap();",
        "let mut inv = self.inventory.lock().unwrap();\n        let _o = self.orders.lock().unwrap();",
    );
    let rep_abba = extract_lib_cli(
        "b8_order_abba",
        &[("src/lib.rs", lib_rs), ("src/service.rs", &abba_service)],
        &[],
    );
    assert_eq!(rep_abba["verdict"], "FAIL", "{rep_abba}");

    let queue_lib = "pub mod queue;\npub use queue::QueueService;\n";
    let queue_service = r#"#![forbid(unsafe_code)]
use std::sync::{Condvar, Mutex};
pub struct QueueService {
    ready: Mutex<bool>,
    cv: Condvar,
}
impl QueueService {
    pub fn new() -> Self {
        Self { ready: Mutex::new(false), cv: Condvar::new() }
    }
    pub fn push(&self) {
        let mut g = self.ready.lock().unwrap();
        *g = true;
        self.cv.notify_one();
    }
    pub fn pop(&self) {
        let mut g = self.ready.lock().unwrap();
        while !*g {
            g = self.cv.wait(g).unwrap();
        }
        *g = false;
    }
}
"#;
    let rep_q = extract_lib_cli(
        "b8_queue_cv",
        &[("src/lib.rs", queue_lib), ("src/queue.rs", queue_service)],
        &["--lib-service", "QueueService"],
    );
    assert_eq!(rep_q["verdict"], "PASS", "{rep_q}");
}
