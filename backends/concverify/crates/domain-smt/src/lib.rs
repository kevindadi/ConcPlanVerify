mod linear;
use serde::Serialize;
use std::{
    collections::BTreeMap as Map,
    fs,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use sync_ir::sync::*;

#[derive(Debug, Serialize)]
pub struct ResultRow {
    pub function: String,
    pub id: String,
    pub verdict: String,
    pub complete: bool,
    pub reason: String,
    pub exit: Option<ExitKind>,
    pub span: Option<SourceSpan>,
    pub model: Map<String, String>,
    pub query: Option<PathBuf>,
}
type Env = Map<String, String>;
type Check<T> = Result<T, &'static str>;
fn expr(e: &Expr, pre: &Env, cur: &Env) -> Check<String> {
    let sub = |x| expr(x, pre, cur);
    Ok(match e {
        Expr::Bool(b) => b.to_string(),
        Expr::Int(v) if *v < 0 => format!("(- {})", v.unsigned_abs()),
        Expr::Int(v) => v.to_string(),
        Expr::Pre(k) => pre.get(k).ok_or("missing_input")?.clone(),
        Expr::Var(k) => cur.get(k).ok_or("missing_variable")?.clone(),
        Expr::Not(x) => format!("(not {})", sub(x)?),
        Expr::If(c, a, b) => format!("(ite {} {} {})", sub(c)?, sub(a)?, sub(b)?),
        Expr::Bin(op, a, b) => {
            let symbol = match op {
                Binary::Add => "+",
                Binary::Sub => "-",
                Binary::Mul => "*",
                Binary::Eq => "=",
                Binary::Lt => "<",
                Binary::Le => "<=",
                Binary::Ge => ">=",
                Binary::Gt => ">",
                Binary::And => "and",
                Binary::Or => "or",
                _ => return Err("needs_typed_arithmetic"),
            };
            format!("({symbol} {} {})", sub(a)?, sub(b)?)
        }
    })
}
fn declarations(s: &CriticalSectionIr) -> (String, Env) {
    let mut text = String::new();
    let mut pre = Map::new();
    for (i, (k, t)) in s.inputs.iter().enumerate() {
        let x = format!("x{i}");
        pre.insert(k.clone(), x.clone());
        if matches!(t, ScalarTy::Bool) {
            text += &format!("(declare-const {x} Bool)\n");
            continue;
        }
        let (sign, bits) = match t {
            ScalarTy::I8 => (true, 8),
            ScalarTy::I16 => (true, 16),
            ScalarTy::I32 => (true, 32),
            ScalarTy::I64 => (true, 64),
            ScalarTy::I128 => (true, 128),
            ScalarTy::Isize => (true, isize::BITS),
            ScalarTy::U8 => (false, 8),
            ScalarTy::U16 => (false, 16),
            ScalarTy::U32 => (false, 32),
            ScalarTy::U64 => (false, 64),
            ScalarTy::U128 => (false, 128),
            ScalarTy::Usize => (false, usize::BITS),
            ScalarTy::Bool => unreachable!(),
        };
        let max = u128::MAX >> (128 - bits + u32::from(sign));
        let min = if sign {
            format!("(- {})", max + 1)
        } else {
            "0".into()
        };
        text += &format!("(declare-const {x} Int)\n(assert (and (<= {min} {x}) (<= {x} {max})))\n");
    }
    (text, pre)
}
fn vc(inv: &DomainInvariant, pre: &Env, post: &Env) -> Check<String> {
    let old = |e| expr(e, pre, pre);
    let new = |e| expr(e, pre, post);
    let (a, b) = match inv {
        DomainInvariant::Conservation {
            expr_lhs: l,
            expr_rhs: r,
            ..
        } => (
            format!("(= {} {})", old(l)?, old(r)?),
            format!("(= {} {})", new(l)?, new(r)?),
        ),
        DomainInvariant::Bounds {
            expr: e, min, max, ..
        } => (
            format!(
                "(and (<= {} {}) (<= {} {}))",
                old(min)?,
                old(e)?,
                old(e)?,
                old(max)?
            ),
            format!(
                "(and (<= {} {}) (<= {} {}))",
                new(min)?,
                new(e)?,
                new(e)?,
                new(max)?
            ),
        ),
        DomainInvariant::Monotonic {
            expr: e, strict, ..
        } => (
            "true".into(),
            format!(
                "({} {} {})",
                if *strict { ">" } else { ">=" },
                new(e)?,
                old(e)?
            ),
        ),
        DomainInvariant::Predicate {
            pre: p, post: q, ..
        } => (
            p.as_ref().map(old).transpose()?.unwrap_or("true".into()),
            new(q)?,
        ),
    };
    Ok(format!("(and {a} (not {b}))"))
}

fn solve(path: &Path, solver: &str, pre: &Env) -> Check<Option<Env>> {
    let selected = if solver == "auto" {
        std::env::var("CONCVERIFY_SMT_SOLVER").unwrap_or_default()
    } else {
        solver.into()
    };
    let choices = if selected.is_empty() {
        vec!["z3", "cvc5"]
    } else {
        vec![selected.as_str()]
    };
    for bin in choices {
        let mut cmd = Command::new(bin);
        if bin.to_lowercase().contains("cvc5") {
            cmd.args(["--lang=smt2", "--produce-models", "--tlimit=5000"]);
        } else {
            cmd.args(["-smt2", "-T:5"]);
        }
        let Ok(mut child) = cmd
            .arg(path)
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
        else {
            continue;
        };
        let start = Instant::now();
        while child.try_wait().map_err(|_| "solver_io")?.is_none() {
            if start.elapsed() > Duration::from_secs(7) {
                let _ = child.kill();
                let _ = child.wait();
                return Err("solver_timeout");
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        let output = child.wait_with_output().map_err(|_| "solver_io")?;
        let text = String::from_utf8_lossy(&output.stdout);
        return parse_result(&text, pre);
    }
    Err("solver_unavailable")
}
// SAT is the proof of a violation. A solver may omit unconstrained
// symbols from its model. Report only values it supplied.
fn parse_result(text: &str, pre: &Env) -> Check<Option<Env>> {
    let mut lines = text.lines();
    match lines.next().map(str::trim) {
        Some("unsat") => Ok(None),
        Some("sat") => {
            let words = text
                .split(|c: char| c == '(' || c == ')' || c.is_whitespace())
                .filter(|s| !s.is_empty())
                .collect::<Vec<_>>();
            let mut model = Map::new();
            for (key, var) in pre {
                let Some(i) = words
                    .windows(2)
                    .position(|w| w[0] == "define-fun" && w[1] == var)
                else {
                    continue;
                };
                let value = *words.get(i + 3).ok_or("bad_model")?;
                model.insert(
                    key.clone(),
                    if value == "-" {
                        format!("-{}", words.get(i + 4).ok_or("bad_model")?)
                    } else {
                        value.into()
                    },
                );
            }
            Ok(Some(model))
        }
        Some("timeout") => Err("solver_timeout"),
        _ => Err("solver_unknown"),
    }
}
#[test]
fn partial_model_is_a_violation() {
    let names = Env::from([
        ("unused".into(), "x0".into()),
        ("amount".into(), "x1".into()),
    ]);
    let model = parse_result("sat\n(model (define-fun x1 () Int (- 2)))", &names)
        .unwrap()
        .unwrap();
    assert_eq!(model["amount"], "-2");
    assert!(!model.contains_key("unused"));
}
pub fn verify(
    s: &CriticalSectionIr,
    inv: &DomainInvariant,
    solver: &str,
    dir: &Path,
) -> Vec<ResultRow> {
    let id = match inv {
        DomainInvariant::Conservation { id, .. }
        | DomainInvariant::Bounds { id, .. }
        | DomainInvariant::Monotonic { id, .. }
        | DomainInvariant::Predicate { id, .. } => id,
    };
    let row = |reason: &str| ResultRow {
        function: s.function.clone(),
        id: id.clone(),
        verdict: "UNKNOWN".into(),
        complete: false,
        reason: reason.into(),
        exit: None,
        span: None,
        model: Map::new(),
        query: None,
    };
    let mut rows = vec![];
    let result = (|| -> Check<()> {
        if !s.complete {
            return Err("incomplete_section");
        }
        fs::create_dir_all(dir).map_err(|_| "query_directory")?;
        let (decl, pre) = declarations(s);
        let mut stack = vec![(0, pre.clone(), String::new(), 0)];
        let mut budget = 4096;
        while let Some((i, mut env, path, depth)) = stack.pop() {
            if depth >= s.blocks.len() || budget == 0 {
                return Err("section_frontier");
            }
            budget -= 1;
            let b = s.blocks.get(i as usize).ok_or("invalid_edge")?;
            for (k, e) in &b.bindings {
                let v = expr(e, &pre, &env)?;
                env.insert(k.clone(), v);
            }
            match &b.next {
                Terminator::Goto(j) => stack.push((*j, env, path, depth + 1)),
                Terminator::Branch(c, a, b) => {
                    let cond = expr(c, &pre, &env)?;
                    stack.push((
                        *b,
                        env.clone(),
                        format!("{path}(assert (not {cond}))\n"),
                        depth + 1,
                    ));
                    stack.push((*a, env, format!("{path}(assert {cond})\n"), depth + 1));
                }
                Terminator::Exit(e) => {
                    if matches!(e.kind, ExitKind::EarlyReturnErr)
                        && matches!(
                            inv,
                            DomainInvariant::Predicate {
                                check_err_exits: false,
                                ..
                            }
                        )
                    {
                        continue;
                    }
                    let mut post = env.clone();
                    for (k, x) in &e.post {
                        post.insert(k.clone(), expr(x, &pre, &env)?);
                    }
                    let formula = vc(inv, &pre, &post)?;
                    let logic = if formula.contains("(* ") || path.contains("(* ") {
                        "QF_NIA"
                    } else {
                        "QF_LIA"
                    };
                    let query = format!(
                        "(set-logic {logic})\n(set-option :produce-models true)\n{decl}{path}(assert {formula})\n(check-sat)\n(get-model)\n"
                    );
                    static NEXT: std::sync::atomic::AtomicU64 =
                        std::sync::atomic::AtomicU64::new(0);
                    let file = dir.join(format!(
                        "vc-{}-{}.smt2",
                        std::process::id(),
                        NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
                    ));
                    fs::write(&file, query).map_err(|_| "query_write")?;
                    let mut r = row("");
                    r.exit = Some(e.kind.clone());
                    r.span = e.span.clone();
                    r.query = Some(file.clone());
                    match linear::check(s, inv, e)
                        .map(Ok)
                        .unwrap_or_else(|| solve(&file, solver, &pre))
                    {
                        Ok(Some(m)) => {
                            r.verdict = "FAIL".into();
                            r.complete = true;
                            r.model = m;
                        }
                        Ok(None) => {
                            r.verdict = "PASS".into();
                            r.complete = true;
                        }
                        Err(reason) => r.reason = reason.into(),
                    }
                    rows.push(r);
                }
            }
        }
        if rows.is_empty() {
            return Err("no_checked_exit");
        }
        Ok(())
    })();
    if let Err(reason) = result {
        rows.push(row(reason))
    }
    rows
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum GroundVal {
    Int(i128),
    Bool(bool),
}

fn eval_ground(e: &Expr, values: &Map<String, Expr>) -> Option<GroundVal> {
    match e {
        Expr::Int(v) => Some(GroundVal::Int(*v)),
        Expr::Bool(b) => Some(GroundVal::Bool(*b)),
        Expr::Var(k) => eval_ground(values.get(k)?, &Map::new()),
        Expr::Pre(_) => None,
        Expr::Not(x) => match eval_ground(x, values)? {
            GroundVal::Bool(b) => Some(GroundVal::Bool(!b)),
            _ => None,
        },
        Expr::If(c, a, b) => match eval_ground(c, values)? {
            GroundVal::Bool(true) => eval_ground(a, values),
            GroundVal::Bool(false) => eval_ground(b, values),
            _ => None,
        },
        Expr::Bin(op, a, b) => match (eval_ground(a, values)?, eval_ground(b, values)?) {
            (GroundVal::Int(x), GroundVal::Int(y)) => Some(match op {
                Binary::Add => GroundVal::Int(x.checked_add(y)?),
                Binary::Sub => GroundVal::Int(x.checked_sub(y)?),
                Binary::Mul => GroundVal::Int(x.checked_mul(y)?),
                Binary::Eq => GroundVal::Bool(x == y),
                Binary::Lt => GroundVal::Bool(x < y),
                Binary::Le => GroundVal::Bool(x <= y),
                Binary::Ge => GroundVal::Bool(x >= y),
                Binary::Gt => GroundVal::Bool(x > y),
                _ => return None,
            }),
            (GroundVal::Bool(x), GroundVal::Bool(y)) => Some(match op {
                Binary::Eq => GroundVal::Bool(x == y),
                Binary::And => GroundVal::Bool(x && y),
                Binary::Or => GroundVal::Bool(x || y),
                _ => return None,
            }),
            _ => None,
        },
    }
}

fn collect_vars<'a>(e: &'a Expr, out: &mut std::collections::BTreeSet<&'a str>) {
    match e {
        Expr::Var(k) => {
            out.insert(k.as_str());
        }
        Expr::Not(a) => collect_vars(a, out),
        Expr::Bin(_, a, b) => {
            collect_vars(a, out);
            collect_vars(b, out);
        }
        Expr::If(a, b, c) => {
            collect_vars(a, out);
            collect_vars(b, out);
            collect_vars(c, out);
        }
        _ => {}
    }
}

fn eval_init_invariant(inv: &DomainInvariant, values: &Map<String, Expr>) -> Option<bool> {
    match inv {
        DomainInvariant::Monotonic { .. } => None,
        DomainInvariant::Conservation {
            expr_lhs, expr_rhs, ..
        } => Some(eval_ground(expr_lhs, values)? == eval_ground(expr_rhs, values)?),
        DomainInvariant::Bounds {
            expr: e, min, max, ..
        } => match (
            eval_ground(min, values)?,
            eval_ground(e, values)?,
            eval_ground(max, values)?,
        ) {
            (GroundVal::Int(lo), GroundVal::Int(v), GroundVal::Int(hi)) => {
                Some(lo <= v && v <= hi)
            }
            _ => None,
        },
        DomainInvariant::Predicate { post, .. } => match eval_ground(post, values)? {
            GroundVal::Bool(b) => Some(b),
            _ => None,
        },
    }
}

fn init_formula(inv: &DomainInvariant, env: &Env) -> Check<String> {
    let eval = |e| expr(e, env, env);
    Ok(match inv {
        DomainInvariant::Monotonic { .. } => return Err("relational_invariant"),
        DomainInvariant::Conservation {
            expr_lhs: l,
            expr_rhs: r,
            ..
        } => format!("(= {} {})", eval(l)?, eval(r)?),
        DomainInvariant::Bounds {
            expr: e, min, max, ..
        } => format!(
            "(and (<= {} {}) (<= {} {}))",
            eval(min)?,
            eval(e)?,
            eval(e)?,
            eval(max)?
        ),
        DomainInvariant::Predicate { post, .. } => eval(post)?,
    })
}

fn infer_is_bool(e: &Expr) -> bool {
    match e {
        Expr::Bool(_) | Expr::Not(_) => true,
        Expr::Bin(
            Binary::Eq
            | Binary::Lt
            | Binary::Le
            | Binary::Ge
            | Binary::Gt
            | Binary::And
            | Binary::Or,
            _,
            _,
        ) => true,
        Expr::If(_, a, _) => infer_is_bool(a),
        _ => false,
    }
}

pub fn verify_init(
    init: &InitState,
    inv: &DomainInvariant,
    solver: &str,
    dir: &Path,
) -> Option<ResultRow> {
    if !inv.has_init_obligation() {
        return None;
    }
    let mut r = ResultRow {
        function: init.function.clone(),
        id: inv.id().to_string(),
        verdict: "UNKNOWN".into(),
        complete: false,
        reason: String::new(),
        exit: Some(ExitKind::Init),
        span: init.span.clone(),
        model: Map::new(),
        query: None,
    };
    if !init.complete {
        r.reason = "incomplete_init".into();
        return Some(r);
    }
    let mut vars = std::collections::BTreeSet::new();
    match inv {
        DomainInvariant::Conservation {
            expr_lhs, expr_rhs, ..
        } => {
            collect_vars(expr_lhs, &mut vars);
            collect_vars(expr_rhs, &mut vars);
        }
        DomainInvariant::Bounds { expr, min, max, .. } => {
            collect_vars(expr, &mut vars);
            collect_vars(min, &mut vars);
            collect_vars(max, &mut vars);
        }
        DomainInvariant::Predicate { post, .. } => {
            collect_vars(post, &mut vars);
        }
        DomainInvariant::Monotonic { .. } => return None,
    }
    if vars.iter().any(|k| !init.values.contains_key(*k)) {
        r.reason = "missing_init_variable".into();
        return Some(r);
    }
    let result = (|| -> Check<()> {
        let mut decl = String::new();
        let mut env = Env::new();
        let empty = Env::new();
        for (i, (k, v)) in init.values.iter().enumerate() {
            let sym = format!("x{i}");
            let sort = if infer_is_bool(v) { "Bool" } else { "Int" };
            let rhs = expr(v, &empty, &empty)?;
            decl += &format!("(declare-const {sym} {sort})\n(assert (= {sym} {rhs}))\n");
            env.insert(k.clone(), sym);
        }
        let inv_expr = init_formula(inv, &env)?;
        let formula = format!("(not {inv_expr})");
        let logic = if formula.contains("(* ") || decl.contains("(* ") {
            "QF_NIA"
        } else {
            "QF_LIA"
        };
        let query = format!(
            "(set-logic {logic})\n(set-option :produce-models true)\n{decl}(assert {formula})\n(check-sat)\n(get-model)\n"
        );
        fs::create_dir_all(dir).map_err(|_| "query_directory")?;
        static NEXT_INIT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let file = dir.join(format!(
            "init-vc-{}-{}.smt2",
            std::process::id(),
            NEXT_INIT.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        fs::write(&file, query).map_err(|_| "query_write")?;
        r.query = Some(file.clone());
        let outcome = match eval_init_invariant(inv, &init.values) {
            Some(true) => Ok(None),
            Some(false) => {
                let mut model = Map::new();
                for (k, v) in &init.values {
                    if let Some(gv) = eval_ground(v, &init.values) {
                        model.insert(
                            k.clone(),
                            match gv {
                                GroundVal::Int(n) => n.to_string(),
                                GroundVal::Bool(b) => b.to_string(),
                            },
                        );
                    }
                }
                Ok(Some(model))
            }
            None => solve(&file, solver, &env),
        };
        match outcome {
            Ok(Some(m)) => {
                r.verdict = "FAIL".into();
                r.complete = true;
                r.model = m;
            }
            Ok(None) => {
                r.verdict = "PASS".into();
                r.complete = true;
            }
            Err(reason) => r.reason = reason.into(),
        }
        Ok(())
    })();
    if let Err(reason) = result {
        r.reason = reason.into();
    }
    Some(r)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn transfer(bug: bool) {
        let sum = |op, a, b| Expr::Bin(op, Box::new(a), Box::new(b));
        let pre = |k: &str| Expr::Pre(k.into());
        let s = CriticalSectionIr {
            struct_names: vec![],
            function: "transfer".into(),
            locks: vec!["m".into()],
            inputs: ["a", "b", "amt"]
                .into_iter()
                .map(|k| (k.into(), ScalarTy::I64))
                .collect(),
            complete: true,
            blocks: vec![Block {
                bindings: vec![],
                next: Terminator::Exit(Exit {
                    span: None,
                    kind: ExitKind::Normal,
                    post: Map::from([
                        ("a".into(), sum(Binary::Sub, pre("a"), pre("amt"))),
                        (
                            "b".into(),
                            sum(
                                Binary::Add,
                                pre("b"),
                                if bug { Expr::Int(0) } else { pre("amt") },
                            ),
                        ),
                    ]),
                }),
            }],
        };
        let inv = DomainInvariant::Conservation {
            scope: Default::default(),
            id: "transfer".into(),
            expr_lhs: sum(Binary::Add, Expr::Var("a".into()), Expr::Var("b".into())),
            expr_rhs: sum(Binary::Add, pre("a"), pre("b")),
        };
        let r = verify(
            &s,
            &inv,
            "deliberately-missing",
            &std::env::temp_dir().join("concverify-tests"),
        );
        assert_eq!(r[0].verdict, if bug { "FAIL" } else { "PASS" });
        if bug {
            assert_eq!(r[0].model["amt"], "1");
        }
    }
    #[test]
    fn affine_proof() {
        transfer(false)
    }
    #[test]
    fn affine_witness() {
        transfer(true)
    }
    #[test]
    fn predicate_with_pre_skips_unconditional_init_check() {
        let init = InitState {
            struct_names: vec!["Account".into()],
            function: "main".into(),
            lock: "m".into(),
            values: Map::from([
                ("open".into(), Expr::Bool(false)),
                ("balance".into(), Expr::Int(0)),
            ]),
            complete: true,
            span: None,
        };
        let guarded = DomainInvariant::Predicate {
            id: "guarded".into(),
            scope: Default::default(),
            pre: Some(Expr::Var("open".into())),
            post: Expr::Bin(
                Binary::Gt,
                Box::new(Expr::Var("balance".into())),
                Box::new(Expr::Int(0)),
            ),
            check_err_exits: true,
        };
        assert!(!guarded.has_init_obligation());
        assert!(
            verify_init(
                &init,
                &guarded,
                "deliberately-missing",
                &std::env::temp_dir().join("concverify-tests"),
            )
            .is_none()
        );
    }
}
