#![feature(rustc_private)]
extern crate rustc_abi;
extern crate rustc_ast;
extern crate rustc_driver;
extern crate rustc_hir;
extern crate rustc_interface;
extern crate rustc_middle;
extern crate rustc_span;

use rustc_driver::Compilation;
use rustc_middle::{mir::*, ty::TyCtxt};
use std::{env, process::Command};
use sync_ir::sync::SourceSpan;

mod api_entry;
mod const_eval;
mod containers;
mod effects;
mod lower;
mod points_to;
mod primitives;
mod protocol_lower;
mod section;

#[derive(Debug, Clone)]
struct CliConfig {
    out: String,
    codegen_map: Option<serde_json::Value>,
    entry_cfg: api_entry::EntryConfig,
}

fn parse_cli_flags(raw: &str) -> CliConfig {
    let flags = shellwords::split(&raw.replace('\\', "/")).unwrap();
    let find_opt = |k: &str| flags.windows(2).find(|w| w[0] == k).map(|w| w[1].clone());
    let codegen_map = find_opt("--codegen-map")
        .map(|p| serde_json::from_slice(&std::fs::read(&p).unwrap()).unwrap());
    let out = find_opt("--out").expect("missing required --out flag");
    let entry = find_opt("--entry");
    let lib_service = find_opt("--lib-service").or_else(|| {
        flags
            .iter()
            .any(|f| f == "--lib-service")
            .then(|| "auto".to_string())
    });
    CliConfig {
        out,
        codegen_map,
        entry_cfg: api_entry::EntryConfig { entry, lib_service },
    }
}

struct Extract(CliConfig);

fn span(tcx: TyCtxt<'_>, s: rustc_span::Span) -> SourceSpan {
    let m = tcx.sess.source_map();
    let s = s.source_callsite();
    let a = m.lookup_char_pos(s.lo());
    let b = m.lookup_char_pos(s.hi());
    SourceSpan {
        file: m
            .span_to_diagnostic_string(s)
            .rsplitn(5, ':')
            .last()
            .unwrap()
            .replace('\\', "/"),
        line: a.line as _,
        col: a.col.0 as u32 + 1,
        end_line: b.line as _,
        end_col: b.col.0 as u32 + 1,
    }
}

impl rustc_driver::Callbacks for Extract {
    fn after_analysis<'tcx>(
        &mut self,
        c: &rustc_interface::interface::Compiler,
        tcx: TyCtxt<'tcx>,
    ) -> Compilation {
        c.sess.dcx().abort_if_errors();
        let ir = lower::extract(tcx, self.0.codegen_map.as_ref(), &self.0.entry_cfg);
        let file = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&self.0.out)
            .expect(
                "MIR output already exists; select one primary target or use a fresh output path",
            );
        serde_json::to_writer_pretty(file, &ir).unwrap();
        Compilation::Continue
    }
}

fn is_crate_type_lib(args: &[String]) -> bool {
    args.windows(2)
        .any(|w| w[0] == "--crate-type" && (w[1] == "lib" || w[1] == "rlib"))
}

fn main() -> std::process::ExitCode {
    let mut args: Vec<_> = env::args().skip(1).collect();
    if args.is_empty() {
        std::process::exit(2)
    }
    let passthrough = env::var_os("CARGO_PRIMARY_PACKAGE").is_none()
        || !args.iter().any(|s| s == "--crate-name")
        || args
            .iter()
            .any(|a| a.starts_with("--print") || a == "build_script_build");
    if passthrough {
        std::process::exit(
            Command::new(&args[0])
                .args(&args[1..])
                .status()
                .unwrap()
                .code()
                .unwrap_or(2),
        )
    }
    let cfg = parse_cli_flags(&env::var("CONCVERIFY_MIR_FLAGS").unwrap());
    // When `--lib-service` is active on a crate containing both `lib.rs` and `main.rs`,
    // only extract the library target and pass through any binary target untouched.
    if cfg.entry_cfg.lib_service.is_some()
        && args.iter().any(|s| s == "--crate-type")
        && !is_crate_type_lib(&args)
    {
        std::process::exit(
            Command::new(&args[0])
                .args(&args[1..])
                .status()
                .unwrap()
                .code()
                .unwrap_or(2),
        )
    }
    args.push(format!("--sysroot={}", env!("SYSROOT")));
    args.push("-Zmir-opt-level=0".into());
    rustc_driver::catch_with_exit_code(|| {
        rustc_driver::compiler_entrypoint(&args, &mut Extract(cfg));
    })
}
