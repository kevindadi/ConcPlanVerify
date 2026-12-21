mod emit_anchor;
mod emit_domain;

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use sync_ir::ast::{BaseType, ComplexBaseType};
use sync_ir::expr::Lit;
use protocol_engine::sem::ids::ModuleId;
use protocol_engine::sem::program::SemProgram;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CodegenMode {
    Anchor,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HoleRange {
    #[serde(default)]
    pub file: String,
    pub start_line: usize,
    pub end_line: usize,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct FnHole {
    pub id: String,
    #[serde(default)]
    pub module: String,
    pub function: String,
    #[serde(default)]
    pub fqn: String,
    #[serde(default)]
    pub file: String,
    pub start_line: usize,
    pub end_line: usize,
    #[serde(default)]
    pub signature: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub protocol_steps: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub req: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct O3Obligation {
    pub id: String,
    pub anchor_id: String,
    #[serde(default)]
    pub module: String,
    pub function: String,
    pub sid: String,
    pub target_resource: String,
    pub target_field: String,
    pub expr: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub req: Vec<String>,
}



#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CodegenResource {
    pub fqn: String,
    pub field: String,
    pub kind: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Hole {
    pub id: String,
    #[serde(default)]
    pub module: String,
    pub function: String,
    pub sid: String,
    pub expected: String,
    #[serde(default)]
    pub file: String,
    #[serde(default)]
    pub line: usize,
    #[serde(default)]
    pub reads: Vec<String>,
    #[serde(default)]
    pub writes: Vec<String>,
    #[serde(default)]
    pub req: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TypeHole {
    pub id: String,
    pub type_name: String,
    pub module: String,
    pub file: String,
    pub line: usize,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub req: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TagRecord {
    pub sid: String,
    pub function: String,
    pub tags: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CodegenMap {
    #[serde(default = "default_mode_str")]
    pub mode: String,
    pub program: String,
    pub sids: BTreeMap<String, SidLocation>,
    pub holes: Vec<Hole>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub hole_ranges: BTreeMap<String, HoleRange>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub fn_holes: Vec<FnHole>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub fn_hole_ranges: BTreeMap<String, HoleRange>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub type_holes: Vec<TypeHole>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub type_hole_ranges: BTreeMap<String, HoleRange>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub o3_obligations: Vec<O3Obligation>,
    pub tags: Vec<TagRecord>,
    #[serde(default)]
    pub resources: Vec<CodegenResource>,
}

fn default_mode_str() -> String {
    "anchor".to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SidLocation {
    pub file: String,
    pub line: usize,
}

pub struct Generated {
    pub cargo_toml: String,
    pub main_rs: String,

    pub domain_rs: Option<String>,
    pub module_files: BTreeMap<String, String>,
    pub map: CodegenMap,
}


pub(crate) struct Gen<'a> {
    pub(crate) program: &'a SemProgram,
    pub(crate) lines: Vec<String>,
    pub(crate) current_file: String,
    pub(crate) holes: Vec<Hole>,
    pub(crate) type_holes: Vec<TypeHole>,
    pub(crate) hole_seq: usize,
    /// `(module, typedef_name)` -> Rust identifier in `crate::domain`.
    pub(crate) named_types: BTreeMap<(ModuleId, String), String>,
    /// Structural key of anonymous `Struct` -> Rust identifier in `crate::domain`.
    pub(crate) anon_structs: BTreeMap<String, (String, BTreeMap<String, BaseType>)>,
    pub(crate) domain_lines: Vec<String>,
}


pub(crate) fn sanitize(name: &str) -> String {
    name.chars()
        .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
        .collect()
}

pub(crate) fn rust_ty(bt: &BaseType) -> Result<String, String> {
    match bt {
        BaseType::Primitive(p) => match p.as_str() {
            "Bool" => Ok("bool".into()),
            "Int" => Ok("i64".into()),
            "Float" => Ok("f64".into()),
            "String" => Ok("String".into()),
            other => Err(format!("unsupported primitive type '{other}'")),
        },
        BaseType::Complex(c) => match c {
            ComplexBaseType::BoundedInt { .. } => Ok("i64".into()),
            ComplexBaseType::Enum(_) => Ok("String".into()),
            ComplexBaseType::Array(def) => {
                let elem = rust_ty(&def.elem)?;
                Ok(format!("[{elem}; {}]", def.len.max(0)))
            }
            ComplexBaseType::Struct(_) | ComplexBaseType::Hole { .. } => {
                Err("composite/hole type requires Gen context".into())
            }
        },
    }
}

pub(crate) fn default_expr(ty: &str) -> String {
    match ty {
        "bool" => "false".into(),
        "i64" => "0".into(),
        "f64" => "0.0".into(),
        "String" => "String::new()".into(),
        "()" => "()".into(),
        _ if ty.starts_with('[') && ty.ends_with(']') => {
            if let Some((elem_ty, _len)) = ty[1..ty.len() - 1].rsplit_once(';') {
                format!("std::array::from_fn(|_| {})", default_expr(elem_ty.trim()))
            } else {
                "Default::default()".into()
            }
        }
        _ => "Default::default()".into(),
    }
}

pub(crate) fn has_large_array(bt: &BaseType) -> bool {
    match bt {
        BaseType::Complex(ComplexBaseType::Array(def)) => def.len > 32 || has_large_array(&def.elem),
        BaseType::Complex(ComplexBaseType::Struct(fields)) => fields.values().any(has_large_array),
        _ => false,
    }
}

pub(crate) fn struct_key(fields: &BTreeMap<String, BaseType>) -> String {
    serde_json::to_string(fields).unwrap_or_default()
}

pub(crate) fn render_lit(l: &Lit) -> Result<String, String> {
    Ok(match l {
        Lit::Bool(b) => b.to_string(),
        Lit::Int(i) => i.to_string(),
        Lit::Float(f) => format!("{f:?}f64"),
        Lit::String(s) => format!("{s:?}.to_string()"),
        Lit::Enum(s) => format!("{s:?}.to_string()"),
    })
}


pub(crate) fn ty_contains_struct(bt: &BaseType) -> bool {
    match bt {
        BaseType::Complex(ComplexBaseType::Struct(_)) => true,
        BaseType::Complex(ComplexBaseType::Array(def)) => ty_contains_struct(&def.elem),
        _ => false,
    }
}

pub(crate) fn program_needs_domain(program: &SemProgram) -> bool {
    if !program.types().is_empty() {
        return true;
    }
    for r in program.resources() {
        if r.ty.as_ref().is_some_and(ty_contains_struct) {
            return true;
        }
    }
    for f in program.functions() {
        if f.slots.iter().any(|s| ty_contains_struct(&s.ty)) {
            return true;
        }
    }
    false
}

pub fn generate(program: &SemProgram) -> Result<Generated, String> {
    generate_with_mode(program, CodegenMode::Anchor)
}

pub fn generate_with_mode(program: &SemProgram, mode: CodegenMode) -> Result<Generated, String> {
    match mode {
        CodegenMode::Anchor => emit_anchor::generate_anchor(program),

    }
}

pub(crate) fn program_name(_program: &SemProgram) -> String {
    "generated".to_string()
}

pub fn write_project(out_dir: &std::path::Path, generated: &Generated) -> std::io::Result<()> {
    std::fs::create_dir_all(out_dir.join("src"))?;
    std::fs::write(out_dir.join("Cargo.toml"), &generated.cargo_toml)?;
    std::fs::write(out_dir.join("src/main.rs"), &generated.main_rs)?;
    if let Some(domain_rs) = &generated.domain_rs {
        std::fs::write(out_dir.join("src/domain.rs"), domain_rs)?;
    }
    for (rel_path, content) in &generated.module_files {
        let target = out_dir.join(rel_path);
        if let Some(parent) = target.parent() {
            std::fs::create_dir_all(parent)?;
        }
        std::fs::write(target, content)?;
    }
    let map = serde_json::to_string_pretty(&generated.map).unwrap_or_default();
    std::fs::write(out_dir.join("codegen.json"), map + "\n")?;
    Ok(())
}

