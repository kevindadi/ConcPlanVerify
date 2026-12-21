#![feature(rustc_private)]
extern crate rustc_driver;
extern crate rustc_hir;
extern crate rustc_interface;
extern crate rustc_middle;
extern crate rustc_span;

use rustc_driver::Compilation;
use rustc_middle::{mir::*, ty::TyCtxt};
use std::{env, process::Command};
use sync_ir::sync::SourceSpan;

mod lower;
mod points_to;
mod primitives;
mod section;
struct Extract(String, Option<serde_json::Value>);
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
            .into(),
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
        let ir = lower::extract(tcx, self.1.as_ref());
        // Reject ambiguous multi-target Cargo invocations instead of overwriting
        // an earlier target with whichever invocation finishes last.
        let file = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&self.0)
            .expect(
                "MIR output already exists; select one primary target or use a fresh output path",
            );
        serde_json::to_writer_pretty(file, &ir).unwrap();
        Compilation::Continue
    }
}
fn main() -> std::process::ExitCode {
    let mut args: Vec<_> = env::args().skip(1).collect();
    if args.is_empty() {
        std::process::exit(2)
    }
    if env::var_os("CARGO_PRIMARY_PACKAGE").is_none()
        || !args.iter().any(|s| s == "--crate-name")
        || args
            .iter()
            .any(|a| a.starts_with("--print") || a == "build_script_build")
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
    let flags =
        shellwords::split(&env::var("CONCVERIFY_MIR_FLAGS").unwrap().replace('\\', "/")).unwrap();
    let map = flags
        .windows(2)
        .find(|w| w[0] == "--codegen-map")
        .map(|w| serde_json::from_slice(&std::fs::read(&w[1]).unwrap()).unwrap());
    let out = flags.windows(2).find(|w| w[0] == "--out").unwrap()[1].clone();
    args.push(format!("--sysroot={}", env!("SYSROOT")));
    args.push("-Zmir-opt-level=0".into());
    rustc_driver::catch_with_exit_code(|| {
        rustc_driver::compiler_entrypoint(&args, &mut Extract(out, map));
    })
}
