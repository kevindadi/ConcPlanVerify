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
pub struct SyncIR {
    pub schema: Schema,
    pub program: Program,
    pub sections: Vec<CriticalSectionIr>,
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
#[derive(Debug, Clone, Serialize, Deserialize)]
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
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum Expr {
    Int(#[serde(deserialize_with = "integer")] i128),
    Bool(bool),
    Pre(String),
    Var(String),
    Not(Box<Expr>),
    Bin(Binary, Box<Expr>, Box<Expr>),
    If(Box<Expr>, Box<Expr>, Box<Expr>),
}
#[derive(Debug, Clone, Serialize, Deserialize)]
pub enum ExitKind {
    Normal,
    EarlyReturnErr,
    DropExit,
    UnwindExit,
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
        expr_lhs: Expr,
        expr_rhs: Expr,
    },
    Bounds {
        id: String,
        expr: Expr,
        min: Expr,
        max: Expr,
    },
    Monotonic {
        id: String,
        expr: Expr,
        strict: bool,
    },
    Predicate {
        id: String,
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
