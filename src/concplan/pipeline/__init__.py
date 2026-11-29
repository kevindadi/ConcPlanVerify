"""End-to-end verification pipeline, Plan -> Build execution, and NL example discovery."""

from .e2e import build_approved_plan, run_e2e_pipeline
from .examples import (
    DEFAULT_EXAMPLES_DIR,
    ExampleTask,
    examples_summary,
    list_examples,
    load_example,
)
from .fill_prompts import build_hole_fill_prompt, build_hole_repair_prompt, parse_hole_reply
from .manifest import E2EResult, EscalationEvent, build_traceability_manifest

__all__ = [
    "DEFAULT_EXAMPLES_DIR",
    "E2EResult",
    "EscalationEvent",
    "ExampleTask",
    "build_approved_plan",
    "build_hole_fill_prompt",
    "build_hole_repair_prompt",
    "build_traceability_manifest",
    "examples_summary",
    "list_examples",
    "load_example",
    "parse_hole_reply",
    "run_e2e_pipeline",
]
