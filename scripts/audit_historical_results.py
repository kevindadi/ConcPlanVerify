#!/usr/bin/env python3
"""Export sanitized historical audit JSON and CSV (Section 4)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from concplan.eval.historical_audit import export_historical_audit_files, run_historical_audit  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "docs" / "review" / "r1_evidence",
        help="Destination directory for historical_audit.json and historical_audit_summary.csv.",
    )
    args = ap.parse_args()
    paths = export_historical_audit_files(args.out_dir, repo_root=ROOT)
    audit = run_historical_audit(repo_root=ROOT)
    print(
        json.dumps(
            {
                "json": str(paths["json"]),
                "csv": str(paths["csv"]),
                "all_identity_checks_ok": audit["all_identity_checks_ok"],
                "all_reconciliations_ok": audit["all_reconciliations_ok"],
                "batches": list(audit["batches"].keys()),
            },
            indent=2,
        )
    )
    if not (audit["all_identity_checks_ok"] and audit["all_reconciliations_ok"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
