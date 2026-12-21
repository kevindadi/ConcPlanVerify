#!/usr/bin/env python3
"""Developer environment bootstrapper for ConcPlanVerify.

Builds the unified Rust formal-verification workspace under ``backends/concverify/``
(``concverify`` on ``stable`` + optional ``concverify-mir`` on ``nightly-2026-11-25``),
installs the zero-dependency Python package in editable mode, and runs a
toolchain + MCP health check.

Usage:
    python scripts/setup_dev.py
    python scripts/setup_dev.py --check-only
    python scripts/setup_dev.py --skip-mir
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CONCVERIFY_DIR = REPO_ROOT / "backends" / "concverify"
MIR_TOOLCHAIN = "nightly-2026-11-25"


def _banner(msg: str) -> None:
    print(f"\n==> {msg}", flush=True)


def _run(
    cmd: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    print(f"    $ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=str(cwd), env=env, check=check, text=True)


def _installed_rust_toolchains() -> set[str]:
    if shutil.which("rustup") is None:
        return set()
    res = subprocess.run(
        ["rustup", "toolchain", "list"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return set()
    names: set[str] = set()
    for line in res.stdout.splitlines():
        token = line.strip().split(" ", 1)[0]
        if token:
            names.add(token)
    return names


def _install_python_package(*, legacy_openai: bool) -> None:
    _banner("Installing Python package (editable mode)")
    target = ".[legacy-openai]" if legacy_openai else "."
    _run([sys.executable, "-m", "pip", "install", "-e", target])


def _build_concverify(*, offline: bool) -> None:
    _banner("Building concverify (stable release)")
    if shutil.which("cargo") is None:
        raise RuntimeError("cargo not found on PATH; install Rust via https://rustup.rs")
    manifest = CONCVERIFY_DIR / "Cargo.toml"
    cmd = ["cargo", "+stable", "build", "--release", "--manifest-path", str(manifest), "--bin", "concverify"]
    if offline:
        cmd.append("--offline")
    _run(cmd)


def _build_concverify_mir(*, offline: bool, require_mir: bool) -> bool:
    _banner(f"Building concverify-mir ({MIR_TOOLCHAIN} release)")
    if shutil.which("cargo") is None:
        if require_mir:
            raise RuntimeError("cargo not found on PATH")
        print("    [warn] cargo not found; skipping concverify-mir.", flush=True)
        return False

    installed = _installed_rust_toolchains()
    if installed and not any(tc.startswith(MIR_TOOLCHAIN) for tc in installed):
        msg = (
            f"concverify-mir requires nightly toolchain '{MIR_TOOLCHAIN}' with rustc-dev, rust-src, llvm-tools-preview.\n"
            f"    Install with: rustup toolchain install {MIR_TOOLCHAIN} "
            "--component rustc-dev rust-src llvm-tools-preview"
        )
        if require_mir:
            raise RuntimeError(msg)
        print(f"    [warn] {msg}\n    Skipping optional concverify-mir build.", flush=True)
        return False

    manifest = CONCVERIFY_DIR / "Cargo.toml"
    cmd = [
        "cargo",
        f"+{MIR_TOOLCHAIN}",
        "build",
        "--release",
        "--manifest-path",
        str(manifest),
        "-p",
        "mir-extractor",
        "--bin",
        "concverify-mir",
    ]
    if offline:
        cmd.append("--offline")
    res = _run(cmd, check=False)
    if res.returncode != 0:
        if require_mir:
            raise RuntimeError(f"concverify-mir build failed (exit {res.returncode})")
        print(
            "    [warn] Optional concverify-mir build failed; protocol checking, repair, and codegen remain available, "
            "while MIR extraction and crate analysis require concverify-mir.",
            flush=True,
        )
        return False
    return True


def _health_check() -> int:
    _banner("Running toolchain & MCP health check")
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    import concplan
    from concplan.core.toolchain import find_concverify, find_concverify_mir, find_lockbud
    from concplan.mcp.server import create_server

    concverify_bin = find_concverify()
    mir_bin = find_concverify_mir()
    lockbud_bin = find_lockbud()
    solver_env = os.environ.get("CONCVERIFY_SMT_SOLVER")
    smt_solver = shutil.which(solver_env) if solver_env else (shutil.which("z3") or shutil.which("cvc5"))
    server = create_server()
    desc = server.describe()

    concverify_ok = False
    if concverify_bin is not None:
        probe = subprocess.run(
            [str(concverify_bin), "check"],
            capture_output=True,
            text=True,
            check=False,
        )
        # Missing argument returns JSON {"verdict": "ERROR", ...} on stdout with exit code 2.
        try:
            parsed = json.loads(probe.stdout)
            concverify_ok = isinstance(parsed, dict) and "verdict" in parsed
        except json.JSONDecodeError:
            concverify_ok = False

    report = {
        "concplan_version": concplan.__version__,
        "python": sys.executable,
        "concverify": {
            "available": concverify_bin is not None and concverify_ok,
            "path": str(concverify_bin) if concverify_bin else None,
        },
        "concverify_mir": {
            "available": mir_bin is not None,
            "path": str(mir_bin) if mir_bin else None,
        },
        "smt_solver": {
            "available": smt_solver is not None,
            "path": smt_solver,
        },
        "lockbud": {
            "available": lockbud_bin is not None,
            "path": str(lockbud_bin) if lockbud_bin else None,
        },
        "mcp_server": {
            "name": server.name,
            "version": server.version,
            "tools": len(desc.get("tools", [])),
            "resources": len(desc.get("resources", [])),
            "prompts": len(desc.get("prompts", [])),
        },
        "dotenv_present": (REPO_ROOT / ".env").is_file(),
    }
    print(json.dumps(report, indent=2))
    if not report["concverify"]["available"]:
        print(
            "\n[ERROR] concverify is missing or failed smoke test. "
            "Run `python scripts/setup_dev.py` to build backends/concverify.",
            file=sys.stderr,
        )
        return 1
    if not report["smt_solver"]["available"]:
        print(
            "\n[WARN] No SMT solver (z3 or cvc5) found on PATH. "
            "Protocol model checking works without an SMT solver, while `verify-domain` requires z3 or cvc5.",
            file=sys.stderr,
        )
    print(
        "\nReady! Next steps:\n"
        "  - Run offline tests : python -B -X utf8 -m unittest discover -s tests -p \"test_*.py\"\n"
        "  - Register as MCP   : python scripts/install_mcp.py --help\n"
        "  - Standalone CLI    : copy .env.example to .env if calling LLM APIs via `concplan plan`",
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Bootstrap a local ConcPlanVerify development environment.")
    p.add_argument("--check-only", action="store_true", help="Skip install/build and only run health checks.")
    p.add_argument("--skip-python", action="store_true", help="Skip `pip install -e .`.")
    p.add_argument("--legacy-openai", action="store_true", help="Install optional legacy `openai` SDK extra.")
    p.add_argument("--skip-concverify", action="store_true", help="Skip building both unified Rust binaries.")
    p.add_argument("--skip-mir", "--skip-spn", dest="skip_mir", action="store_true", help="Skip building optional concverify-mir.")
    p.add_argument("--require-mir", "--require-spn", dest="require_mir", action="store_true", help="Fail setup if concverify-mir build fails.")
    p.add_argument("--offline", action="store_true", help="Pass --offline to cargo builds.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.check_only:
        if not args.skip_python:
            _install_python_package(legacy_openai=args.legacy_openai)
        if not args.skip_concverify:
            _build_concverify(offline=args.offline)
            if not args.skip_mir:
                _build_concverify_mir(offline=args.offline, require_mir=args.require_mir)
    return _health_check()


if __name__ == "__main__":
    raise SystemExit(main())
