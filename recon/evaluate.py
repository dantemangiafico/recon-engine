"""Measure detection quality against the injected ground truth.

Rules are scored per error type (precision / recall). The ML layer is scored on the pattern it is
meant to catch (fragmented refunds) and on how many of its flags are real injected errors.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path

import duckdb
import pandas as pd

RULE_TYPES = [
    "duplicate_charge",
    "settlement_without_invoice",
    "fee_overcharge",
    "missing_settlement",
    "expired_chargeback",
]
ML_TYPE = "fragmented_refund"


@dataclass
class Score:
    error_type: str
    detector: str
    injected: int
    flagged: int
    true_positives: int
    precision: float
    recall: float
    injected_impact_usd: float
    detected_impact_usd: float


def _score(error_type: str, detector: str, truth: pd.DataFrame, flagged: set[str]) -> Score:
    expected = truth[truth["error_type"] == error_type]
    hit = expected["gateway_event_id"].isin(flagged)
    tp = int(hit.sum())
    return Score(
        error_type=error_type,
        detector=detector,
        injected=len(expected),
        flagged=len(flagged),
        true_positives=tp,
        precision=round(tp / len(flagged), 4) if flagged else 0.0,
        recall=round(tp / len(expected), 4) if len(expected) else 1.0,
        injected_impact_usd=round(float(expected["impact_usd"].sum()), 2),
        detected_impact_usd=round(float(expected.loc[hit, "impact_usd"].sum()), 2),
    )


def evaluate(warehouse: str, ground_truth: Path) -> dict:
    truth = pd.read_csv(ground_truth)
    with duckdb.connect(warehouse) as con:
        disc = con.execute("select discrepancy_type, gateway_event_id, is_material from fct_discrepancies").df()
        ml = con.execute("select gateway_event_id from ml_anomaly_scores where is_anomaly").df()
        noise = con.execute(
            """
            select discrepancy_type, count(*) as n
            from fct_discrepancies
            where discrepancy_type not in ({})
            group by 1
        """.format(", ".join(f"'{t}'" for t in RULE_TYPES))
        ).df()

    scores = [
        _score(t, "rule", truth, set(disc.loc[disc["discrepancy_type"] == t, "gateway_event_id"])) for t in RULE_TYPES
    ]
    ml_flags = set(ml["gateway_event_id"])
    scores.append(_score(ML_TYPE, "isolation_forest", truth, ml_flags))

    all_truth = set(truth["gateway_event_id"])
    rule_flags = set(disc["gateway_event_id"].dropna())
    return {
        "scores": [asdict(s) for s in scores],
        "ml_flags_that_are_injected_errors": round(len(ml_flags & all_truth) / max(len(ml_flags), 1), 4),
        "rule_queue_size": len(disc),
        "rule_queue_material": int(disc["is_material"].sum()),
        "rule_false_positives": len(rule_flags - all_truth),
        "other_findings": dict(zip(noise["discrepancy_type"], noise["n"].astype(int), strict=True)),
        "injected_errors": len(truth),
        "injected_impact_usd": round(float(truth["impact_usd"].sum()), 2),
        "detected_impact_usd": round(sum(s.detected_impact_usd for s in scores), 2),
    }


def to_markdown(report: dict) -> str:
    rows = [
        "| Tipo de error | Detector | Inyectados | Detectados (TP) | Precisión | Recall | Impacto detectado (USD) |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for s in report["scores"]:
        rows.append(
            f"| `{s['error_type']}` | {s['detector']} | {s['injected']:,} | {s['true_positives']:,} "
            f"| {s['precision']:.1%} | {s['recall']:.1%} | {s['detected_impact_usd']:,.2f} |"
        )
    coverage = report["detected_impact_usd"] / max(report["injected_impact_usd"], 1)
    rows += [
        "",
        f"- Impacto inyectado: **USD {report['injected_impact_usd']:,.2f}** · "
        f"detectado: **USD {report['detected_impact_usd']:,.2f}** ({coverage:.1%})",
        f"- Cola de revisión: {report['rule_queue_size']:,} hallazgos, "
        f"{report['rule_queue_material']:,} materiales · "
        f"falsos positivos de reglas: {report['rule_false_positives']:,}",
        f"- Flags del Isolation Forest que son errores reales: {report['ml_flags_that_are_injected_errors']:.1%}",
    ]
    return "\n".join(rows) + "\n"


def run(warehouse: str, ground_truth: Path, out_dir: Path, min_recall: float | None = None) -> dict:
    report = evaluate(warehouse, ground_truth)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "evaluation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (out_dir / "evaluation.md").write_text(to_markdown(report), encoding="utf-8")
    if min_recall is not None:
        failing = [s for s in report["scores"] if s["recall"] < min_recall]
        if failing:
            names = ", ".join(f"{s['error_type']}={s['recall']:.1%}" for s in failing)
            raise SystemExit(f"Quality gate failed (recall < {min_recall:.0%}): {names}")
    return report
