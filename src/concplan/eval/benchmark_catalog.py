"""Separated benchmark catalogs for v8 examples (6) and historical tasks (24)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PROMPT_TRANSFORM_VERSION = "v8-nl-spec-preserve-r1"


def _repo_root(repo_root: Path | str | None = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    return Path(__file__).resolve().parents[3]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _git_show_optional(repo: Path, spec: str) -> str | None:
    proc = subprocess.run(
        ["git", "show", spec],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout


@dataclass(frozen=True)
class BenchmarkCatalogEntry:
    catalog_id: str
    task_id: str
    family: str
    tier: str
    source_kind: str
    source_ref: str
    complexity: dict[str, Any]
    overlap_with_v8_examples: list[str]
    public_visibility: str
    contamination_claim: str
    reference_cir_visibility: str
    frozen_contract_visibility: str
    prompt_transform_version: str
    requirements_sha256: str | None
    contract_sha256: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "catalog_id": self.catalog_id,
            "task_id": self.task_id,
            "family": self.family,
            "tier": self.tier,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "complexity": dict(self.complexity),
            "overlap_with_v8_examples": list(self.overlap_with_v8_examples),
            "public_visibility": self.public_visibility,
            "contamination_claim": self.contamination_claim,
            "reference_cir_visibility": self.reference_cir_visibility,
            "frozen_contract_visibility": self.frozen_contract_visibility,
            "prompt_transform_version": self.prompt_transform_version,
            "requirements_sha256": self.requirements_sha256,
            "contract_sha256": self.contract_sha256,
        }


def load_v8_examples_catalog(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Load the 6 native v8 free-text examples (never conflated with the 24 historical tasks)."""
    repo = _repo_root(repo_root)
    manifest_path = repo / "examples" / "MANIFEST.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries: list[dict[str, Any]] = []
    for item in manifest.get("examples", []) or []:
        ex_id = str(item["example_id"])
        spec_file = repo / "examples" / ex_id / str(item.get("spec_file") or "spec.md")
        req_text = spec_file.read_text(encoding="utf-8") if spec_file.is_file() else ""
        entry = BenchmarkCatalogEntry(
            catalog_id="v8_examples",
            task_id=ex_id,
            family=str(item.get("domain") or "v8_example"),
            tier="v8_example",
            source_kind="v8_native_workspace",
            source_ref=f"examples/{ex_id}/spec.md",
            complexity={"line_count": len(req_text.splitlines()), "char_count": len(req_text)},
            overlap_with_v8_examples=[ex_id],
            public_visibility="public_repo_example",
            contamination_claim="unknown_cannot_claim_contamination_free",
            reference_cir_visibility="not_applicable_nl_only",
            frozen_contract_visibility="evaluator_only_if_supplied",
            prompt_transform_version=PROMPT_TRANSFORM_VERSION,
            requirements_sha256=_sha256_text(req_text) if req_text else None,
            contract_sha256=None,
        )
        entries.append(entry.as_dict())

    return {
        "schema": "concir-benchmark-catalog/1",
        "catalog_id": "v8_examples",
        "is_historical_24_reproduction": False,
        "count": len(entries),
        "mode": manifest.get("mode"),
        "tasks": entries,
    }


def load_historical_24_catalog(
    *,
    git_ref: str = "0ddc21bba",
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Load metadata for the 24 historical tasks from ``0ddc21bba:benchmarks/GENERATION_MANIFEST.json``."""
    repo = _repo_root(repo_root)
    raw_manifest = _git_show_optional(repo, f"{git_ref}:benchmarks/GENERATION_MANIFEST.json")
    if raw_manifest is None:
        raise FileNotFoundError(f"missing {git_ref}:benchmarks/GENERATION_MANIFEST.json")
    manifest = json.loads(raw_manifest)

    v8_ex_ids = {
        str(e["example_id"])
        for e in (json.loads((repo / "examples" / "MANIFEST.json").read_text(encoding="utf-8")).get("examples") or [])
    }

    entries: list[dict[str, Any]] = []
    for t in manifest.get("tasks", []) or []:
        if not isinstance(t, dict):
            continue
        task_id = str(t["task"])
        family = str(t.get("family") or task_id.split("/", 1)[0])
        case = str(t.get("case") or task_id.split("/", 1)[-1])
        req_md = _git_show_optional(repo, f"{git_ref}:benchmarks/families/{family}/{case}/generation_input/REQUIREMENTS.md")
        overlap = sorted(ex for ex in v8_ex_ids if ex in case or case in ex)
        entry = BenchmarkCatalogEntry(
            catalog_id="historical_24_tasks",
            task_id=task_id,
            family=family,
            tier=str(t.get("tier") or "unknown"),
            source_kind="historical_git_benchmark",
            source_ref=f"{git_ref}:benchmarks/families/{family}/{case}",
            complexity={
                "requirements": t.get("requirements"),
                "unverifiable": t.get("unverifiable"),
                "properties": t.get("properties"),
                "preserved": t.get("preserved"),
                "threads": t.get("threads"),
                "resources": t.get("resources"),
                "shape": t.get("shape"),
                "states": t.get("states"),
            },
            overlap_with_v8_examples=overlap,
            public_visibility="historical_git_commit_and_anonymous_artifact",
            contamination_claim="unknown_cannot_claim_contamination_free",
            reference_cir_visibility="evaluator_only",
            frozen_contract_visibility="evaluator_only",
            prompt_transform_version=PROMPT_TRANSFORM_VERSION,
            requirements_sha256=t.get("requirements_sha256") or (_sha256_text(req_md) if req_md else None),
            contract_sha256=t.get("contract_sha256"),
        )
        entries.append(entry.as_dict())

    return {
        "schema": "concir-benchmark-catalog/1",
        "catalog_id": "historical_24_tasks",
        "git_ref": git_ref,
        "is_v8_examples": False,
        "count": len(entries),
        "families": manifest.get("families"),
        "tiers": manifest.get("tiers"),
        "tasks": entries,
    }
