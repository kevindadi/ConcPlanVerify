"""O3 Data-Guard contract verification plugin (`O3_data_guard`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .holes import FN_HOLE_MARKER_RE, HOLE_MARKER_RE, fn_hole_meta_index, hole_meta_index
from .rust_lexer import strip_rust_comments_and_literals
from .verifier import StaticVerificationReport, StaticViolation


def _extract_anchor_slice(text: str, anchor_id: str, rng: dict[str, Any] | None) -> tuple[str | None, int]:
    for m in FN_HOLE_MARKER_RE.finditer(text):
        if m.group("id") == anchor_id:
            line_no = text.count("\n", 0, m.start()) + 1
            return m.group("body"), line_no
    for m in HOLE_MARKER_RE.finditer(text):
        if m.group("id") == anchor_id:
            line_no = text.count("\n", 0, m.start()) + 1
            return m.group("body"), line_no
    if rng and isinstance(rng.get("start_line"), int) and isinstance(rng.get("end_line"), int):
        s = max(1, int(rng["start_line"]))
        e = max(s, int(rng["end_line"]))
        lines = text.splitlines()
        if s - 1 < len(lines):
            return "\n".join(lines[s - 1 : min(e, len(lines))]), s
    return None, 1


def _has_field_mutation(line: str, field: str, guard_aliases: tuple[str, ...] = ()) -> bool:
    matched = bool(field and re.search(rf"\b(?:r_[A-Za-z0-9_]+__)?{re.escape(field)}\b", line))
    if not matched and guard_aliases:
        matched = any(re.search(rf"\*\s*{re.escape(g)}\b", line) for g in guard_aliases)
    if not matched:
        return False
    if any(op in line for op in ("+=", "-=", "*=", "/=")):
        return True
    for m in re.finditer(r"(?<![=!<>])=(?![=>])", line):
        if m is not None:
            return True
    return any(
        tok in line
        for tok in (".store(", ".fetch_add(", ".fetch_sub(", ".swap(", ".insert(", ".push(", ".remove(", ".clear(", "replace(")
    )


def o3_polarity_matches(code_slice: str, field: str, modeled_expr: str) -> bool:
    """Verify field mutation and operation polarity against modeled SCIR update expression."""
    stripped = strip_rust_comments_and_literals(code_slice)
    guard_aliases = tuple(
        dict.fromkeys(
            re.findall(
                rf"\blet\s+(?:mut\s+)?(\w+)\s*=\s*[^;]*\b(?:r_[A-Za-z0-9_]+__)?{re.escape(field)}\b",
                stripped,
            )
        )
    )
    relevant = [
        ln.strip()
        for ln in stripped.splitlines()
        if ln.strip() and _has_field_mutation(ln, field, guard_aliases)
    ]
    if not relevant:
        return False

    expr = (modeled_expr or "").strip()
    joined = " ".join(relevant)
    has_inc = any(t in joined for t in ("+=", " + ", "fetch_add", "saturating_add", "wrapping_add", "checked_add"))
    has_dec = any(t in joined for t in ("-=", " - ", "fetch_sub", "saturating_sub", "wrapping_sub", "checked_sub"))

    mentions_field = field in expr
    is_inc_expr = mentions_field and (" + " in expr or f"{field} +" in expr or f"+ {field}" in expr)
    is_dec_expr = mentions_field and (" - " in expr or f"{field} -" in expr)

    if is_inc_expr:
        return has_inc and not (has_dec and not has_inc)
    if is_dec_expr:
        return has_dec and not (has_inc and not has_dec)
    if expr in ("true", "false"):
        return any(re.search(rf"\b{expr}\b", ln) for ln in relevant)
    if re.fullmatch(r"-?\d+", expr):
        target_num = int(expr)
        for ln in relevant:
            if "=" in ln and "+=" not in ln and "-=" not in ln:
                rhs = ln.split("=", 1)[1].strip().rstrip(";").strip()
                if re.fullmatch(r"-?\d+", rhs):
                    return int(rhs) == target_num
    return True


class O3DataGuardPlugin:
    """Verify that filled Rust functions/holes honor modeled ``o3_obligations`` data updates."""

    name = "o3_data_guard"

    def __init__(self, target_anchors: set[str] | None = None) -> None:
        self.target_anchors = set(target_anchors) if target_anchors is not None else None

    def verify(
        self,
        *,
        skeleton_dir: Path,
        filled_dir: Path,
        spec_path: Path | None = None,
        contract_path: Path | None = None,
        codegen_map_path: Path | None = None,
        fills: dict[str, str] | None = None,
        target_anchors: set[str] | None = None,
    ) -> StaticVerificationReport:
        del spec_path, contract_path, fills
        skeleton = Path(skeleton_dir).expanduser().resolve()
        filled = Path(filled_dir).expanduser().resolve()

        cmap_file = (
            Path(codegen_map_path).expanduser().resolve()
            if codegen_map_path is not None and Path(codegen_map_path).is_file()
            else (
                filled / "codegen_filled.json"
                if (filled / "codegen_filled.json").is_file()
                else skeleton / "codegen.json"
            )
        )
        if not cmap_file.is_file():
            return StaticVerificationReport(
                status="pass",
                plugin=self.name,
                checks={"data_guards": True},
                metadata={"checked_obligations": 0},
            )

        cmap = json.loads(cmap_file.read_text(encoding="utf-8"))
        obligations = list(cmap.get("o3_obligations") or [])
        if str(cmap.get("mode") or "mechanical") != "anchor" or not obligations:
            return StaticVerificationReport(
                status="pass",
                plugin=self.name,
                checks={"data_guards": True},
                metadata={"checked_obligations": 0},
            )

        fn_ranges = cmap.get("fn_hole_ranges") or {}
        hole_ranges = cmap.get("hole_ranges") or {}
        fn_meta = fn_hole_meta_index(cmap)
        hole_meta = hole_meta_index(cmap)

        violations: list[StaticViolation] = []
        file_cache: dict[str, str | None] = {}
        eff_targets = set(target_anchors) if target_anchors is not None else self.target_anchors
        checked_count = 0

        for ob in obligations:
            if not isinstance(ob, dict):
                continue
            anchor_id = str(ob.get("anchor_id") or "")
            if eff_targets is not None and anchor_id not in eff_targets:
                continue
            checked_count += 1
            target_field = str(ob.get("target_field") or "")
            expr = str(ob.get("expr") or "")
            sid = ob.get("sid")
            reqs = [str(r) for r in (ob.get("req") or [])]

            rng = fn_ranges.get(anchor_id) or hole_ranges.get(anchor_id)
            meta = fn_meta.get(anchor_id) or hole_meta.get(anchor_id) or {}
            rel_file = str((rng or {}).get("file") or meta.get("file") or "src/main.rs")
            if rng is None and isinstance(meta.get("start_line"), int) and isinstance(meta.get("end_line"), int):
                rng = {"file": rel_file, "start_line": meta["start_line"], "end_line": meta["end_line"]}

            if rel_file not in file_cache:
                p = filled / rel_file
                file_cache[rel_file] = p.read_text(encoding="utf-8") if p.is_file() else None
            src = file_cache[rel_file]
            if src is None:
                violations.append(
                    StaticViolation(
                        plugin=self.name,
                        obligation="O3_data_guard",
                        kind="missing_or_contradictory_update",
                        message=f"O3 obligation `{ob.get('id')}` missing file `{rel_file}` for anchor `{anchor_id}`",
                        hole_id=anchor_id or None,
                        sid=str(sid) if sid else None,
                        req_clauses=reqs,
                        rust_span=rel_file,
                    )
                )
                continue

            slice_text, line_no = _extract_anchor_slice(src, anchor_id, rng)
            if slice_text is None or not o3_polarity_matches(slice_text, target_field, expr):
                violations.append(
                    StaticViolation(
                        plugin=self.name,
                        obligation="O3_data_guard",
                        kind="missing_or_contradictory_update",
                        message=(
                            f"O3 data-guard `{ob.get('id')}` in anchor `{anchor_id}` "
                            f"(`{ob.get('module')}::{ob.get('function')}` sid `{sid}`) "
                            f"does not reflect `{target_field}` := `{expr}`"
                        ),
                        hole_id=anchor_id or None,
                        sid=str(sid) if sid else None,
                        req_clauses=reqs,
                        rust_span=f"{rel_file}:{line_no}:1",
                    )
                )

        return StaticVerificationReport(
            status="pass" if not violations else "fail_refinement",
            plugin=self.name,
            violations=violations,
            checks={"data_guards": not violations},
            metadata={"checked_obligations": checked_count},
        )
