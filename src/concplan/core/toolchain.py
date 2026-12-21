"""Backend-first binary discovery for the unified ConcVerify Rust workspace.

Resolution order for each binary:
1. Explicit path passed by caller
2. Unified environment variables (``CONCVERIFY_BIN``, ``CONCVERIFY_MIR``)
   and legacy compatibility aliases (``CONCIR_BACKEND``, ``CONCIR_SPN``,
   ``CONCIR_LOCKBUD`` / ``LOCKBUD_BIN``)
3. ``CONCIR_TOOLCHAIN`` directory (for ``concverify``)
4. In-repo build outputs (``backends/concverify/target/{release,debug}``)

All helpers transparently resolve ``.exe`` suffixes on Windows.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .json_utils import sha256_file


class ToolchainError(RuntimeError):
    """Raised when an explicit toolchain configuration is missing or invalid."""


REPO = Path(__file__).resolve().parents[3]
CONCVERIFY_RELEASE = REPO / "backends/concverify/target/release"
CONCVERIFY_DEBUG = REPO / "backends/concverify/target/debug"

# Compatibility aliases retained until the Python workflow layer refactor completes.
SUBMODULE_RELEASE = CONCVERIFY_RELEASE
SUBMODULE_DEBUG = CONCVERIFY_DEBUG

CONCVERIFY_SEARCH_DIRS = (CONCVERIFY_RELEASE, CONCVERIFY_DEBUG)


def resolve_exe_in_dir(directory: Path, name: str) -> Path:
    """Resolve a binary inside ``directory``, handling Windows ``.exe`` seamlessly."""
    exe_name = name if name.lower().endswith(".exe") else f"{name}.exe"
    bare = directory / name
    exe = directory / exe_name
    if os.name == "nt":
        if exe.is_file():
            return exe
        if bare.is_file():
            return bare
        return exe
    if bare.is_file():
        return bare
    if exe.is_file():
        return exe
    return bare


def resolve_binary_path(path: Path | str) -> Path:
    """Resolve an explicit binary path, checking ``.exe`` suffix on Windows."""
    p = Path(path).expanduser().resolve()
    if p.is_file():
        return p
    if os.name == "nt" and not p.name.lower().endswith(".exe"):
        exe = p.with_name(p.name + ".exe")
        if exe.is_file():
            return exe
    return p


def find_binary(
    name: str,
    *,
    explicit: Path | str | None = None,
    env_var: str | None = None,
    env_vars: tuple[str, ...] = (),
    search_dirs: tuple[Path, ...] | list[Path] = (),
    check_toolchain_env: bool = False,
) -> Path | None:
    """Discover a binary: explicit -> env vars -> CONCIR_TOOLCHAIN -> search_dirs."""
    if explicit:
        p = resolve_binary_path(explicit)
        return p if p.is_file() else None
    vars_to_check = list(env_vars)
    if env_var and env_var not in vars_to_check:
        vars_to_check.insert(0, env_var)
    for var in vars_to_check:
        env_val = os.environ.get(var)
        if env_val:
            p = resolve_binary_path(env_val)
            if p.is_file():
                return p
    if check_toolchain_env:
        tc_dir = os.environ.get("CONCIR_TOOLCHAIN")
        if tc_dir:
            p = resolve_exe_in_dir(Path(tc_dir).expanduser().resolve(), name)
            if p.is_file():
                return p
    for d in search_dirs:
        p = resolve_exe_in_dir(d, name)
        if p.is_file():
            return p
    return None


def find_concverify(explicit: Path | str | None = None) -> Path | None:
    return find_binary(
        "concverify",
        explicit=explicit,
        env_vars=("CONCVERIFY_BIN", "CONCIR_BACKEND"),
        search_dirs=CONCVERIFY_SEARCH_DIRS,
        check_toolchain_env=True,
    )


def find_concverify_mir(explicit: Path | str | None = None) -> Path | None:
    return find_binary(
        "concverify-mir",
        explicit=explicit,
        env_vars=("CONCVERIFY_MIR", "CONCIR_SPN"),
        search_dirs=CONCVERIFY_SEARCH_DIRS,
        check_toolchain_env=False,
    )


def find_concir_backend(explicit: Path | str | None = None) -> Path | None:
    """Compatibility alias resolving the unified ``concverify`` binary."""
    return find_concverify(explicit=explicit)


def find_spn(explicit: Path | str | None = None) -> Path | None:
    """Compatibility alias resolving the unified ``concverify-mir`` binary."""
    return find_concverify_mir(explicit=explicit)


def find_lockbud(explicit: Path | str | None = None) -> Path | None:
    """Optional external lockbud analyzer discovery via explicit path or env vars."""
    if explicit:
        return find_binary("lockbud", explicit=explicit)
    return find_binary(
        "lockbud",
        env_vars=("CONCIR_LOCKBUD", "LOCKBUD_BIN"),
        search_dirs=(),
        check_toolchain_env=False,
    )


@dataclass(frozen=True)
class ToolchainConfig:
    """Explicit bundle of unified ConcVerify binaries."""

    backend: Path
    spn: Path | None = None
    label: str = "explicit"

    def validate(self) -> None:
        if not self.backend.is_file():
            raise ToolchainError(f"concverify binary not found: {self.backend}")
        if not os.access(self.backend, os.X_OK):
            raise ToolchainError(f"concverify binary not executable: {self.backend}")
        if self.spn is not None and not self.spn.is_file():
            raise ToolchainError(f"concverify-mir binary not found: {self.spn}")

    def fingerprint(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {
            "label": self.label,
            "backend": str(self.backend),
            "backend_sha256": sha256_file(self.backend),
        }
        if self.spn is not None and self.spn.is_file():
            out["spn"] = str(self.spn)
            out["spn_sha256"] = sha256_file(self.spn)
        else:
            out["spn"] = None
            out["spn_sha256"] = None
        return out

    def as_env(self) -> dict[str, str]:
        env = {
            "CONCVERIFY_BIN": str(self.backend),
            "CONCIR_BACKEND": str(self.backend),
        }
        if self.spn is not None:
            env["CONCVERIFY_MIR"] = str(self.spn)
            env["CONCIR_SPN"] = str(self.spn)
        return env


def from_dir(directory: Path | str, *, label: str | None = None) -> ToolchainConfig:
    d = Path(directory).expanduser().resolve()
    backend = resolve_exe_in_dir(d, "concverify")
    if not backend.is_file():
        legacy = resolve_exe_in_dir(d, "concir-backend")
        if legacy.is_file():
            backend = legacy
    mir = resolve_exe_in_dir(d, "concverify-mir")
    return ToolchainConfig(
        backend=backend,
        spn=mir if mir.is_file() else find_concverify_mir(),
        label=label or d.name,
    )
