#!/usr/bin/env python3
"""Developer environment bootstrapper for ConcPlanVerify.

Initializes core Rust formal-backend submodules (`unipn`, `concir`, `spn`),
builds `concir-backend` (required) and `spn` (optional MIR extractor),
installs the zero-dependency Python package in editable mode, and runs a
toolchain + MCP health check.

Usage:
    python scripts/setup_dev.py
    python scripts/setup_dev.py --check-only
    python scripts/setup_dev.py --skip-spn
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
CORE_SUBMODULES = ("backends/unipn", "backends/concir", "backends/spn")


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


def _read_pinned_toolchain(crate_dir: Path) -> str | None:
    tc_file = crate_dir / "rust-toolchain.toml"
    if not tc_file.is_file():
        return None
    for line in tc_file.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("channel"):
            _, _, rhs = stripped.partition("=")
            return rhs.strip().strip('"').strip("'")
    return None


def _sync_submodules(*, with_third_party: bool) -> None:
    _banner("Syncing core Git submodules (unipn, concir, spn)")
    if shutil.which("git") is None:
        raise RuntimeError("git not found on PATH")
    if with_third_party:
        _run(["git", "submodule", "sync", "--recursive"])
        _run(["git", "submodule", "update", "--init", "--recursive"])
    else:
        _run(["git", "submodule", "sync", "--", *CORE_SUBMODULES])
        _run(["git", "submodule", "update", "--init", "--", *CORE_SUBMODULES])


def _install_python_package(*, legacy_openai: bool) -> None:
    _banner("Installing Python package (editable mode)")
    target = ".[legacy-openai]" if legacy_openai else "."
    _run([sys.executable, "-m", "pip", "install", "-e", target])


def _build_concir(*, offline: bool) -> None:
    _banner("Building concir-backend (release)")
    if shutil.which("cargo") is None:
        raise RuntimeError("cargo not found on PATH; install Rust via https://rustup.rs")
    concir_dir = REPO_ROOT / "backends" / "concir"
    env = dict(os.environ)
    if "RUSTUP_TOOLCHAIN" not in env:
        pinned = _read_pinned_toolchain(concir_dir)
        installed = _installed_rust_toolchains()
        if pinned and installed and not any(tc.startswith(pinned) for tc in installed):
            print(
                f"    [info] Pinned toolchain '{pinned}' (optional Miri) not installed; "
                "using RUSTUP_TOOLCHAIN=stable for concir-backend.",
                flush=True,
            )
            env["RUSTUP_TOOLCHAIN"] = "stable"
    cmd = [
        "cargo",
        "build",
        "--release",
        "--manifest-path",
        str(concir_dir / "Cargo.toml"),
        "--bin",
        "concir-backend",
    ]
    if offline:
        cmd.append("--offline")
    _run(cmd, env=env)


def _build_spn(*, offline: bool, require_spn: bool) -> bool:
    _banner("Building spn MIR analyzer (optional O2 refinement backend)")
    if shutil.which("cargo") is None:
        if require_spn:
            raise RuntimeError("cargo not found on PATH")
        print("    [warn] cargo not found; skipping spn.", flush=True)
        return False

    spn_dir = REPO_ROOT / "backends" / "spn"
    pinned = _read_pinned_toolchain(spn_dir)
    installed = _installed_rust_toolchains()
    if pinned and installed and not any(tc.startswith(pinned) for tc in installed):
        msg = (
            f"spn requires nightly toolchain '{pinned}' with rustc-dev & rust-src.\n"
            f"    Install with: rustup toolchain install {pinned} "
            "--component rustc-dev rust-src llvm-tools-preview"
        )
        if require_spn:
            raise RuntimeError(msg)
        print(f"    [warn] {msg}\n    Skipping optional spn build.", flush=True)
        return False

    cmd = ["cargo", "build", "--release", "--manifest-path", str(spn_dir / "Cargo.toml")]
    if offline:
        cmd.append("--offline")
    res = _run(cmd, check=False)
    if res.returncode != 0:
        if require_spn:
            raise RuntimeError(f"spn build failed (exit {res.returncode})")
        print(
            "    [warn] Optional spn build failed; ConcPlanVerify will still run model verification "
            "and O1/O3 checks, while O2 MIR refinement stays unavailable until spn is built.",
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
    from concplan.core.toolchain import find_concir_backend, find_lockbud, find_spn, find_concverify, find_concverify_mir
    from concplan.mcp.server import create_server

    concir_bin = find_concir_backend()
    spn_bin = find_spn()
    lockbud_bin = find_lockbud()
    server = create_server()
    desc = server.describe()

    concir_ok = False
    if concir_bin is not None:
        probe = subprocess.run([str(concir_bin), "schema"], capture_output=True, text=True, check=False)
        concir_ok = probe.returncode == 0

    report = {
        "concplan_version": concplan.__version__,
        "concverify": str(find_concverify() or "") or None,
        "concverify_mir": str(find_concverify_mir() or "") or None,
        "smt_solver": os.environ.get("CONCVERIFY_SMT_SOLVER") or shutil.which("z3") or shutil.which("cvc5"),
        "python": sys.executable,
        "concir_backend": {
            "available": concir_bin is not None and concir_ok,
            "path": str(concir_bin) if concir_bin else None,
        },
        "spn": {
            "available": spn_bin is not None,
            "path": str(spn_bin) if spn_bin else None,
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
    if not report["concir_backend"]["available"]:
        print(
            "\n[ERROR] concir-backend is missing or failed smoke test. "
            "Run without --skip-concir to build it.",
            file=sys.stderr,
        )
        return 1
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
    p.add_argument("--skip-submodules", action="store_true", help="Do not run git submodule sync/update.")
    p.add_argument("--with-third-party", action="store_true", help="Also initialize optional third_party submodules.")
    p.add_argument("--skip-python", action="store_true", help="Skip `pip install -e .`.")
    p.add_argument("--legacy-openai", action="store_true", help="Install optional legacy `openai` SDK extra.")
    p.add_argument("--skip-concverify", action="store_true", help="Skip both unified Rust binaries.")
    p.add_argument("--skip-concir", action="store_true", help="Skip building concir-backend.")
    p.add_argument("--skip-spn", action="store_true", help="Skip building optional spn MIR analyzer.")
    p.add_argument("--require-spn", action="store_true", help="Fail setup if optional spn build fails.")
    p.add_argument("--offline", action="store_true", help="Pass --offline to cargo builds.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.check_only:
        if not args.skip_submodules:
            _sync_submodules(with_third_party=args.with_third_party)
        if not args.skip_python:
            _install_python_package(legacy_openai=args.legacy_openai)
        if not args.skip_concir:
            _build_concir(offline=args.offline)
        if not args.skip_concverify:
            manifest = REPO_ROOT / "backends" / "concverify" / "Cargo.toml"
            for channel, binary in (("stable", "concverify"), ("nightly-2026-11-25", "concverify-mir")):
                cmd = ["cargo", f"+{channel}", "build", "--release", "--manifest-path", str(manifest), "--bin", binary]
                if binary == "concverify-mir":
                    if not any(tc.startswith(channel) for tc in _installed_rust_toolchains()):
                        print(f"[WARN] Skipping MIR extraction. Install with rustup toolchain install {channel} "
                              "--component rustc-dev,rust-src,llvm-tools-preview", file=sys.stderr)
                        continue
                    cmd.extend(["-p", "mir-extractor"])
                if args.offline:
                    cmd.append("--offline")
                _run(cmd)
        if not args.skip_spn:
            _build_spn(offline=args.offline, require_spn=args.require_spn)
    return _health_check()


if __name__ == "__main__":
    raise SystemExit(main())
