# ConcPlanVerify Repository Guidelines

## 1. Strict Git Tracking Hygiene (Tool-Only Repository)

This repository is strictly for the **ConcPlanVerify tool** (`src/concplan/`, Rust backends, developer/MCP scripts, Agent Skill, spec-only `benchmarks/` definitions, tool docs, examples, and core tests).

- **`benchmarks/`** — Public, specification-only concurrency benchmark definitions (natural language specifications + declarative interface/formal/behavioral constraints ONLY; **NEVER** put reference Rust solutions, generated LLM code, or experiment outputs in `benchmarks/`).

**NEVER commit or track non-tool, research, paper, or local files in Git:**

- `paper/` — Local manuscript / LaTeX / review materials (strictly gitignored).
- `eval/` — Local evaluation harnesses, ablation runners, and benchmark experiments (strictly gitignored).
- `experiments/`, `experimental/`, `results/`, `concplan-out/` — Local runs and outputs (strictly gitignored).
- `docs/review/` — Historical audit bundles/reports do NOT belong in this repository.
- `.env` or any file containing literal API keys, tokens, personal IPs, or local machine paths.
- Rust build caches (`backends/*/target/`).

Before staging or committing, ALWAYS verify `git status` and `git diff --cached --name-only` contain only core tool files and zero ignored/secret paths.

## 2. Core Boundaries

- **Core Python package (`src/concplan/`)**: MUST have zero imports from `eval/` and zero required third-party runtime dependencies (`pyproject.toml` `dependencies = []`).
- **Core tests (`tests/`)**: MUST run strictly offline with `PYTHONPATH="src:." CONCPLAN_RUN_LIVE_LLM_TESTS=0` and zero dependency on `eval/` or `paper/`.
- **Public scripts (`scripts/`)**: Keep minimal and purpose-built:
  - `scripts/setup_dev.py` — Developer environment setup & health check.
  - `scripts/install_mcp.py` — MCP server registration, live stdio verification, and Skill installation.
- **Agent delivery (`skills/concplan/SKILL.md`)**: Guides external coding agents to use the deterministic, zero-API-key MCP tools backed by the unified Rust workspace (`backends/concverify/`).
