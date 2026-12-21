//! Verification contract: properties, preserved behaviour, assumptions, and
//! the allowed patch scope. A contract is built from data and is never
//! modified by a candidate patch.

use serde::{Deserialize, Serialize};
use petri_core::analysis::obligations::BugKind;
use petri_core::analysis::temporal::{
    explain_ctl, explain_ltl,
};



use super::spec::*;

impl ContractSpec {
    pub fn explain(&self) -> ContractExplanation {
        let properties = self
            .properties
            .iter()
            .map(|p| match p {
                PropertySpec::Safety { id, invariant, req } => PropertyExplanation {
                    id: id.clone(),
                    kind: "safety".to_string(),
                    req: req.clone(),
                    non_vacuous: false,
                    explanation: format!("In every reachable state, {}.", invariant.explain()),
                },
                PropertySpec::DeadlockFree { id, req } => PropertyExplanation {
                    id: id.clone(),
                    kind: "deadlock_free".to_string(),
                    req: req.clone(),
                    non_vacuous: false,
                    explanation: "No reachable state is a global deadlock.".to_string(),
                },
                PropertySpec::Reachability { id, goal, req } => PropertyExplanation {
                    id: id.clone(),
                    kind: "reachability".to_string(),
                    req: req.clone(),
                    non_vacuous: false,
                    explanation: format!("There exists a reachable state where {}.", goal.explain()),
                },
                PropertySpec::AlwaysReachable { id, goal, req } => PropertyExplanation {
                    id: id.clone(),
                    kind: "always_reachable".to_string(),
                    req: req.clone(),
                    non_vacuous: false,
                    explanation: format!(
                        "From every reachable state, it remains possible to reach a state where {}.",
                        goal.explain()
                    ),
                },
                PropertySpec::Unreachable { id, bad, req } => PropertyExplanation {
                    id: id.clone(),
                    kind: "unreachable".to_string(),
                    req: req.clone(),
                    non_vacuous: false,
                    explanation: format!("No reachable state satisfies {}.", bad.explain()),
                },
                PropertySpec::Ctl {
                    id,
                    formula,
                    non_vacuous,
                    req,
                } => PropertyExplanation {
                    id: id.clone(),
                    kind: "ctl".to_string(),
                    req: req.clone(),
                    non_vacuous: *non_vacuous,
                    explanation: explain_ctl(formula, PredicateSpec::explain),
                },
                PropertySpec::Ltl {
                    id,
                    formula,
                    fairness,
                    non_vacuous,
                    req,
                } => PropertyExplanation {
                    id: id.clone(),
                    kind: "ltl".to_string(),
                    req: req.clone(),
                    non_vacuous: *non_vacuous,
                    explanation: explain_ltl(formula, fairness, PredicateSpec::explain),
                },
                PropertySpec::Pattern {
                    id,
                    pattern,
                    non_vacuous,
                    req,
                } => PropertyExplanation {
                    id: id.clone(),
                    kind: "pattern".to_string(),
                    req: req.clone(),
                    non_vacuous: *non_vacuous,
                    explanation: pattern.explain(),
                },
                PropertySpec::Health { id, checks, req } => {
                    let active = if checks.is_empty() {
                        BugKind::default_suite()
                    } else {
                        checks.clone()
                    };
                    let names: Vec<&str> = active.iter().map(|b| b.label()).collect();
                    PropertyExplanation {
                        id: id.clone(),
                        kind: "health".to_string(),
                        req: req.clone(),
                        non_vacuous: false,
                        explanation: format!(
                            "Verify concurrency health obligations: [{}].",
                            names.join(", ")
                        ),
                    }
                }
                PropertySpec::BeforeCompletion {
                    id,
                    witness,
                    completion,
                    function,
                    scope,
                    req,
                } => {
                    let comp_desc = match (completion, function) {
                        (Some(c), _) => c.explain(),
                        (None, Some(f)) => format!("function '{f}' has completed"),
                        (None, None) => "completion".to_string(),
                    };
                    let scope_desc = match scope {
                        crate::contract::BeforeCompletionScope::Execution => "execution",
                        crate::contract::BeforeCompletionScope::PerInvocation => "invocation",
                    };
                    PropertyExplanation {
                        id: id.clone(),
                        kind: "before_completion".to_string(),
                        req: req.clone(),
                        non_vacuous: true,
                        explanation: format!(
                            "Every {scope_desc} reaching {comp_desc} must witness {} beforehand.",
                            witness.explain()
                        ),
                    }
                }
                PropertySpec::ActionSequence {
                    id,
                    steps,
                    mode: _,
                    completion,
                    req,
                } => {
                    let step_str: Vec<String> = steps
                        .iter()
                        .map(|s| {
                            format!(
                                "{}({}{})",
                                s.op,
                                s.function.as_deref().unwrap_or("*"),
                                s.resource
                                    .as_ref()
                                    .map(|r| format!(", {r}"))
                                    .unwrap_or_default()
                            )
                        })
                        .collect();
                    let comp_str = completion
                        .as_ref()
                        .map(|c| format!(" before {}", c.explain()))
                        .unwrap_or_default();
                    PropertyExplanation {
                        id: id.clone(),
                        kind: "action_sequence".to_string(),
                        req: req.clone(),
                        non_vacuous: true,
                        explanation: format!(
                            "Action sequence [{}] executes in order{comp_str}.",
                            step_str.join(" -> ")
                        ),
                    }
                }
                PropertySpec::ChannelDelivery {
                    id,
                    channel,
                    sender,
                    receiver,
                    expected_value,
                    completion,
                    req,
                } => {
                    let sdesc = sender.as_deref().unwrap_or("*");
                    let vdesc = expected_value
                        .as_ref()
                        .map(|v| format!(" with value {v}"))
                        .unwrap_or_default();
                    let comp_str = completion
                        .as_ref()
                        .map(|c| format!(" before {}", c.explain()))
                        .unwrap_or_default();
                    PropertyExplanation {
                        id: id.clone(),
                        kind: "channel_delivery".to_string(),
                        req: req.clone(),
                        non_vacuous: true,
                        explanation: format!(
                            "Receiver '{receiver}' receives a message on '{channel}' sent by '{sdesc}'{vdesc}{comp_str}."
                        ),
                    }
                }
            })
            .collect();

        let preserved = self
            .preserved
            .iter()
            .map(|p| match p {
                PreservedSpec::Reachable {
                    id,
                    description,
                    goal,
                    req,
                } => PreservedExplanation {
                    id: id.clone(),
                    description: description.clone(),
                    req: req.clone(),
                    explanation: format!(
                        "Behavior '{}' must remain reachable ({}).",
                        description,
                        goal.explain()
                    ),
                },
                PreservedSpec::Always {
                    id,
                    description,
                    invariant,
                    req,
                } => PreservedExplanation {
                    id: id.clone(),
                    description: description.clone(),
                    req: req.clone(),
                    explanation: format!(
                        "Invariant '{}' must always hold ({}).",
                        description,
                        invariant.explain()
                    ),
                },
            })
            .collect();

        let domain_invariants = self
            .domain_invariants
            .iter()
            .map(explain_domain_invariant)
            .collect();

        ContractExplanation {
            schema: CONTRACT_EXPLANATION_SCHEMA.to_string(),
            name: self.name.clone(),
            properties,
            preserved,
            domain_invariants,
        }
    }
}

fn explain_domain_expr(e: &sync_ir::sync::Expr) -> String {
    use sync_ir::sync::{Binary, Expr};
    match e {
        Expr::Int(v) => v.to_string(),
        Expr::Bool(b) => b.to_string(),
        Expr::Var(k) => k.clone(),
        Expr::Pre(k) => format!("pre({k})"),
        Expr::Not(x) => format!("not ({})", explain_domain_expr(x)),
        Expr::If(c, a, b) => format!(
            "(if {} then {} else {})",
            explain_domain_expr(c),
            explain_domain_expr(a),
            explain_domain_expr(b)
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
                Binary::And => "and",
                Binary::Or => "or",
                Binary::CheckedAdd => "checked_add",
                Binary::CheckedSub => "checked_sub",
                Binary::SaturatingAdd => "saturating_add",
                Binary::SaturatingSub => "saturating_sub",
            };
            format!(
                "({} {sym} {})",
                explain_domain_expr(a),
                explain_domain_expr(b)
            )
        }
    }
}

fn explain_invariant_scope(scope: &sync_ir::sync::InvariantScope) -> String {
    let mut parts = Vec::new();
    if !scope.structs.is_empty() {
        parts.push(format!("structs [{}]", scope.structs.join(", ")));
    }
    if !scope.locks.is_empty() {
        parts.push(format!("locks [{}]", scope.locks.join(", ")));
    }
    if !scope.functions.is_empty() {
        parts.push(format!("functions [{}]", scope.functions.join(", ")));
    }
    if parts.is_empty() {
        String::new()
    } else {
        format!(" (scope: {})", parts.join("; "))
    }
}

fn explain_domain_invariant(inv: &sync_ir::sync::DomainInvariant) -> DomainInvariantExplanation {
    use sync_ir::sync::DomainInvariant;
    match inv {
        DomainInvariant::Conservation {
            id,
            scope,
            expr_lhs,
            expr_rhs,
        } => DomainInvariantExplanation {
            id: id.clone(),
            kind: "conservation".to_string(),
            explanation: format!(
                "Conservation: {} == {}{}.",
                explain_domain_expr(expr_lhs),
                explain_domain_expr(expr_rhs),
                explain_invariant_scope(scope)
            ),
        },
        DomainInvariant::Bounds {
            id,
            scope,
            expr,
            min,
            max,
        } => DomainInvariantExplanation {
            id: id.clone(),
            kind: "bounds".to_string(),
            explanation: format!(
                "Bounds: {} <= {} <= {}{}.",
                explain_domain_expr(min),
                explain_domain_expr(expr),
                explain_domain_expr(max),
                explain_invariant_scope(scope)
            ),
        },
        DomainInvariant::Monotonic {
            id,
            scope,
            expr,
            strict,
        } => {
            let cmp = if *strict { ">" } else { ">=" };
            let rendered = explain_domain_expr(expr);
            DomainInvariantExplanation {
                id: id.clone(),
                kind: "monotonic".to_string(),
                explanation: format!(
                    "Monotonic: {rendered} {cmp} pre({rendered}){}.",
                    explain_invariant_scope(scope)
                ),
            }
        }
        DomainInvariant::Predicate {
            id,
            scope,
            pre,
            post,
            check_err_exits,
        } => {
            let body = match pre {
                Some(p) => format!(
                    "if {}, then {}",
                    explain_domain_expr(p),
                    explain_domain_expr(post)
                ),
                None => explain_domain_expr(post),
            };
            DomainInvariantExplanation {
                id: id.clone(),
                kind: "predicate".to_string(),
                explanation: format!(
                    "Predicate: {body} (check_err_exits: {}){}.",
                    check_err_exits,
                    explain_invariant_scope(scope)
                ),
            }
        }
    }
}


#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PropertyExplanation {
    pub id: String,
    pub kind: String,
    pub req: Vec<String>,
    pub non_vacuous: bool,
    pub explanation: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PreservedExplanation {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    pub description: String,
    pub req: Vec<String>,
    pub explanation: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DomainInvariantExplanation {
    pub id: String,
    pub kind: String,
    pub explanation: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ContractExplanation {
    pub schema: String,
    pub name: String,
    pub properties: Vec<PropertyExplanation>,
    pub preserved: Vec<PreservedExplanation>,
    #[serde(default)]
    pub domain_invariants: Vec<DomainInvariantExplanation>,
}


impl PredicateSpec {
    pub fn explain(&self) -> String {
        match self {
            PredicateSpec::True => "true".to_string(),
            PredicateSpec::False => "false".to_string(),
            PredicateSpec::VarEq { resource, value } => format!("{resource} == {value}"),
            PredicateSpec::VarCmp {
                resource,
                op,
                value,
            } => format!("{resource} {op} {value}"),
            PredicateSpec::FunctionCompleted { function } => {
                format!("function '{function}' has completed")
            }
            PredicateSpec::FunctionCompletedAtLeast { function, n } => {
                format!("function '{function}' has completed at least {n} time(s)")
            }
            PredicateSpec::ScopeCompleted { function, sid } => {
                format!("scope at '{function}::{sid}' has completed")
            }
            PredicateSpec::StatementReached { function, sid } => {
                format!("statement '{function}::{sid}' is reached")
            }
            PredicateSpec::MilestoneReached { milestone } => {
                format!("milestone '{milestone}' has been reached")
            }
            PredicateSpec::MutexFree { resource } => format!("lock '{resource}' is free"),
            PredicateSpec::MutexHeld { resource } => format!("lock '{resource}' is held"),
            PredicateSpec::HoldsAll {
                function,
                resources,
            } => format!(
                "a thread in '{function}' holds all of [{}]",
                resources.join(", ")
            ),
            PredicateSpec::MutexExclusive { resource } => {
                format!("lock '{resource}' maintains mutual exclusion")
            }
            PredicateSpec::NeverHoldsAll {
                function,
                resources,
            } => format!(
                "no thread in '{function}' simultaneously holds all of [{}]",
                resources.join(", ")
            ),
            PredicateSpec::ChannelEmpty { resource } => format!("channel '{resource}' is empty"),
            PredicateSpec::ChannelAtLeast { resource, len } => {
                format!("channel '{resource}' has at least {len} buffered item(s)")
            }
            PredicateSpec::Not { predicate } => format!("not ({})", predicate.explain()),
            PredicateSpec::And { predicates } => {
                if predicates.is_empty() {
                    "true".to_string()
                } else {
                    let parts: Vec<String> = predicates.iter().map(PredicateSpec::explain).collect();
                    format!("({})", parts.join(" and "))
                }
            }
            PredicateSpec::Or { predicates } => {
                if predicates.is_empty() {
                    "false".to_string()
                } else {
                    let parts: Vec<String> = predicates.iter().map(PredicateSpec::explain).collect();
                    format!("({})", parts.join(" or "))
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn explain_renders_all_domain_invariant_variants() {
        let doc = json!({
            "name": "all-domain",
            "domain_invariants": [
                {
                    "kind": "conservation",
                    "id": "sum_cons",
                    "scope": {"structs": ["Pair"], "functions": ["transfer"]},
                    "expr_lhs": {"Bin": ["Add", {"Var": "a"}, {"Var": "b"}]},
                    "expr_rhs": {"Bin": ["Add", {"Pre": "a"}, {"Pre": "b"}]}
                },
                {
                    "kind": "bounds",
                    "id": "pool_bounds",
                    "scope": {"locks": ["pool_lock"]},
                    "expr": {"Var": "active"},
                    "min": {"Int": 0},
                    "max": {"Var": "cap"}
                },
                {
                    "kind": "monotonic",
                    "id": "seq_mono",
                    "expr": {"Var": "seq"},
                    "strict": true
                },
                {
                    "kind": "predicate",
                    "id": "guard_pred",
                    "scope": {"structs": ["State"]},
                    "pre": {"Bin": ["Ge", {"Var": "x"}, {"Int": 0}]},
                    "post": {"Bin": ["Ge", {"Var": "x"}, {"Int": 0}]},
                    "check_err_exits": false
                }
            ]
        });
        let spec: ContractSpec = serde_json::from_value(doc).unwrap();
        let exp = spec.explain();
        assert_eq!(exp.domain_invariants.len(), 4);

        let cons = &exp.domain_invariants[0];
        assert_eq!(cons.id, "sum_cons");
        assert_eq!(cons.kind, "conservation");
        assert!(cons.explanation.contains("(a + b) == (pre(a) + pre(b))"), "{}", cons.explanation);
        assert!(cons.explanation.contains("structs [Pair]"), "{}", cons.explanation);
        assert!(cons.explanation.contains("functions [transfer]"), "{}", cons.explanation);

        let bnd = &exp.domain_invariants[1];
        assert_eq!(bnd.id, "pool_bounds");
        assert_eq!(bnd.kind, "bounds");
        assert!(bnd.explanation.contains("0 <= active <= cap"), "{}", bnd.explanation);
        assert!(bnd.explanation.contains("locks [pool_lock]"), "{}", bnd.explanation);

        let mono = &exp.domain_invariants[2];
        assert_eq!(mono.id, "seq_mono");
        assert_eq!(mono.kind, "monotonic");
        assert!(mono.explanation.contains("seq > pre(seq)"), "{}", mono.explanation);

        let pred = &exp.domain_invariants[3];
        assert_eq!(pred.id, "guard_pred");
        assert_eq!(pred.kind, "predicate");
        assert!(pred.explanation.contains("check_err_exits: false"), "{}", pred.explanation);
        assert!(pred.explanation.contains("structs [State]"), "{}", pred.explanation);
    }
}
