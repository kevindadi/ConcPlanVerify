//! Exact affine reasoning for a single, unconditional simultaneous update.
//! Any overflow in the prover itself gives up the fast path.
use super::*;
type Linear = Map<Option<String>, i128>;
fn form(e: &Expr, s: &CriticalSectionIr, post: Option<&Map<String, Expr>>) -> Option<Linear> {
    let mut out = Linear::new();
    match e {
        Expr::Int(c) => {
            out.insert(None, *c);
        }
        Expr::Var(k) | Expr::Pre(k) => {
            if matches!(e, Expr::Var(_))
                && let Some(update) = post.and_then(|m| m.get(k))
            {
                return form(update, s, None);
            }
            if matches!(s.inputs.get(k)?, ScalarTy::Bool) {
                return None;
            }
            out.insert(Some(k.clone()), 1);
        }
        Expr::Bin(op @ (Binary::Add | Binary::Sub), a, b) => {
            out = form(a, s, post)?;
            for (key, c) in form(b, s, post)? {
                let v = out.entry(key).or_default();
                *v = if matches!(op, Binary::Add) {
                    v.checked_add(c)?
                } else {
                    v.checked_sub(c)?
                };
            }
        }
        _ => return None,
    }
    out.retain(|_, v| *v != 0);
    Some(out)
}
pub(super) fn check(s: &CriticalSectionIr, inv: &DomainInvariant, e: &Exit) -> Option<Option<Env>> {
    if s.blocks.len() != 1 || !s.blocks[0].bindings.is_empty() {
        return None;
    }
    let DomainInvariant::Conservation {
        expr_lhs: l,
        expr_rhs: r,
        ..
    } = inv
    else {
        return None;
    };
    let a = form(l, s, Some(&e.post))?;
    let b = form(r, s, Some(&e.post))?;
    if a == b {
        return Some(None);
    }
    if form(l, s, None)? != form(r, s, None)? {
        return None;
    }
    let mut values = Map::new();
    for (k, t) in &s.inputs {
        values.insert(
            k.clone(),
            if matches!(t, ScalarTy::Bool) {
                "false"
            } else {
                "0"
            }
            .to_string(),
        );
    }
    if a.get(&None) == b.get(&None) {
        let k = s
            .inputs
            .keys()
            .find(|k| a.get(&Some((*k).clone())) != b.get(&Some((*k).clone())))?;
        values.insert(k.clone(), "1".into());
    }
    Some(Some(values))
}
