"""NL-only example loader for ``examples/<name>``.

Discovers runnable ConcPlanVerify benchmarks and loads their free-form
natural-language specifications (``spec.md``) together with manifest metadata.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
DEFAULT_EXAMPLES_DIR = REPO / "examples"


@dataclass(frozen=True)
class ExampleTask:
    """One NL-only example discovered under ``examples/<name>``."""

    example_id: str
    directory: Path
    spec_md_path: Path
    metadata: dict[str, Any] = field(default_factory=dict)

    def load_spec_text(self) -> str:
        """Read the free-form natural-language specification from ``spec.md``."""
        if not self.spec_md_path.is_file():
            raise FileNotFoundError(f"spec.md not found for example {self.example_id}")
        return self.spec_md_path.read_text(encoding="utf-8")

    def as_summary(self) -> dict[str, Any]:
        return {
            "example_id": self.example_id,
            "has_spec_md": self.spec_md_path.is_file(),
            "spec_md_path": str(self.spec_md_path),
            "metadata": dict(self.metadata),
            "directory": str(self.directory),
        }


def _load_manifest_metadata(examples_dir: Path) -> dict[str, dict[str, Any]]:
    manifest_path = examples_dir / "MANIFEST.json"
    if not manifest_path.is_file():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for entry in data.get("examples") or []:
        if isinstance(entry, dict) and entry.get("example_id"):
            out[str(entry["example_id"])] = dict(entry)
    return out


def list_examples(examples_dir: Path | str | None = None) -> list[ExampleTask]:
    """Discover all NL-only examples (``spec.md``) under ``examples/<name>``."""
    root = Path(examples_dir).expanduser().resolve() if examples_dir else DEFAULT_EXAMPLES_DIR
    if not root.is_dir():
        return []
    manifest_meta = _load_manifest_metadata(root)
    examples: list[ExampleTask] = []
    for ex_dir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        spec_p = ex_dir / "spec.md"
        if not spec_p.is_file():
            continue
        meta: dict[str, Any] = dict(manifest_meta.get(ex_dir.name) or {})
        examples.append(
            ExampleTask(
                example_id=ex_dir.name,
                directory=ex_dir,
                spec_md_path=spec_p,
                metadata=meta,
            )
        )
    return examples


def load_example(
    example_id: str,
    examples_dir: Path | str | None = None,
) -> ExampleTask:
    """Look up one example by ``example_id``."""
    normalized = example_id.strip().replace("\\", "/").strip("/")
    for ex in list_examples(examples_dir):
        if ex.example_id == normalized:
            return ex
    raise KeyError(f"example not found: {example_id!r}")


def examples_summary(examples_dir: Path | str | None = None) -> dict[str, Any]:
    """Return a JSON-serializable summary of all NL-only examples."""
    examples = list_examples(examples_dir)
    return {
        "schema": "concir-examples-summary/2",
        "total": len(examples),
        "examples": [ex.as_summary() for ex in examples],
    }
