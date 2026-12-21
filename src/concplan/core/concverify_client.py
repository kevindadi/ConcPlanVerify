"""Thin compatibility wrapper over :class:`ConcVerifyEngine`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .engine import ConcVerifyEngine, EngineResult
from .toolchain import find_concverify


class ConcverifyClient:
    """Backward-compatible dict-returning facade over :class:`ConcVerifyEngine`."""

    def __init__(self, binary: Path | str | None = None, *, timeout: float = 120.0):
        self.binary = find_concverify(binary)
        self.timeout = float(timeout)

    def _engine(self, directory: Path) -> ConcVerifyEngine:
        return ConcVerifyEngine(
            binary=self.binary,
            workdir=directory,
            timeout=self.timeout,
        )

    @staticmethod
    def _unwrap(res: EngineResult, directory: Path) -> dict[str, Any]:
        if res.error:
            raise RuntimeError(res.error)
        report = dict(res.payload)
        report["workdir"] = str(directory.resolve())
        return report

    def analyze_crate(
        self,
        crate: Path,
        directory: Path,
        contract: Path | None = None,
        solver: str = "auto",
        codegen_map: Path | None = None,
        *,
        require_init: bool = False,
    ) -> dict[str, Any]:
        directory = Path(directory).expanduser().resolve()
        ir_out = directory / "concplan-out" / "concverify" / "sync_ir.json"
        res = self._engine(directory).analyze_crate(
            crate,
            contract=contract,
            codegen_map=codegen_map,
            solver=solver,
            require_init=require_init,
            out_path=ir_out,
        )
        return self._unwrap(res, directory)

    def verify_domain(
        self,
        ir: Path,
        contract: Path,
        directory: Path,
        solver: str = "auto",
        *,
        require_init: bool = False,
    ) -> dict[str, Any]:
        directory = Path(directory).expanduser().resolve()
        res = self._engine(directory).verify_domain(
            ir,
            contract,
            solver=solver,
            require_init=require_init,
        )
        return self._unwrap(res, directory)


__all__ = ["ConcVerifyEngine", "ConcverifyClient", "EngineResult"]
