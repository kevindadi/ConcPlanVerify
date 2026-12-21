"""Offline JSON adapter for the unified backend."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any

from .toolchain import find_concverify, find_concverify_mir


class ConcverifyClient:
    def __init__(self, binary: Path | str | None = None, *, timeout: float = 120.0):
        self.binary = find_concverify(binary)
        self.timeout = timeout

    def _run(self, args: list[str], directory: Path, solver: str) -> dict[str, Any]:
        if not self.binary:
            raise FileNotFoundError("Build concverify or set CONCVERIFY_BIN")
        if solver not in ("auto", "z3", "cvc5"):
            raise ValueError("Expected auto, z3 or cvc5")
        env = os.environ.copy()
        if mir := find_concverify_mir():
            env["CONCVERIFY_MIR"] = str(mir.resolve())
        directory.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [str(self.binary.resolve()), *args, "--solver", solver],
            cwd=directory, env=env, capture_output=True, timeout=self.timeout,
            text=True, encoding="utf-8", errors="replace", check=False,
        )
        if proc.returncode not in range(6):
            raise RuntimeError(proc.stderr or f"concverify exited with {proc.returncode}")
        report = json.loads(proc.stdout)
        expected = ("PASS", "FAIL", "ERROR", "UNKNOWN", "INVALID", "UNSUPPORTED")
        if report.get("verdict") != expected[proc.returncode]:
            raise ValueError("Inconsistent concverify exit code and verdict")
        report["workdir"] = str(directory.resolve())
        return report

    def analyze_crate(self, crate: Path, directory: Path, contract: Path | None = None,
                      solver: str = "auto", codegen_map: Path | None = None) -> dict[str, Any]:
        args = ["analyze-crate", str(crate.resolve()), "--out", "concplan-out/concverify/sync_ir.json"]
        if contract:
            args.extend(["--contract", str(contract.resolve())])
        if codegen_map:
            args.extend(["--codegen-map", str(codegen_map.resolve())])
        return self._run(args, directory, solver)

    def verify_domain(self, ir: Path, contract: Path, directory: Path,
                      solver: str = "auto") -> dict[str, Any]:
        return self._run(["verify-domain", str(ir.resolve()), str(contract.resolve())],
                         directory, solver)
