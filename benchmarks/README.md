# ConcPlanVerify Specification-Only Benchmarks

This directory hosts two complementary, Git-tracked, **zero-code** concurrent Rust construction benchmarks. Neither suite contains reference solutions, starter Rust files, generated LLM outputs, or evaluation scripts—only declarative JSON specifications, schemas, domain-transfer vocabularies, and documentation.

## Two-Tier Suite Overview

| Tier | Suite | Scale | Tasks | Focus | Spec Format |
|---|---|---|---|---|---|
| Tier 1 | [`nl_concbench/`](nl_concbench/README.md) | Single-file micro-patterns (~30–120 LOC) | 12 standalone specs | Individual concurrency primitives & core SMT invariants | `nl-concbench/1` |
| Tier 2 | [`sys_concbench/`](sys_concbench/README.md) | Multi-module systems (~250–650 LOC, 4 modules + `src/main.rs`) | 4 base systems × 4 business variants = 16 specs | CWE-driven concurrent systems, cross-module interactions, anti-spoiler PRD specs | `sys-concbench-base/1` + `sys-concbench-variant/1` |

## Zero-Code Git Policy

Per repository hygiene rules in `AGENTS.md`:
- `benchmarks/` stores **only** `.json` and `.md` files.
- No `.rs`, `.toml`, `.py`, `.sh`, or `.ps1` files, and no embedded Rust implementation bodies are permitted anywhere under `benchmarks/`.
- Models under test synthesize complete `#![forbid(unsafe_code)]` Safe Rust crates with zero external dependencies from scratch.

## Offline Validation Commands

```bash
# Validate Tier 1 (NL-ConcBench)
PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0 python -B -X utf8 -m unittest tests/test_benchmarks_schema.py -v

# Validate Tier 2 (Sys-ConcBench: schema, zero-code gate, anti-spoiler lint, AST cross-check, optional live concverify SSoT check)
PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0 python -B -X utf8 -m unittest tests/test_sys_concbench_schema.py -v
```
