mod linear;
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap as Map,
    fs,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use sync_ir::sync::*;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DomainCounterexample {
    pub pre_values: Map<String, String>,
    pub post_values: Map<String, String>,
    pub pre_summary: String,
    pub post_summary: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_line: Option<String>,
}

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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub counterexample: Option<DomainCounterexample>,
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
        counterexample: None,
    };
    let mut rows = vec![];
    let result = (|| -> Check<()> {
        if !s.complete {
            return Err("incomplete_section");
        }
        fs::create_dir_all(dir).map_err(|_| "query_directory")?;
        let (decl, pre) = declarations(s);
        let mut stack = vec![(0, pre.clone(), Vec::<(String, Expr)>::new(), String::new(), 0)];
        let mut budget = 4096;
        while let Some((i, mut env, mut path_bindings, path, depth)) = stack.pop() {
            if depth >= s.blocks.len() || budget == 0 {
                return Err("section_frontier");
            }
            budget -= 1;
            let b = s.blocks.get(i as usize).ok_or("invalid_edge")?;
            for (k, e) in &b.bindings {
                let v = expr(e, &pre, &env)?;
                env.insert(k.clone(), v);
                path_bindings.push((k.clone(), e.clone()));
            }
            match &b.next {
                Terminator::Goto(j) => stack.push((*j, env, path_bindings, path, depth + 1)),
                Terminator::Branch(c, a, b) => {
                    let cond = expr(c, &pre, &env)?;
                    stack.push((
                        *b,
                        env.clone(),
                        path_bindings.clone(),
                        format!("{path}(assert (not {cond}))\n"),
                        depth + 1,
                    ));
                    stack.push((
                        *a,
                        env,
                        path_bindings,
                        format!("{path}(assert {cond})\n"),
                        depth + 1,
                    ));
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
                            r.counterexample =
                                Some(build_counterexample(s, inv, e, &path_bindings, &m));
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

impl GroundVal {
    fn display(self) -> String {
        match self {
            GroundVal::Int(v) => v.to_string(),
            GroundVal::Bool(b) => b.to_string(),
        }
    }
}

fn parse_ground_val(s: &str) -> Option<GroundVal> {
    match s.trim() {
        "true" => Some(GroundVal::Bool(true)),
        "false" => Some(GroundVal::Bool(false)),
        other => other.parse::<i128>().ok().map(GroundVal::Int),
    }
}

fn eval_model_expr(
    e: &Expr,
    pre: &Map<String, GroundVal>,
    cur: &Map<String, GroundVal>,
) -> Option<GroundVal> {
    match e {
        Expr::Int(v) => Some(GroundVal::Int(*v)),
        Expr::Bool(b) => Some(GroundVal::Bool(*b)),
        Expr::Pre(k) => pre.get(k).copied(),
        Expr::Var(k) => cur.get(k).or_else(|| pre.get(k)).copied(),
        Expr::Not(x) => match eval_model_expr(x, pre, cur)? {
            GroundVal::Bool(b) => Some(GroundVal::Bool(!b)),
            _ => None,
        },
        Expr::If(c, a, b) => match eval_model_expr(c, pre, cur)? {
            GroundVal::Bool(true) => eval_model_expr(a, pre, cur),
            GroundVal::Bool(false) => eval_model_expr(b, pre, cur),
            _ => None,
        },
        Expr::Bin(op, a, b) => {
            let x = eval_model_expr(a, pre, cur)?;
            let y = eval_model_expr(b, pre, cur)?;
            match (x, y) {
                (GroundVal::Int(xi), GroundVal::Int(yi)) => Some(match op {
                    Binary::Add => GroundVal::Int(xi.checked_add(yi)?),
                    Binary::Sub => GroundVal::Int(xi.checked_sub(yi)?),
                    Binary::Mul => GroundVal::Int(xi.checked_mul(yi)?),
                    Binary::Eq => GroundVal::Bool(xi == yi),
                    Binary::Lt => GroundVal::Bool(xi < yi),
                    Binary::Le => GroundVal::Bool(xi <= yi),
                    Binary::Ge => GroundVal::Bool(xi >= yi),
                    Binary::Gt => GroundVal::Bool(xi > yi),
                    _ => return None,
                }),
                (GroundVal::Bool(xb), GroundVal::Bool(yb)) => Some(match op {
                    Binary::Eq => GroundVal::Bool(xb == yb),
                    Binary::And => GroundVal::Bool(xb && yb),
                    Binary::Or => GroundVal::Bool(xb || yb),
                    _ => return None,
                }),
                _ => None,
            }
        }
    }
}

fn fmt_expr(e: &Expr) -> String {
    match e {
        Expr::Int(v) => v.to_string(),
        Expr::Bool(b) => b.to_string(),
        Expr::Pre(k) => format!("pre({k})"),
        Expr::Var(k) => k.clone(),
        Expr::Not(x) => format!("!({})", fmt_expr(x)),
        Expr::If(c, a, b) => format!("if {} {{ {} }} else {{ {} }}", fmt_expr(c), fmt_expr(a), fmt_expr(b)),
        Expr::Bin(op, a, b) => {
            let sym = match op {
                Binary::Add => "+",
                Binary::Sub => "-",
                Binary::Mul => "*",
                Binary::Eq => "==",
                Binary::Lt => "<",
                Binary::Le => "<=",
                Binary::Ge => ">=",
                Binary::Gt => ">",
                Binary::And => "&&",
                Binary::Or => "||",
                Binary::CheckedAdd => "checked_add",
                Binary::CheckedSub => "checked_sub",
                Binary::SaturatingAdd => "saturating_add",
                Binary::SaturatingSub => "saturating_sub",
            };
            format!("{} {sym} {}", fmt_expr(a), fmt_expr(b))
        }
    }
}

fn fmt_expr_as_pre(e: &Expr) -> String {
    match e {
        Expr::Var(k) => k.clone(),
        Expr::Pre(k) => k.clone(),
        Expr::Int(v) => v.to_string(),
        Expr::Bool(b) => b.to_string(),
        Expr::Not(x) => format!("!({})", fmt_expr_as_pre(x)),
        Expr::If(c, a, b) => format!(
            "if {} {{ {} }} else {{ {} }}",
            fmt_expr_as_pre(c),
            fmt_expr_as_pre(a),
            fmt_expr_as_pre(b)
        ),
        Expr::Bin(op, a, b) => {
            let sym = match op {
                Binary::Add => "+",
                Binary::Sub => "-",
                Binary::Mul => "*",
                Binary::Eq => "==",
                Binary::Lt => "<",
                Binary::Le => "<=",
                Binary::Ge => ">=",
                Binary::Gt => ">",
                Binary::And => "&&",
                Binary::Or => "||",
                Binary::CheckedAdd => "checked_add",
                Binary::CheckedSub => "checked_sub",
                Binary::SaturatingAdd => "saturating_add",
                Binary::SaturatingSub => "saturating_sub",
            };
            format!("{} {sym} {}", fmt_expr_as_pre(a), fmt_expr_as_pre(b))
        }
    }
}

fn build_summaries(
    inv: &DomainInvariant,
    exit_label: &str,
    pre: &Map<String, GroundVal>,
    post: &Map<String, GroundVal>,
) -> (String, String) {
    let val_str = |e: &Expr, env: &Map<String, GroundVal>| {
        eval_model_expr(e, pre, env)
            .map(GroundVal::display)
            .unwrap_or_else(|| "?".into())
    };
    match inv {
        DomainInvariant::Conservation {
            expr_lhs, expr_rhs, ..
        } => {
            let pre_l = val_str(expr_lhs, pre);
            let pre_r = val_str(expr_rhs, pre);
            let post_l = val_str(expr_lhs, post);
            let post_r = val_str(expr_rhs, post);
            let lhs_txt = fmt_expr_as_pre(expr_lhs);
            (
                if pre_l == pre_r {
                    format!("pre: {lhs_txt} = {pre_l}")
                } else {
                    format!("pre: {lhs_txt} = {pre_l} (rhs = {pre_r})")
                },
                format!("post({exit_label}): {lhs_txt} = {post_l} != {post_r}"),
            )
        }
        DomainInvariant::Bounds { expr, min, max, .. } => {
            let pre_e = val_str(expr, pre);
            let pre_lo = val_str(min, pre);
            let pre_hi = val_str(max, pre);
            let post_e = val_str(expr, post);
            let post_lo = val_str(min, post);
            let post_hi = val_str(max, post);
            let e_txt = fmt_expr_as_pre(expr);
            let max_extra = match max {
                Expr::Var(k) | Expr::Pre(k) => format!(" ({k} = {post_hi})"),
                _ => String::new(),
            };
            (
                format!("pre: {pre_lo} <= {e_txt} <= {pre_hi} ({e_txt} = {pre_e})"),
                format!("post({exit_label}): {e_txt} = {post_e} violates {post_lo} <= {e_txt} <= {post_hi}{max_extra}"),
            )
        }
        DomainInvariant::Monotonic { expr, strict, .. } => {
            let op = if *strict { ">" } else { ">=" };
            let pre_e = val_str(expr, pre);
            let post_e = val_str(expr, post);
            let e_txt = fmt_expr_as_pre(expr);
            (
                format!("pre: {e_txt} = {pre_e}"),
                format!("post({exit_label}): {e_txt} = {post_e} violates {e_txt} {op} pre({e_txt}) ({pre_e})"),
            )
        }
        DomainInvariant::Predicate {
            pre: pre_pred, post: post_pred, ..
        } => {
            let pre_txt = match pre_pred {
                Some(p) => format!("pre: ({}) = {}", fmt_expr_as_pre(p), val_str(p, pre)),
                None => "pre: true".into(),
            };
            let post_txt = format!(
                "post({exit_label}): ({}) = {} (expected true)",
                fmt_expr(post_pred),
                val_str(post_pred, post)
            );
            (pre_txt, post_txt)
        }
    }
}

fn build_counterexample(
    s: &CriticalSectionIr,
    inv: &DomainInvariant,
    e: &Exit,
    path_bindings: &[(String, Expr)],
    model: &Map<String, String>,
) -> DomainCounterexample {
    let mut pre = Map::<String, GroundVal>::new();
    let mut pre_values = Map::<String, String>::new();
    for (k, v) in model {
        if let Some(gv) = parse_ground_val(v) {
            pre.insert(k.clone(), gv);
        }
        pre_values.insert(k.clone(), v.clone());
    }
    for (k, t) in &s.inputs {
        pre.entry(k.clone()).or_insert_with(|| {
            if matches!(t, ScalarTy::Bool) {
                GroundVal::Bool(false)
            } else {
                GroundVal::Int(0)
            }
        });
    }
    let mut cur = pre.clone();
    let mut post_values = Map::<String, String>::new();
    for (k, expr) in path_bindings {
        if let Some(gv) = eval_model_expr(expr, &pre, &cur) {
            cur.insert(k.clone(), gv);
        }
    }
    let mut final_env = cur.clone();
    for (k, expr) in &e.post {
        if let Some(gv) = eval_model_expr(expr, &pre, &cur) {
            final_env.insert(k.clone(), gv);
            post_values.insert(k.clone(), gv.display());
        }
    }
    for (k, gv) in &pre {
        post_values.entry(k.clone()).or_insert_with(|| {
            final_env.get(k).copied().unwrap_or(*gv).display()
        });
    }
    let exit_label = format!("{:?}", e.kind);
    let (pre_summary, post_summary) = build_summaries(inv, &exit_label, &pre, &final_env);
    DomainCounterexample {
        pre_values,
        post_values,
        pre_summary,
        post_summary,
        source_line: None,
    }
}

fn build_init_counterexample(
    init: &InitState,
    inv: &DomainInvariant,
    model: &Map<String, String>,
) -> DomainCounterexample {
    let mut env = Map::<String, GroundVal>::new();
    let mut vals = Map::<String, String>::new();
    for (k, v) in &init.values {
        if let Some(gv) = eval_ground(v, &init.values) {
            env.insert(k.clone(), gv);
            vals.insert(k.clone(), gv.display());
        }
    }
    for (k, v) in model {
        if let Some(gv) = parse_ground_val(v) {
            env.insert(k.clone(), gv);
        }
        vals.insert(k.clone(), v.clone());
    }
    let (_, post_summary) = build_summaries(inv, "Init", &env, &env);
    DomainCounterexample {
        pre_values: vals.clone(),
        post_values: vals,
        pre_summary: "pre: <construction>".into(),
        post_summary,
        source_line: None,
    }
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
        counterexample: None,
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
                r.counterexample = Some(build_init_counterexample(init, inv, &m));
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

    #[test]
    fn counterexample_summaries_cover_all_invariant_kinds() {
        let bin = |op, a, b| Expr::Bin(op, Box::new(a), Box::new(b));
        let pre = |k: &str| Expr::Pre(k.into());
        let var = |k: &str| Expr::Var(k.into());
        let empty = vec![];

        // 1. Conservation on UnwindExit
        let cons_sec = CriticalSectionIr {
            struct_names: vec!["Pair".into()],
            function: "transfer".into(),
            locks: vec!["m".into()],
            inputs: [("a", ScalarTy::U64), ("b", ScalarTy::U64), ("amt", ScalarTy::U64)]
                .into_iter()
                .map(|(k, t)| (k.into(), t))
                .collect(),
            complete: true,
            blocks: vec![],
        };
        let cons_inv = DomainInvariant::Conservation {
            id: "sum".into(),
            scope: Default::default(),
            expr_lhs: bin(Binary::Add, var("a"), var("b")),
            expr_rhs: bin(Binary::Add, pre("a"), pre("b")),
        };
        let cons_exit = Exit {
            kind: ExitKind::UnwindExit,
            span: None,
            post: Map::from([
                ("a".into(), bin(Binary::Sub, pre("a"), pre("amt"))),
                ("b".into(), pre("b")),
            ]),
        };
        let cons_model = Map::from([
            ("a".into(), "1".into()),
            ("b".into(), "18446744073709551614".into()),
            ("amt".into(), "1".into()),
        ]);
        let cx = build_counterexample(&cons_sec, &cons_inv, &cons_exit, &empty, &cons_model);
        assert_eq!(cx.pre_summary, "pre: a + b = 18446744073709551615");
        assert_eq!(
            cx.post_summary,
            "post(UnwindExit): a + b = 18446744073709551614 != 18446744073709551615"
        );
        assert_eq!(cx.post_values.get("a").map(String::as_str), Some("0"));

        // 2. Bounds
        let bnd_sec = CriticalSectionIr {
            struct_names: vec!["Pool".into()],
            function: "take".into(),
            locks: vec!["m".into()],
            inputs: [("active", ScalarTy::U64), ("cap", ScalarTy::U64)]
                .into_iter()
                .map(|(k, t)| (k.into(), t))
                .collect(),
            complete: true,
            blocks: vec![],
        };
        let bnd_inv = DomainInvariant::Bounds {
            id: "cap".into(),
            scope: Default::default(),
            expr: var("active"),
            min: Expr::Int(0),
            max: var("cap"),
        };
        let bnd_exit = Exit {
            kind: ExitKind::Normal,
            span: None,
            post: Map::from([("active".into(), bin(Binary::Add, pre("active"), Expr::Int(1)))]),
        };
        let bnd_model = Map::from([("active".into(), "5".into()), ("cap".into(), "5".into())]);
        let bcx = build_counterexample(&bnd_sec, &bnd_inv, &bnd_exit, &empty, &bnd_model);
        assert!(bcx.pre_summary.contains("0 <= active <= 5"), "{bcx:?}");
        assert!(
            bcx.post_summary.contains("active = 6 violates 0 <= active <= 5 (cap = 5)"),
            "{bcx:?}"
        );

        // 3. Monotonic
        let mon_sec = CriticalSectionIr {
            struct_names: vec![],
            function: "dec".into(),
            locks: vec!["m".into()],
            inputs: Map::from([("ver".into(), ScalarTy::U64)]),
            complete: true,
            blocks: vec![],
        };
        let mon_inv = DomainInvariant::Monotonic {
            id: "ver_inc".into(),
            scope: Default::default(),
            expr: var("ver"),
            strict: false,
        };
        let mon_exit = Exit {
            kind: ExitKind::Normal,
            span: None,
            post: Map::from([("ver".into(), bin(Binary::Sub, pre("ver"), Expr::Int(1)))]),
        };
        let mon_model = Map::from([("ver".into(), "5".into())]);
        let mcx = build_counterexample(&mon_sec, &mon_inv, &mon_exit, &empty, &mon_model);
        assert_eq!(mcx.pre_summary, "pre: ver = 5");
        assert_eq!(mcx.post_summary, "post(Normal): ver = 4 violates ver >= pre(ver) (5)");

        // 4. Predicate
        let pred_sec = CriticalSectionIr {
            struct_names: vec![],
            function: "debit".into(),
            locks: vec!["m".into()],
            inputs: Map::from([("balance".into(), ScalarTy::I64)]),
            complete: true,
            blocks: vec![],
        };
        let pred_inv = DomainInvariant::Predicate {
            id: "nonneg".into(),
            scope: Default::default(),
            pre: None,
            post: bin(Binary::Ge, var("balance"), Expr::Int(0)),
            check_err_exits: true,
        };
        let pred_exit = Exit {
            kind: ExitKind::Normal,
            span: None,
            post: Map::from([("balance".into(), Expr::Int(-3))]),
        };
        let pred_model = Map::from([("balance".into(), "2".into())]);
        let pcx = build_counterexample(&pred_sec, &pred_inv, &pred_exit, &empty, &pred_model);
        assert_eq!(pcx.pre_summary, "pre: true");
        assert_eq!(
            pcx.post_summary,
            "post(Normal): (balance >= 0) = false (expected true)"
        );
    }
}
