"""End-to-end pipeline: generate -> dbt build (models + tests) -> anomaly scoring -> evaluation."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from dbt.cli.main import dbtRunner

from recon import anomaly, evaluate
from recon.generate import GeneratorConfig, generate

ROOT = Path(__file__).resolve().parent
RAW_DIR = ROOT / "data" / "raw"
WAREHOUSE = ROOT / "data" / "warehouse.duckdb"
DBT_DIR = ROOT / "dbt"
REPORTS_DIR = ROOT / "reports"


def _step(name: str):
    print(f"\n==> {name}", flush=True)
    return time.perf_counter()


def _done(t0: float) -> None:
    print(f"    ok ({time.perf_counter() - t0:.1f}s)", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n-charges", type=int, default=GeneratorConfig.n_charges)
    parser.add_argument("--seed", type=int, default=GeneratorConfig.seed)
    parser.add_argument("--skip-generate", action="store_true", help="reuse data/raw")
    parser.add_argument("--min-recall", type=float, default=None, help="fail if any detector is below it")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    os.environ["RECON_RAW_DIR"] = RAW_DIR.as_posix()
    os.environ["RECON_WAREHOUSE"] = WAREHOUSE.as_posix()

    if not args.skip_generate:
        t0 = _step(f"Generating synthetic data ({args.n_charges:,} charges)")
        stats = generate(GeneratorConfig(n_charges=args.n_charges, seed=args.seed), RAW_DIR)
        print("    " + ", ".join(f"{k}={v:,}" for k, v in stats.items()))
        _done(t0)

    t0 = _step("dbt build (seeds, models, data tests)")
    result = dbtRunner().invoke(["build", "--project-dir", str(DBT_DIR), "--profiles-dir", str(DBT_DIR), "--quiet"])
    if not result.success:
        sys.exit("dbt build failed")
    _done(t0)

    t0 = _step("Isolation Forest anomaly scoring")
    scored = anomaly.run(WAREHOUSE.as_posix())
    print(f"    {int(scored['is_anomaly'].sum()):,} anomalies out of {len(scored):,} charges")
    _done(t0)

    t0 = _step("Evaluating against ground truth")
    report = evaluate.run(WAREHOUSE.as_posix(), RAW_DIR / "_ground_truth.csv", REPORTS_DIR, args.min_recall)
    print(evaluate.to_markdown(report))
    _done(t0)


if __name__ == "__main__":
    main()
