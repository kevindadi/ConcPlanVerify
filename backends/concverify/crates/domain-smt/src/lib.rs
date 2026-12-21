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
        let mut lines = text.lines();
        match lines.next().map(str::trim) {
            Some("unsat") => return Ok(None),
            Some("sat") => {
                let words = text
                    .split(|c: char| c == '(' || c == ')' || c.is_whitespace())
                    .filter(|s| !s.is_empty())
                    .collect::<Vec<_>>();
                let mut model = Map::new();
                for (key, var) in pre {
                    let i = words
                        .windows(2)
                        .position(|w| w[0] == "define-fun" && w[1] == var)
                        .ok_or("missing_model")?;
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
                return Ok(Some(model));
            }
            Some("timeout") => return Err("solver_timeout"),
            _ => return Err("solver_unknown"),
        }
    }
    Err("solver_unavailable")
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

/// For a finite predicate vector, compute the membership expressions before
/// and after each simultaneous update. Keep path guards on the original CFG.
#[derive(Serialize)]
pub struct PredicateTransition {
    pub block: usize,
    pub before: Vec<Expr>,
    pub after: Vec<Expr>,
}
pub fn abstract_exits(
    section: &CriticalSectionIr,
    predicates: &[Expr],
) -> Vec<PredicateTransition> {
    fn substitute(expr: &Expr, post: &Map<String, Expr>) -> Expr {
        let sub = |x| Box::new(substitute(x, post));
        match expr {
            Expr::Var(k) => post.get(k).cloned().unwrap_or_else(|| expr.clone()),
            Expr::Not(a) => Expr::Not(sub(a)),
            Expr::Bin(op, a, b) => Expr::Bin(op.clone(), sub(a), sub(b)),
            Expr::If(c, a, b) => Expr::If(sub(c), sub(a), sub(b)),
            _ => expr.clone(),
        }
    }
    section
        .blocks
        .iter()
        .enumerate()
        .filter_map(|(block, b)| {
            let Terminator::Exit(exit) = &b.next else {
                return None;
            };
            Some(PredicateTransition {
                block,
                before: predicates.to_vec(),
                after: predicates
                    .iter()
                    .map(|e| substitute(e, &exit.post))
                    .collect(),
            })
        })
        .collect()
}
#[cfg(test)]
mod tests {
    use super::*;
    fn transfer(bug: bool) {
        let sum = |op, a, b| Expr::Bin(op, Box::new(a), Box::new(b));
        let pre = |k: &str| Expr::Pre(k.into());
        let s = CriticalSectionIr {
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
}
