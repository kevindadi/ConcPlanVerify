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
