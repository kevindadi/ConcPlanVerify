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


_UNANALYZABLE_O3_RE = re.compile(
    r"\b(?:unsafe|extern|transmute|macro_rules)\b"
    r"|\*\s*(?:const|mut)\b"
    r"|\b(?:UnsafeCell|SyncUnsafeCell|Cell|RefCell|OnceCell)\b"
    r"|\b[A-Za-z_][A-Za-z0-9_]*\s*!\s*[\(\[{]"
)


def evaluate_o3_guard(code_slice: str, field: str, modeled_expr: str) -> tuple[str, str]:
    """Verify field mutation polarity against modeled SCIR update expression.

    Returns ``("pass" | "fail" | "unknown", reason)`` so unanalyzed constructs
    or complex symbolic expressions are never silently treated as ``pass``.
    """
    stripped = strip_rust_comments_and_literals(code_slice)
    if _UNANALYZABLE_O3_RE.search(stripped):
        return "unknown", "anchor slice contains unanalyzed unsafe/FFI/raw-ptr/cell/macro construct"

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
        return "fail", f"no mutation targeting field `{field}` found"

    expr = (modeled_expr or "").strip()
    if not expr:
        return "unknown", "modeled O3 expression is empty"

    joined = " ".join(relevant)
    has_inc = any(t in joined for t in ("+=", " + ", "fetch_add", "saturating_add", "wrapping_add", "checked_add"))
    has_dec = any(t in joined for t in ("-=", " - ", "fetch_sub", "saturating_sub", "wrapping_sub", "checked_sub"))

    mentions_field = bool(field and re.search(rf"\b{re.escape(field)}\b", expr))
    is_inc_expr = mentions_field and (" + " in expr or f"{field} +" in expr or f"+ {field}" in expr)
    is_dec_expr = mentions_field and (" - " in expr or f"{field} -" in expr)

    if is_inc_expr and is_dec_expr:
        return "unknown", f"modeled expression `{expr}` mixes increment and decrement"
    if is_inc_expr:
        if has_inc and not (has_dec and not has_inc):
            return "pass", "increment polarity matches"
        return "fail", f"expected increment on `{field}` matching `{expr}`"
    if is_dec_expr:
        if has_dec and not (has_inc and not has_dec):
            return "pass", "decrement polarity matches"
        return "fail", f"expected decrement on `{field}` matching `{expr}`"
    if expr in ("true", "false"):
        if any(re.search(rf"\b{expr}\b", ln) for ln in relevant):
            return "pass", f"boolean assignment matches `{expr}`"
        return "fail", f"boolean assignment does not match `{expr}`"
    if re.fullmatch(r"-?\d+", expr):
        target_num = int(expr)
        saw_non_literal = False
        for ln in relevant:
            if "=" in ln and "+=" not in ln and "-=" not in ln:
                rhs = ln.split("=", 1)[1].strip().rstrip(";").strip()
                if re.fullmatch(r"-?\d+", rhs):
                    if int(rhs) == target_num:
                        return "pass", f"constant assignment matches `{target_num}`"
                    return "fail", f"constant assignment `{rhs}` contradicts `{target_num}`"
                saw_non_literal = True
        if saw_non_literal:
            return "unknown", f"non-literal assignment cannot be statically proved equal to `{target_num}`"
        return "fail", f"no direct assignment matching `{target_num}`"

    if any(op in expr for op in ("*", "/", "%", "<<", ">>", "?", ":")):
        return "unknown", f"complex modeled O3 expression `{expr}` requires manual/SMT proof"

    return "pass", "field mutation observed"


def o3_polarity_matches(code_slice: str, field: str, modeled_expr: str) -> bool:
    """Verify field mutation and operation polarity against modeled SCIR update expression."""
    verdict, _reason = evaluate_o3_guard(code_slice, field, modeled_expr)
    return verdict == "pass"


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

        explicit_cmap = Path(codegen_map_path).expanduser().resolve() if codegen_map_path is not None else None
        if explicit_cmap is not None and not explicit_cmap.is_file():
            return StaticVerificationReport(
                status="unknown",
                plugin=self.name,
                checks={"data_guards": False},
                violations=[
                    StaticViolation(
                        plugin=self.name,
                        obligation="O3_data_guard",
                        kind="missing_o3_input",
                        message=f"requested codegen map `{explicit_cmap}` does not exist; O3 data guards could not run",
                    )
                ],
                metadata={"checked_obligations": 0, "data_guard_status": "missing_input"},
                error=f"missing codegen map `{explicit_cmap}`",
            )

        cmap_file = (
            explicit_cmap
            if explicit_cmap is not None
            else (
                filled / "codegen_filled.json"
                if (filled / "codegen_filled.json").is_file()
                else skeleton / "codegen.json"
            )
        )
        if not cmap_file.is_file():
            has_anchor_markers = any(
                FN_HOLE_MARKER_RE.search(rs.read_text(encoding="utf-8", errors="replace"))
                for rs in sorted((filled / "src").glob("*.rs"))
            ) if (filled / "src").is_dir() else False
            if has_anchor_markers:
                return StaticVerificationReport(
                    status="unknown",
                    plugin=self.name,
                    checks={"data_guards": False},
                    violations=[
                        StaticViolation(
                            plugin=self.name,
                            obligation="O3_data_guard",
                            kind="missing_o3_input",
                            message="Anchor markers present in crate without codegen_filled.json/codegen.json; O3 data guards unknown",
                        )
                    ],
                    metadata={"checked_obligations": 0, "data_guard_status": "missing_input"},
                    error="missing codegen map for Anchor O3 data guards",
                )
            return StaticVerificationReport(
                status="pass",
                plugin=self.name,
                checks={"data_guards": True},
                metadata={"checked_obligations": 0, "data_guard_status": "not_applicable"},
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
        unknown_violations: list[StaticViolation] = []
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
            if slice_text is None:
                violations.append(
                    StaticViolation(
                        plugin=self.name,
                        obligation="O3_data_guard",
                        kind="missing_or_contradictory_update",
                        message=(
                            f"O3 data-guard `{ob.get('id')}` missing anchor slice `{anchor_id}` "
                            f"(`{ob.get('module')}::{ob.get('function')}` sid `{sid}`)"
                        ),
                        hole_id=anchor_id or None,
                        sid=str(sid) if sid else None,
                        req_clauses=reqs,
                        rust_span=f"{rel_file}:{line_no}:1",
                    )
                )
                continue

            verdict, reason = evaluate_o3_guard(slice_text, target_field, expr)
            if verdict == "fail":
                violations.append(
                    StaticViolation(
                        plugin=self.name,
                        obligation="O3_data_guard",
                        kind="missing_or_contradictory_update",
                        message=(
                            f"O3 data-guard `{ob.get('id')}` in anchor `{anchor_id}` "
                            f"(`{ob.get('module')}::{ob.get('function')}` sid `{sid}`) "
                            f"does not reflect `{target_field}` := `{expr}` ({reason})"
                        ),
                        hole_id=anchor_id or None,
                        sid=str(sid) if sid else None,
                        req_clauses=reqs,
                        rust_span=f"{rel_file}:{line_no}:1",
                    )
                )
            elif verdict == "unknown":
                unknown_violations.append(
                    StaticViolation(
                        plugin=self.name,
                        obligation="O3_data_guard",
                        kind="o3_guard_unknown",
                        message=(
                            f"O3 data-guard `{ob.get('id')}` in anchor `{anchor_id}` "
                            f"cannot be verified statically ({reason})"
                        ),
                        hole_id=anchor_id or None,
                        sid=str(sid) if sid else None,
                        req_clauses=reqs,
                        rust_span=f"{rel_file}:{line_no}:1",
                    )
                )

        if violations:
            status = "fail_refinement"
        elif unknown_violations:
            status = "unknown"
        else:
            status = "pass"
        all_violations = violations + unknown_violations
        return StaticVerificationReport(
            status=status,
            plugin=self.name,
            violations=all_violations,
            checks={"data_guards": not all_violations},
            metadata={
                "checked_obligations": checked_count,
                "unknown_obligations": len(unknown_violations),
                "data_guard_status": status,
            },
            error=(unknown_violations[0].message if status == "unknown" and unknown_violations else None),
        )
