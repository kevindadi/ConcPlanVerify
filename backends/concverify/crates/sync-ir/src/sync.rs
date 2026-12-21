use crate::ast::Program;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

fn enabled() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum Schema {
    #[serde(rename = "concverify-sync-ir/1")]
    V1,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct InitState {
    #[serde(default)]
    pub struct_names: Vec<String>,
    pub function: String,
    pub lock: String,
    pub values: BTreeMap<String, Expr>,
    pub complete: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub span: Option<SourceSpan>,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SyncIR {
    pub schema: Schema,
    pub program: Program,
    pub sections: Vec<CriticalSectionIr>,
    #[serde(default)]
    pub initializations: Vec<InitState>,
    pub facts: MirFacts,
    pub locations: BTreeMap<String, SourceSpan>,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SourceSpan {
    pub file: String,
    pub line: u32,
    pub col: u32,
    pub end_line: u32,
    pub end_col: u32,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum ScalarTy {
    Bool,
    I8,
    I16,
    I32,
    I64,
    I128,
    Isize,
    U8,
    U16,
    U32,
    U64,
    U128,
    Usize,
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum Binary {
    Add,
    Sub,
    Mul,
    Eq,
    Lt,
    Le,
    Ge,
    Gt,
    And,
    Or,
    CheckedAdd,
    CheckedSub,
    SaturatingAdd,
    SaturatingSub,
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum Expr {
    Int(#[serde(deserialize_with = "integer")] i128),
    Bool(bool),
    Pre(String),
    Var(String),
    Not(Box<Expr>),
    Bin(Binary, Box<Expr>, Box<Expr>),
    If(Box<Expr>, Box<Expr>, Box<Expr>),
}
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum ExitKind {
    Normal,
    EarlyReturnErr,
    DropExit,
    UnwindExit,
    Init,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Exit {
    pub kind: ExitKind,
    pub span: Option<SourceSpan>,
    pub post: BTreeMap<String, Expr>,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Block {
    pub bindings: Vec<(String, Expr)>,
    pub next: Terminator,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum Terminator {
    Goto(u32),
    Branch(Expr, u32, u32),
    Exit(Exit),
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CriticalSectionIr {
    #[serde(default)]
    pub struct_names: Vec<String>,
    pub function: String,
    pub locks: Vec<String>,
    pub inputs: BTreeMap<String, ScalarTy>,
    pub blocks: Vec<Block>,
    pub complete: bool,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum DomainInvariant {
    Conservation {
        id: String,
        #[serde(default)]
        scope: InvariantScope,
        expr_lhs: Expr,
        expr_rhs: Expr,
    },
    Bounds {
        id: String,
        #[serde(default)]
        scope: InvariantScope,
        expr: Expr,
        min: Expr,
        max: Expr,
    },
    Monotonic {
        id: String,
        #[serde(default)]
        scope: InvariantScope,
        expr: Expr,
        strict: bool,
    },
    Predicate {
        id: String,
        #[serde(default)]
        scope: InvariantScope,
        pre: Option<Expr>,
        post: Expr,
        #[serde(default = "enabled")]
        check_err_exits: bool,
    },
}
#[derive(Default, Debug, Clone, Serialize, Deserialize)]
pub struct MirFacts {
    pub effects: BTreeMap<String, Effects>,
    pub o1_purity: Vec<Purity>,
    pub o3_data_guards: Vec<Access>,
    pub lock_across_await: Vec<Suspension>,
    pub toctou_splits: Vec<Split>,
    pub soundness_boundary: SoundnessBoundary,
}
#[derive(Default, Debug, Clone, Serialize, Deserialize)]
pub struct Effects {
    pub sync_effects: BTreeSet<String>,
    pub shared_reads: BTreeSet<String>,
    pub shared_writes: BTreeSet<String>,
    pub has_unsafe: bool,
    pub may_panic: bool,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Purity {
    pub hole_id: String,
    pub pure: bool,
    pub chain: Vec<String>,
    pub span: SourceSpan,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum AccessKind {
    Read,
    Write,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Access {
    pub field: String,
    pub access_kind: AccessKind,
    pub required_lock: Option<String>,
    pub definitely_held_locks: BTreeSet<String>,
    pub span: SourceSpan,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Suspension {
    pub fn_name: String,
    pub yield_span: SourceSpan,
    pub held_guard_type: String,
    pub resource: String,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Split {
    pub fn_name: String,
    pub resource: String,
    pub read_span: SourceSpan,
    pub drop_span: SourceSpan,
    pub reacquire_span: SourceSpan,
    pub write_span: SourceSpan,
    pub carried_var: String,
}
#[derive(Default, Debug, Clone, Serialize, Deserialize)]
pub struct SoundnessBoundary {
    pub unsafe_free: bool,
    pub alias_complete: bool,
    pub color_complete: bool,
    pub unmodeled_ops: Vec<UnmodeledOp>,
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UnmodeledOp {
    pub reason: String,
    pub span: Option<SourceSpan>,
}
impl SoundnessBoundary {
    pub fn complete(&self) -> bool {
        self.unsafe_free
            && self.alias_complete
            && self.color_complete
            && self.unmodeled_ops.is_empty()
    }
}

// Internally tagged invariants buffer their payload via serde Content,
// whose integer visitor cannot directly deserialize an i128.
fn integer<'de, D: serde::Deserializer<'de>>(d: D) -> Result<i128, D::Error> {
    struct Integer;
    impl<'de> serde::de::Visitor<'de> for Integer {
        type Value = i128;
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("a signed integer or decimal string")
        }
        fn visit_i64<E: serde::de::Error>(self, v: i64) -> Result<i128, E> {
            Ok(v.into())
        }
        fn visit_u64<E: serde::de::Error>(self, v: u64) -> Result<i128, E> {
            Ok(v.into())
        }
        fn visit_i128<E: serde::de::Error>(self, v: i128) -> Result<i128, E> {
            Ok(v)
        }
        fn visit_str<E: serde::de::Error>(self, v: &str) -> Result<i128, E> {
            v.parse().map_err(E::custom)
        }
    }
    d.deserialize_any(Integer)
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct InvariantScope {
    pub functions: Vec<String>,
    pub locks: Vec<String>,
    pub structs: Vec<String>,
}
impl DomainInvariant {
    pub fn id(&self) -> &str {
        match self {
            DomainInvariant::Conservation { id, .. }
            | DomainInvariant::Bounds { id, .. }
            | DomainInvariant::Monotonic { id, .. }
            | DomainInvariant::Predicate { id, .. } => id,
        }
    }

    pub fn scope(&self) -> &InvariantScope {
        match self {
            DomainInvariant::Conservation { scope, .. }
            | DomainInvariant::Bounds { scope, .. }
            | DomainInvariant::Monotonic { scope, .. }
            | DomainInvariant::Predicate { scope, .. } => scope,
        }
    }

    pub fn has_init_obligation(&self) -> bool {
        fn has_pre(e: &Expr) -> bool {
            match e {
                Expr::Pre(_) => true,
                Expr::Not(a) => has_pre(a),
                Expr::Bin(_, a, b) => has_pre(a) || has_pre(b),
                Expr::If(c, a, b) => has_pre(c) || has_pre(a) || has_pre(b),
                _ => false,
            }
        }
        match self {
            DomainInvariant::Monotonic { .. } => false,
            DomainInvariant::Conservation {
                expr_lhs, expr_rhs, ..
            } => !has_pre(expr_lhs) && !has_pre(expr_rhs),
            DomainInvariant::Bounds { expr, min, max, .. } => {
                !has_pre(expr) && !has_pre(min) && !has_pre(max)
            }
            DomainInvariant::Predicate { pre, post, .. } => pre.is_none() && !has_pre(post),
        }
    }

    pub fn matches_init(&self, init: &InitState) -> bool {
        use DomainInvariant::*;
        let (scope, exprs): (&InvariantScope, Vec<&Expr>) = match self {
            Conservation {
                scope,
                expr_lhs,
                expr_rhs,
                ..
            } => (scope, vec![expr_lhs, expr_rhs]),
            Bounds {
                scope,
                expr,
                min,
                max,
                ..
            } => (scope, vec![expr, min, max]),
            Monotonic { scope, expr, .. } => (scope, vec![expr]),
            Predicate { scope, post, .. } => (scope, vec![post]),
        };
        if scope.locks.is_empty() && scope.structs.is_empty() {
            fn collect_vars<'a>(e: &'a Expr, out: &mut BTreeSet<&'a str>) {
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
            let mut vars = BTreeSet::new();
            for e in &exprs {
                collect_vars(e, &mut vars);
            }
            if vars.is_empty() {
                return true;
            }
            if init.complete {
                return vars.iter().all(|k| init.values.contains_key(*k));
            }
            return vars
                .iter()
                .any(|k| init.values.contains_key(*k) || init.lock == *k);
        }
        (scope.locks.is_empty() || scope.locks.contains(&init.lock))
            && (scope.structs.is_empty()
                || scope.structs.iter().any(|k| init.struct_names.contains(k)))
    }

    pub fn matches(&self, s: &CriticalSectionIr) -> bool {
        use DomainInvariant::*;
        let (scope, exprs) = match self {
            Conservation {
                scope,
                expr_lhs,
                expr_rhs,
                ..
            } => (scope, vec![expr_lhs, expr_rhs]),
            Bounds {
                scope,
                expr,
                min,
                max,
                ..
            } => (scope, vec![expr, min, max]),
            Monotonic { scope, expr, .. } => (scope, vec![expr]),
            Predicate {
                scope, pre, post, ..
            } => (scope, pre.iter().chain([post]).collect()),
        };
        if scope.functions.is_empty() && scope.locks.is_empty() && scope.structs.is_empty() {
            fn covered(e: &Expr, s: &CriticalSectionIr) -> bool {
                match e {
                    Expr::Pre(k) | Expr::Var(k) => s.inputs.contains_key(k),
                    Expr::Not(a) => covered(a, s),
                    Expr::Bin(_, a, b) => covered(a, s) && covered(b, s),
                    Expr::If(a, b, c) => covered(a, s) && covered(b, s) && covered(c, s),
                    _ => true,
                }
            }
            return exprs.iter().all(|x| covered(x, s));
        }
        (scope.functions.is_empty() || scope.functions.contains(&s.function))
            && (scope.locks.is_empty() || scope.locks.iter().any(|l| s.locks.contains(l)))
            && (scope.structs.is_empty()
                || scope.structs.iter().any(|k| s.struct_names.contains(k)))
    }
}
