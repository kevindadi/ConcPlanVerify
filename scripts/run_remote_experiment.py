"""CLI entry point for resilient remote-server ConcPlanVerify experiments.

Supports both ``responses`` and ``anthropic`` (plus ``chat_completions``) protocols
configured exclusively via environment variable names — never hardcoded secrets.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from concplan.eval.remote_runner import (
    RemoteExperimentConfig,
    RemoteModelSpec,
    RetryConfig,
    TimeoutConfig,
    execute_single_cell_worker,
    run_experiment,
)


def _default_run_id() -> str:
    return "remote-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _parse_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [p.strip() for p in raw.split(",") if p.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Run resilient multi-protocol ConcPlanVerify experiments.")
    p.add_argument("--config", help="Path to remote experiment JSON config (env var names only).")
    p.add_argument("--env-file", help="Path to local server .env file (never uploaded or committed).")
    p.add_argument("--out-dir", help="Output directory for run logs, events, checkpoints, and results.")
    p.add_argument("--run-id", help="Explicit run identifier (defaults to UTC timestamp).")
    p.add_argument("--base-url-env", help="Override env var name holding shared API base URL.")
    p.add_argument("--api-key-env", help="Override env var name holding shared API key.")
    p.add_argument(
        "--model-spec",
        action="append",
        default=[],
        help="Repeatable alias:MODEL_ENV_VAR:protocol[:auth_mode] override.",
    )
    p.add_argument("--models", help="Comma-separated filter of model aliases from config.")
    p.add_argument("--arms", help="Comma-separated arm IDs (e.g. A0_direct_gen,A5_v8_full).")
    p.add_argument("--tasks", help="Comma-separated task IDs filter.")
    p.add_argument("--task-suite", choices=("r4_fixtures", "r3_fixtures", "v8_examples"))
    p.add_argument("--reps", type=int, help="Repetitions per (task, model, arm).")
    p.add_argument("--request-timeout", type=float, help="Per-HTTP-request timeout in seconds.")
    p.add_argument("--total-timeout", type=float, help="Cumulative timeout across retries in seconds.")
    p.add_argument("--cell-timeout", type=float, help="Hard subprocess wall-clock timeout per cell.")
    p.add_argument("--max-retries", type=int, help="Max HTTP retries on retryable errors.")
    p.add_argument("--dry-run", action="store_true", help="Check config/env/binaries/disk and emit manifest only.")
    p.add_argument("--preflight-only", action="store_true", help="Run preflight including 1 minimal ping per model.")
    p.add_argument("--resume", action="store_true", help="Skip cells with existing record.json.")
    p.add_argument("--retry-failed", action="store_true", help="With --resume, re-run retryable failed cells.")
    p.add_argument("--worker-cell", help=argparse.SUPPRESS)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.worker_cell:
        return execute_single_cell_worker(args.worker_cell)

    cfg = (
        RemoteExperimentConfig.from_json_file(args.config)
        if args.config
        else RemoteExperimentConfig()
    )
    if args.base_url_env:
        cfg = replace(cfg, base_url_env=args.base_url_env)
    if args.api_key_env:
        cfg = replace(cfg, api_key_env=args.api_key_env)
    if args.model_spec:
        cfg = replace(cfg, models=tuple(RemoteModelSpec.parse_cli_spec(s) for s in args.model_spec))
    if args.models:
        wanted = set(_parse_csv(args.models))
        cfg = replace(cfg, models=tuple(m for m in cfg.models if m.alias in wanted))
    if args.arms:
        cfg = replace(cfg, arms=tuple(_parse_csv(args.arms)))
    if args.tasks:
        cfg = replace(cfg, task_ids=tuple(_parse_csv(args.tasks)))
    if args.task_suite:
        cfg = replace(cfg, task_suite=args.task_suite)
    if args.reps is not None:
        cfg = replace(cfg, reps=max(1, args.reps))

    t_cfg = TimeoutConfig(
        request_timeout_s=args.request_timeout if args.request_timeout is not None else cfg.timeouts.request_timeout_s,
        total_request_timeout_s=args.total_timeout if args.total_timeout is not None else cfg.timeouts.total_request_timeout_s,
        cell_timeout_s=args.cell_timeout if args.cell_timeout is not None else cfg.timeouts.cell_timeout_s,
        concir_timeout_s=cfg.timeouts.concir_timeout_s,
    )
    r_cfg = RetryConfig(
        max_retries=args.max_retries if args.max_retries is not None else cfg.retries.max_retries,
        backoff_base_s=cfg.retries.backoff_base_s,
        backoff_max_s=cfg.retries.backoff_max_s,
        max_intent_rounds=cfg.retries.max_intent_rounds,
        max_scir_rounds=cfg.retries.max_scir_rounds,
    )
    cfg = replace(cfg, timeouts=t_cfg, retries=r_cfg)

    if not cfg.models:
        print("ERROR: no models configured; pass --config or --model-spec alias:ENV_VAR:protocol[:auth_mode]", file=sys.stderr)
        return 2

    run_id = args.run_id or _default_run_id()
    out_dir = Path(args.out_dir) if args.out_dir else (Path("results") / "remote" / run_id)
    env_file = Path(args.env_file) if args.env_file else (Path(".env") if Path(".env").is_file() else None)

    summary = run_experiment(
        cfg,
        out_dir=out_dir,
        run_id=run_id,
        env_file=env_file,
        dry_run=args.dry_run,
        preflight_only=args.preflight_only,
        resume=args.resume,
        retry_failed=args.retry_failed,
        worker_script=Path(__file__).resolve(),
    )
    status = summary.get("status")
    if status in {"completed", "dry_run", "preflight_ok"}:
        return 0
    if status == "interrupted_resumable":
        return 130
    return 1


if __name__ == "__main__":
    sys.exit(main())
