"""Hole-fill reply parsing and Stage 3 / Loop B prompt builders."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ..code_verify.conformance import fn_holes_of, holes_of, o3_obligations_of, type_holes_of
from ..code_verify.static_verify import StaticViolation
from ..core.json_utils import extract_json


def parse_hole_reply(text: str) -> tuple[dict[str, str] | None, dict[str, object] | None]:
    """Parse a hole-provider JSON reply into ``(fills, escalation)``."""
    extracted = extract_json(text)
    try:
        data = json.loads(extracted)
    except json.JSONDecodeError:
        return None, None
    if not isinstance(data, dict):
        return None, None

    if "escalate" in data and data["escalate"]:
        esc = data["escalate"]
        if isinstance(esc, dict):
            return None, {
                "reason": str(esc.get("reason") or "hole provider requested CIR escalation"),
                "module": esc.get("module"),
                "details": esc,
            }
        return None, {
            "reason": str(data.get("reason") or esc if isinstance(esc, str) else "hole provider requested CIR escalation"),
            "module": data.get("module"),
            "details": data,
        }

    return {str(k): str(v) for k, v in data.items()}, None


def _render_hole_snippets(
    parts: list[str],
    skeleton_dir: Path,
    entries: list[dict],
    *,
    marker_prefix: str,
    header_fn,
    default_rel: str,
    context_lines: int,
) -> None:
    source_cache: dict[str, list[str]] = {}

    def _read_lines(rel: str) -> list[str]:
        if rel not in source_cache:
            p = skeleton_dir / rel
            source_cache[rel] = p.read_text(encoding="utf-8").splitlines() if p.is_file() else []
        return source_cache[rel]

    for entry in entries:
        hid = entry["id"]
        rel = str(entry.get("file") or default_rel)
        src_lines = _read_lines(rel)
        idx = next((i for i, line in enumerate(src_lines) if f"{marker_prefix}({hid})" in line), None)
        if idx is None and isinstance(entry.get("line"), int):
            idx = max(0, min(len(src_lines) - 1, int(entry["line"]) - 1)) if src_lines else None
        parts.append(header_fn(entry, rel))
        if idx is not None and src_lines:
            lo = max(0, idx - context_lines)
            hi = min(len(src_lines), idx + context_lines + 1)
            parts.append("```rust")
            parts.extend(f"{n + 1:>4}: {src_lines[n]}" for n in range(lo, hi))
            parts.append("```")
        parts.append("")


def _extract_anchor_shared_preamble(main_rs: str) -> str:
    """Return full helper/Shared/Guarded_* declarations before the first module block."""
    if not main_rs:
        return ""
    preamble: list[str] = []
    for ln in main_rs.splitlines():
        if re.match(r"^(?:#\[[^\]]*\]\s*)*pub(?:\([^)]*\))?\s+mod\s+\w+\s*\{", ln.strip()):
            # Stop right before the module body (`pub(crate) mod main {`), keeping trailing attributes off.
            while preamble and preamble[-1].strip().startswith("#["):
                preamble.pop()
            break
        preamble.append(ln)
    return "\n".join(preamble[:180]).strip()


def build_hole_fill_prompt(
    skeleton_dir: Path,
    requirements: str,
    *,
    hole_ids: list[str] | None = None,
    context_lines: int = 8,
    verified_domain_rs: str | None = None,
) -> str:
    """Build a prompt to fill all (or selected) SeqHoles, FnHoles, and TypeHoles, with escalation protocol."""
    all_holes = holes_of(skeleton_dir)
    all_fn_holes = fn_holes_of(skeleton_dir)
    all_type_holes = type_holes_of(skeleton_dir)
    all_o3 = o3_obligations_of(skeleton_dir)
    selected_set = set(hole_ids) if hole_ids is not None else None

    selected_holes = (
        [h for h in all_holes if h.get("id") in selected_set]
        if selected_set is not None
        else all_holes
    )
    selected_fn_holes = (
        [fh for fh in all_fn_holes if fh.get("id") in selected_set]
        if selected_set is not None
        else all_fn_holes
    )
    selected_type_holes = (
        [th for th in all_type_holes if th.get("id") in selected_set]
        if selected_set is not None
        else all_type_holes
    )

    if selected_fn_holes or (all_fn_holes and not all_holes):
        main_rs = (skeleton_dir / "src/main.rs").read_text(encoding="utf-8") if (skeleton_dir / "src/main.rs").is_file() else ""
        preamble_text = _extract_anchor_shared_preamble(main_rs)
        o3_by_anchor: dict[str, list[dict]] = {}
        for ob in all_o3:
            o3_by_anchor.setdefault(str(ob.get("anchor_id") or ""), []).append(ob)

        parts = [
            "Implement ONLY the specified Anchor Safe Rust `@fn_begin(fn_...)` function(s) and/or `TYPE_HOLE` struct(s) under `#![forbid(unsafe_code)]`.",
            "Rules:",
            "- Adhere strictly to every `// @concir-protocol:` step on `Shared` fields (exact lock acquisition/release/condvar/channel/semaphore/atomic order).",
            "- For Condvar waits, ALWAYS write an explicit `while <cond> { guard = shared.<cv>.wait(guard).unwrap(); }` loop; NEVER call `.wait_while(...)` or `.wait_timeout_while(...)`.",
            "- Satisfy every listed `o3_obligations` data-guard update on `Guarded_<lock>` fields while holding its protecting lock.",
            "- Every `TYPE_HOLE` struct in `src/domain.rs` MUST derive or implement `Send + Sync + Clone + Default + 'static` (e.g. `#[derive(Clone, Debug, Default, PartialEq)]`) and use ONLY pure Copy/primitive fields (`i64`, `u64`, `bool`, `&'static str`) with NO loops (`for`/`while`/`loop`), NO `String`/`Vec`/`Box`/`vec!`/`format!`/`.to_string()`, NO locks, channels, atomics, threads, or `unsafe`.",
            "- Inside `@fn_begin(fn_...)` bodies, also avoid `String`/`Vec`/`Box`/`vec!`/`format!`/`println!`/`.to_string()` (use primitive/Copy payloads so MIR stays free of alloc/fmt raw-pointer expansion).",
            "- NEVER use `unsafe`, `extern`, `cir_trace`, `transmute`, `static mut`, or `std::process::exit`.",
            "- Return a JSON object mapping each target anchor/hole ID (`fn_*` / `th*`) to valid Rust code (full `pub(crate) fn ...` or struct definition), OR return:",
            '  {"escalate": {"reason": "<why CIR/SCIR must change>", "module": "<module_name>"}}',
            "",
            "<requirements>",
            requirements.strip(),
            "</requirements>",
            "",
            "<shared_definitions>",
            preamble_text,
            "</shared_definitions>",
            "",
        ]
        if verified_domain_rs and verified_domain_rs.strip() and not selected_type_holes:
            parts.extend([
                "<verified_domain_types>",
                "```rust",
                verified_domain_rs.strip(),
                "```",
                "</verified_domain_types>",
                "",
            ])
        _render_hole_snippets(
            parts,
            skeleton_dir,
            selected_type_holes,
            marker_prefix="TYPE_HOLE",
            default_rel="src/domain.rs",
            context_lines=context_lines,
            header_fn=lambda th, rel: (
                f"### type_hole `{th['id']}` (type `{th.get('type_name', '')}`, file `{rel}`, "
                f"desc `{th.get('description', '')}`, req `{th.get('req', [])}`)"
            ),
        )
        _render_hole_snippets(
            parts,
            skeleton_dir,
            selected_fn_holes,
            marker_prefix="@fn_begin",
            default_rel="src/main.rs",
            context_lines=max(context_lines, 14),
            header_fn=lambda fh, rel: (
                f"### fn_hole `{fh['id']}` (`{fh.get('fqn', '')}`, file `{rel}`, "
                f"sig `{fh.get('signature', '')}`, req `{fh.get('req', [])}`, "
                f"o3_obligations `{json.dumps(o3_by_anchor.get(fh['id'], []))}`)"
            ),
        )
        parts.append("Reply with ONLY the JSON object.")
        return "\n".join(parts)

    parts = [
        "Fill ONLY the specified hole(s) (SeqHole in src/main.rs / src/<mod>.rs and/or TypeHole in src/domain.rs) in the generated Rust skeleton.",
        "Rules:",
        "- Return a JSON object mapping each hole id (`h*` / `th*`) to valid pure Rust code.",
        "- For SeqHoles: do NOT introduce synchronization, threads, channels, atomics, unsafe, `loop`/`while`, or `cir_trace`.",
        "- For TypeHoles (`src/domain.rs`): define a pure `pub struct <Name>` (with `Send + Sync + Clone + Default + 'static`, e.g. `#[derive(Clone, Debug, Default, PartialEq)]`) and pure `impl` methods ONLY; forbid Mutex/RwLock/Condvar/Semaphore/mpsc/Atomic*/thread::spawn/unsafe/cir_trace/unbounded loops.",
        "- If a hole CANNOT be implemented purely without changing the concurrency architecture "
        "(e.g. missing shared variable, lock, or channel in CIR), return an escalation JSON instead:",
        '  {"escalate": {"reason": "<why CIR must change>", "module": "<module_name>"}}',
        "",
        "<requirements>",
        requirements.strip(),
        "</requirements>",
        "",
    ]

    _render_hole_snippets(
        parts,
        skeleton_dir,
        selected_type_holes,
        marker_prefix="TYPE_HOLE",
        default_rel="src/domain.rs",
        context_lines=context_lines,
        header_fn=lambda th, rel: (
            f"### type_hole `{th['id']}` (type `{th.get('type_name', '')}`, file `{rel}`, "
            f"desc `{th.get('description', '')}`, req `{th.get('req', [])}`)"
        ),
    )
    _render_hole_snippets(
        parts,
        skeleton_dir,
        selected_holes,
        marker_prefix="HOLE",
        default_rel="src/main.rs",
        context_lines=context_lines,
        header_fn=lambda h, rel: (
            f"### hole `{h['id']}` (expected `{h.get('expected', '()')}`, file `{rel}`, "
            f"sid `{h.get('sid')}`, req `{h.get('req', [])}`)"
        ),
    )
    parts.append("Reply with ONLY the JSON object.")
    return "\n".join(parts)


def build_hole_repair_prompt(
    skeleton_dir: Path,
    requirements: str,
    offending_holes: list[str],
    current_fills: dict[str, str],
    violations: list[StaticViolation],
    *,
    context_lines: int = 8,
    verified_domain_rs: str | None = None,
) -> str:
    """Build a Loop B repair prompt targeting ONLY the offending hole(s)."""
    base = build_hole_fill_prompt(
        skeleton_dir,
        requirements,
        hole_ids=offending_holes,
        context_lines=context_lines,
        verified_domain_rs=verified_domain_rs,
    )
    relevant_violations = [
        v.as_dict() for v in violations if v.hole_id in offending_holes or v.hole_id is None
    ]
    current_subset = {hid: current_fills.get(hid, "") for hid in offending_holes}
    repair_block = [
        "",
        "<offending_holes>",
        json.dumps(offending_holes, ensure_ascii=False),
        "</offending_holes>",
        "",
        "<previous_hole_fills>",
        json.dumps(current_subset, ensure_ascii=False, indent=2),
        "</previous_hole_fills>",
        "",
        "<static_verification_violations>",
        json.dumps(relevant_violations, ensure_ascii=False, indent=2),
        "</static_verification_violations>",
        "",
        "Repair ONLY the listed offending hole(s). Return a JSON object containing ONLY "
        "those hole id(s), OR return "
        '{"escalate": {"reason": "...", "module": "..."}} if the CIR design itself must change.',
    ]
    return base + "\n" + "\n".join(repair_block)
