"""Markdown & Mermaid validation plus deterministic fallback rendering for `plan.md`."""

from __future__ import annotations

import re
from typing import Any

from .models import IntentContract, ProofSummary

_MERMAID_BLOCK_RE = re.compile(r"```mermaid\s*\r?\n(.*?)```", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<(?:br|b|i|div|span|details|summary|p|hr|table|tr|td|th)\b", re.IGNORECASE)
_SUPPORTED_HEADERS = ("flowchart ", "graph ", "sequencediagram", "statediagram", "classdiagram")


def validate_plan_markdown(md_text: str) -> list[str]:
    """Return a list of structural/Mermaid syntax errors for LLM-authored ``plan.md``."""
    errors: list[str] = []
    stripped = (md_text or "").strip()
    if not stripped:
        return ["plan.md is empty"]
    if _HTML_TAG_RE.search(stripped):
        errors.append("plan.md must be pure Markdown with zero HTML tags")

    blocks = _MERMAID_BLOCK_RE.findall(stripped)
    if not blocks:
        errors.append("plan.md must contain at least one fenced ```mermaid diagram block")
        return errors

    for idx, block in enumerate(blocks, start=1):
        lines = [line.strip() for line in block.splitlines() if line.strip() and not line.strip().startswith("%%")]
        if not lines:
            errors.append(f"mermaid block #{idx} is empty")
            continue
        header_low = lines[0].lower()
        if not any(header_low.startswith(h) for h in _SUPPORTED_HEADERS):
            errors.append(f"mermaid block #{idx} has unsupported diagram type header: {lines[0]!r}")
        for lnum, line in enumerate(lines, start=1):
            if line.count('"') % 2 != 0:
                errors.append(f"mermaid block #{idx} line {lnum} has unbalanced double quotes")
    return errors


def _clean_label(text: str) -> str:
    return text.replace('"', "'").replace("<", "(").replace(">", ")").strip()


def render_fallback_plan_markdown(
    *,
    nl_spec: str,
    intent: IntentContract,
    scir: dict[str, Any],
    proof: ProofSummary,
    contract_explanation: dict[str, Any] | None = None,
    revision_history: list[str] | None = None,
    plan_dir: str | None = None,
) -> str:
    """Deterministic fallback renderer used only if LLM blueprint generation fails syntax checks."""
    lines = [
        f"# Concurrency Design Plan: {intent.title}",
        "",
        intent.summary or nl_spec.strip(),
        "",
    ]
    if revision_history:
        lines.append("## Revision Summary")
        lines.append("")
        for idx, rev in enumerate(revision_history, start=1):
            lines.append(f"- Revision {idx}: {rev}")
        lines.append("")

    exp_by_id = {
        str(p.get("id")): p
        for p in ((contract_explanation or {}).get("properties") or [])
        if isinstance(p, dict) and p.get("id")
    }
    lines += [
        "## 1. Goals & Formal Verification Scorecard",
        "",
        f"- **UniPN Status**: `{proof.status}` (`complete={proof.complete}`, `states={proof.states_explored}`, `transitions={proof.transitions_explored}`, `por_enabled={proof.por_enabled}`)",
        "",
        "| Goal | Category | Scope | Formal Explanation |",
        "| --- | --- | --- | --- |",
    ]
    for g in intent.goals:
        scope_label = "Verified" if g.verifiable else "Deferred Sequential"
        matched_expl = "; ".join(
            str(p.get("explanation") or "")
            for p in exp_by_id.values()
            if g.id in (p.get("req") or [])
        ) or g.description
        lines.append(f"| `{g.id}` | `{g.category}` | {scope_label} | {matched_expl} |")

    lines += [
        "",
        "## 2. Scope Boundaries & Explicit Assumptions",
        "",
        "### Formally Verified Concurrency Scope",
    ]
    for item in intent.scope.verified_concurrency or ["Deadlock freedom and lock discipline"]:
        lines.append(f"- {item}")
    lines += ["", "### Deferred Sequential Scope (@fn_begin & TypeHole)"]
    for item in intent.scope.deferred_sequential:
        lines.append(f"- `{item.get('name', 'hole')}` ({item.get('kind', 'fn_body')}): {item.get('description', '')}")
    if not intent.scope.deferred_sequential:
        lines.append("- None")

    lines += [
        "",
        "### Explicit Default Assumptions",
        "",
        "| ID | Dimension | Adopted Default | Rationale | Override Hint |",
        "| --- | --- | --- | --- | --- |",
    ]
    for a in intent.assumptions:
        lines.append(
            f"| `{a.id}` | `{a.dimension}` | {a.assumption} | {a.rationale or '-'} | {a.override_hint or '-'} |"
        )

    if intent.subtasks:
        lines += [
            "",
            "### Subtask Decomposition & Stepwise Refinement Plan",
            "",
            "| Subtask | Kind | Targets | Intra-Task Logic | Inter-Task Protocol | Status |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for st in intent.subtasks:
            targets = ", ".join(st.target_types + st.target_functions) or "-"
            model_status = (
                f"Model-Verified (`{proof.status}`; pre-codegen)"
                if str(proof.status).upper() == "PASS" and proof.complete
                else f"Model-Unverified (`{proof.status}`; pre-codegen)"
            )
            lines.append(
                f"| `{st.id}` ({st.title}) | `{st.kind}` | `{targets}` | "
                f"{st.intra_task_logic or '-'} | {st.inter_task_protocol or '-'} | {model_status} |"
            )

    lines += [
        "",
        "## 3. Logical Concurrency Architecture",
        "",
        "```mermaid",
        "flowchart LR",
        '    ENTRY["main (entry)"]',
    ]
    for mod in scir.get("modules") or []:
        mname = str(mod.get("name") or "main")
        prot_map = {str(p.get("var")): str(p.get("lock")) for p in (mod.get("protection") or []) if isinstance(p, dict)}
        for fn in mod.get("functions") or []:
            fname = str(fn.get("name") or "")
            if fname and fname != "main":
                nid = re.sub(r"[^A-Za-z0-9_]", "_", f"fn_{mname}_{fname}")
                lines.append(f'    {nid}["{_clean_label(mname + "::" + fname)}"]')
                lines.append(f"    ENTRY --> {nid}")
        for res in mod.get("resources") or []:
            rname = str(res.get("name") or "")
            rtype = str(res.get("type") or res.get("kind") or "Resource")
            if not rname:
                continue
            rid = re.sub(r"[^A-Za-z0-9_]", "_", f"res_{mname}_{rname}")
            if rname in prot_map:
                lid = re.sub(r"[^A-Za-z0-9_]", "_", f"res_{mname}_{prot_map[rname]}")
                lines.append(f'    {rid}["{_clean_label(rname + ": " + rtype)}"]')
                lines.append(f'    {lid} -- "guards" --> {rid}')
            else:
                lines.append(f'    {rid}["{_clean_label(rname + ": " + rtype)}"]')
    lines += [
        "```",
        "",
        "## 4. Review Actions",
        "",
        f"- Approve & Build Safe Rust (`Stage 3-4`): `concplan build --plan {plan_dir or '<plan_dir>'} --approve`",
        f'- Revise in Natural Language: `concplan plan --from {plan_dir or "<plan_dir>"} --revise "<describe change>"`',
        "",
    ]
    return "\n".join(lines)
