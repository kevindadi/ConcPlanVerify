#!/usr/bin/env python3
"""Deliver and register ConcPlanVerify as an MCP server (plus optional Agent Skill).

Builds an exact, self-contained stdio MCP server configuration pointing to this
checkout's Python runtime and formal Rust binaries (`concir-backend`, optional
`spn`), optionally writes it to a target MCP host configuration file and installs
`skills/concplan/SKILL.md`, and verifies the live JSON-RPC 2.0 stdio handshake.

Usage:
    # Print MCP JSON snippet & verify stdio handshake
    python scripts/install_mcp.py

    # Register into Claude Code / Cursor / Antigravity / custom JSON config
    python scripts/install_mcp.py --client claude --scope project --apply
    python scripts/install_mcp.py --client cursor --scope user --apply --install-skill
    python scripts/install_mcp.py --client codex --apply --install-skill
    python scripts/install_mcp.py --config-path path/to/mcp.json --apply
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
SKILL_SOURCE = REPO_ROOT / "skills" / "concplan" / "SKILL.md"


def _preferred_python(explicit: str | None) -> str:
    if explicit:
        return str(Path(explicit).expanduser().resolve())
    candidates = (
        REPO_ROOT / ".venv" / "Scripts" / "python.exe",
        REPO_ROOT / ".venv" / "bin" / "python",
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand.resolve())
    return str(Path(sys.executable).resolve())


def _discover_binaries(
    concir_override: str | None,
    spn_override: str | None,
) -> tuple[Path | None, Path | None]:
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    from concplan.core.toolchain import find_concir_backend, find_spn

    return find_concir_backend(concir_override), find_spn(spn_override)


def build_mcp_server_entry(
    *,
    python_exe: str,
    concir_bin: Path | None,
    spn_bin: Path | None,
    workdir: str | None,
    timeout: float,
) -> dict[str, Any]:
    """Build a portable JSON `mcpServers.<name>` entry."""
    args = ["-B", "-X", "utf8", "-m", "concplan.mcp", "--timeout", f"{timeout:g}"]
    env: dict[str, str] = {
        "PYTHONPATH": str(SRC_DIR.resolve()),
        "PYTHONUTF8": "1",
    }
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    from concplan.core.toolchain import find_concverify, find_concverify_mir
    for key, path in (("CONCVERIFY_BIN", find_concverify()), ("CONCVERIFY_MIR", find_concverify_mir())):
        if path:
            env[key] = str(path.resolve())
    if concir_bin is not None:
        args.extend(["--binary", str(concir_bin.resolve())])
        env["CONCIR_BACKEND"] = str(concir_bin.resolve())
    if spn_bin is not None:
        args.extend(["--spn-binary", str(spn_bin.resolve())])
        env["CONCIR_SPN"] = str(spn_bin.resolve())
    if workdir:
        args.extend(["--workdir", str(Path(workdir).expanduser().resolve())])
    return {
        "command": python_exe,
        "args": args,
        "env": env,
    }


def _default_config_path(client: str, scope: str) -> Path | None:
    home = Path.home()
    if client == "claude":
        return (Path.cwd() / ".mcp.json") if scope == "project" else (home / ".claude.json")
    if client == "cursor":
        return (Path.cwd() / ".cursor" / "mcp.json") if scope == "project" else (home / ".cursor" / "mcp.json")
    if client == "antigravity":
        return home / ".gemini" / "antigravity" / "mcp_config.json"
    if client == "codex":
        return home / ".codex" / "config.toml"
    return None


def _default_skill_dir(client: str, scope: str) -> Path:
    home = Path.home()
    if scope == "project":
        if client == "claude":
            return Path.cwd() / ".claude" / "skills"
        if client == "cursor":
            return Path.cwd() / ".cursor" / "skills"
        return Path.cwd() / ".agents" / "skills"
    if client == "claude":
        return home / ".claude" / "skills"
    if client == "cursor":
        return home / ".cursor" / "skills"
    return home / ".agents" / "skills"


def _format_toml_server_block(server_name: str, entry: dict[str, Any]) -> str:
    def _q(val: str) -> str:
        return json.dumps(val)

    args_str = ", ".join(_q(a) for a in entry["args"])
    lines = [
        f"[mcp_servers.{server_name}]",
        f"command = {_q(entry['command'])}",
        f"args = [{args_str}]",
        "",
        f"[mcp_servers.{server_name}.env]",
    ]
    for k, v in entry["env"].items():
        lines.append(f"{k} = {_q(v)}")
    return "\n".join(lines) + "\n"


def _upsert_json_config(path: Path, server_name: str, entry: dict[str, Any]) -> None:
    data: dict[str, Any] = {}
    if path.is_file():
        raw = path.read_text(encoding="utf-8").strip()
        if raw:
            loaded = json.loads(raw)
            if not isinstance(loaded, dict):
                raise ValueError(f"Expected JSON object in {path}")
            data = loaded
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(f"'mcpServers' in {path} is not a JSON object")
    servers[server_name] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _upsert_toml_config(path: Path, server_name: str, entry: dict[str, Any]) -> None:
    block = _format_toml_server_block(server_name, entry)
    header_main = f"[mcp_servers.{server_name}]"
    header_env = f"[mcp_servers.{server_name}.env]"
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    if header_main in existing or header_env in existing:
        out_lines: list[str] = []
        skipping = False
        for line in existing.splitlines():
            s = line.strip()
            if s.startswith("[") and s.endswith("]"):
                skipping = s in (header_main, header_env)
            if not skipping:
                out_lines.append(line)
        existing = "\n".join(out_lines).rstrip() + ("\n\n" if out_lines else "")
    elif existing and not existing.endswith("\n\n"):
        existing = existing.rstrip() + "\n\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(existing + block, encoding="utf-8")


def _install_skill(skill_root: Path) -> Path:
    if not SKILL_SOURCE.is_file():
        raise FileNotFoundError(f"Skill template not found: {SKILL_SOURCE}")
    dest_dir = skill_root / "concplan"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_file = dest_dir / "SKILL.md"
    shutil.copyfile(SKILL_SOURCE, dest_file)
    return dest_file


def verify_mcp_stdio(entry: dict[str, Any]) -> dict[str, Any]:
    """Spawn the configured MCP stdio server and verify initialize + tools/list + toolchain_status."""
    env = dict(os.environ)
    env.update(entry.get("env") or {})
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "concplan-install-verify", "version": "1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "concplan_toolchain_status", "arguments": {}},
        },
    ]
    wire = "\n".join(json.dumps(r) for r in requests) + "\n"
    proc = subprocess.run(
        [entry["command"], *entry["args"]],
        input=wire,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"MCP server exited with code {proc.returncode}: {proc.stderr.strip()}"
        )
    responses: dict[int, dict[str, Any]] = {}
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if "id" in msg:
            responses[int(msg["id"])] = msg

    init_res = responses.get(1, {}).get("result") or {}
    tools_res = responses.get(2, {}).get("result") or {}
    status_res = responses.get(3, {}).get("result") or {}

    server_info = init_res.get("serverInfo") or {}
    tools = tools_res.get("tools") or []
    status_payload: dict[str, Any] = {}
    content = status_res.get("content") or []
    if content and isinstance(content[0], dict) and content[0].get("text"):
        status_payload = json.loads(content[0]["text"])

    return {
        "handshake_ok": server_info.get("name") == "concplan-mcp" and len(tools) > 0,
        "server_info": server_info,
        "tool_count": len(tools),
        "toolchain_status": status_payload,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Configure, register, and verify ConcPlanVerify as an MCP server (+ optional Skill)."
    )
    p.add_argument(
        "--client",
        choices=("print", "claude", "cursor", "codex", "antigravity"),
        default="print",
        help="Target MCP host client (default: print config snippet without modifying files).",
    )
    p.add_argument(
        "--scope",
        choices=("project", "user"),
        default="user",
        help="Config & skill installation scope for clients that support both (default: user).",
    )
    p.add_argument("--server-name", default="concplan", help="MCP server key name (default: concplan).")
    p.add_argument("--config-path", help="Explicit path to a JSON or TOML MCP config file.")
    p.add_argument("--python", help="Explicit Python interpreter path to run concplan.mcp.")
    p.add_argument("--binary", help="Explicit path to concir-backend binary.")
    p.add_argument("--spn-binary", help="Explicit path to spn binary.")
    p.add_argument("--workdir", help="Optional persistent MCP scratch workdir.")
    p.add_argument("--timeout", type=float, default=120.0, help="Backend subprocess timeout (default: 120s).")
    p.add_argument(
        "--apply",
        action="store_true",
        help="Write/merge the generated MCP config to disk (otherwise prints preview only).",
    )
    p.add_argument(
        "--install-skill",
        action="store_true",
        help="Also install skills/concplan/SKILL.md into the target skill directory.",
    )
    p.add_argument("--skill-dir", help="Override destination directory for installing concplan/SKILL.md.")
    p.add_argument("--no-verify", action="store_true", help="Skip live stdio JSON-RPC handshake verification.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    python_exe = _preferred_python(args.python)
    concir_bin, spn_bin = _discover_binaries(args.binary, args.spn_binary)

    if concir_bin is None:
        print(
            "[WARN] concir-backend binary was not found. Run `python scripts/setup_dev.py` first "
            "or pass `--binary <path>`.",
            file=sys.stderr,
        )

    entry = build_mcp_server_entry(
        python_exe=python_exe,
        concir_bin=concir_bin,
        spn_bin=spn_bin,
        workdir=args.workdir,
        timeout=args.timeout,
    )

    if not args.no_verify:
        check = verify_mcp_stdio(entry)
        if not check["handshake_ok"]:
            print(f"[ERROR] MCP handshake failed: {json.dumps(check, indent=2)}", file=sys.stderr)
            return 1
        print(
            f"[OK] MCP stdio handshake passed: {check['server_info'].get('name')} "
            f"v{check['server_info'].get('version')} ({check['tool_count']} tools)",
            flush=True,
        )

        for key in ("concverify", "concverify_mir", "smt_solver"):
            tool = check["toolchain_status"].get(key, {})
            print(f"    {key} = {tool.get('path') or 'unavailable'}")

    target_path = (
        Path(args.config_path).expanduser().resolve()
        if args.config_path
        else _default_config_path(args.client, args.scope)
    )

    is_toml = (args.client == "codex") or (target_path is not None and target_path.suffix.lower() == ".toml")
    if is_toml:
        snippet = _format_toml_server_block(args.server_name, entry)
    else:
        snippet = json.dumps({"mcpServers": {args.server_name: entry}}, indent=2, ensure_ascii=False) + "\n"

    if args.apply:
        if target_path is None:
            print("[ERROR] --apply requires --client <claude|cursor|codex|antigravity> or --config-path.", file=sys.stderr)
            return 2
        if is_toml:
            _upsert_toml_config(target_path, args.server_name, entry)
        else:
            _upsert_json_config(target_path, args.server_name, entry)
        print(f"[OK] Registered MCP server '{args.server_name}' in {target_path}", flush=True)
    else:
        if target_path is not None:
            print(f"\n# Preview for {target_path} (pass --apply to write):")
        else:
            print("\n# MCP server configuration:")
        print(snippet, end="")

    if args.install_skill:
        skill_root = (
            Path(args.skill_dir).expanduser().resolve()
            if args.skill_dir
            else _default_skill_dir(args.client, args.scope)
        )
        installed = _install_skill(skill_root)
        print(f"[OK] Installed Agent Skill to {installed}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
