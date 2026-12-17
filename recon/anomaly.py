"""Unsupervised anomaly layer on top of the deterministic rules.

Rules catch the leak patterns we already know. Isolation Forest surfaces the ones we do not have
a rule for yet (e.g. a charge refunded in many small slices at night). Each flag ships with its
main driver so an analyst can understand it without reading model internals.
"""

from __future__ import annotations

import duckdb
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

LOCAL_UTC_OFFSET_HOURS = -3
CONTAMINATION = 0.005
SEED = 42

FEATURE_SQL = f"""
with charges as (
    select * from fct_reconciliation where event_type = 'charge'
),
refunds as (
    select
        source_charge_id                                                     as gateway_event_id,
        count(*)                                                             as refund_count,
        sum(amount)                                                          as refunded_amount,
        count(*) filter (
            where hour(created_at_utc + to_hours({LOCAL_UTC_OFFSET_HOURS})) between 0 and 5
        )                                                                    as night_refunds,
        (epoch(max(created_at_utc)) - epoch(min(created_at_utc))) / 3600.0   as refund_span_hours
    from fct_reconciliation
    where event_type = 'refund'
    group by 1
)
select
    c.gateway_event_id,
    c.customer_id,
    c.created_at_utc,
    c.amount,
    ln(c.amount)                                                             as log_amount,
    hour(c.created_at_utc + to_hours({LOCAL_UTC_OFFSET_HOURS}))              as local_hour,
    coalesce(r.refund_count, 0)                                              as refund_count,
    coalesce(r.refunded_amount / c.amount, 0)                                as refund_ratio,
    coalesce(r.night_refunds / r.refund_count, 0)                            as night_refund_share,
    coalesce(r.refund_span_hours, 0)                                         as refund_span_hours,
    coalesce(c.fee_variance / c.amount, 0)                                   as fee_variance_pct,
    c.settlement_lag_hours
from charges as c
left join refunds as r using (gateway_event_id)
"""

FEATURES = [
    "log_amount",
    "hour_sin",
    "hour_cos",
    "refund_count",
    "refund_ratio",
    "night_refund_share",
    "refund_span_hours",
    "fee_variance_pct",
    "settlement_lag_hours",
]


def build_features(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    df = con.execute(FEATURE_SQL).df()
    angle = 2 * np.pi * df["local_hour"] / 24
    df["hour_sin"], df["hour_cos"] = np.sin(angle), np.cos(angle)
    df["settlement_lag_hours"] = df["settlement_lag_hours"].fillna(df["settlement_lag_hours"].median())
    df[FEATURES] = df[FEATURES].astype(float)
    return df


def _main_driver(x: pd.DataFrame) -> pd.Series:
    """Feature with the largest robust z-score (|x - median| / IQR) per row."""
    med = x.median()
    iqr = (x.quantile(0.75) - x.quantile(0.25)).replace(0, np.nan)
    iqr = iqr.fillna(x.std().replace(0, 1))
    z = ((x - med) / iqr).abs()
    return z.idxmax(axis=1)


def score(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    df = build_features(con)
    model = IsolationForest(n_estimators=300, contamination=CONTAMINATION, random_state=SEED, n_jobs=-1)
    model.fit(df[FEATURES])
    df["anomaly_score"] = -model.score_samples(df[FEATURES])  # higher = more anomalous
    df["is_anomaly"] = model.predict(df[FEATURES]) == -1
    df["anomaly_rank"] = df["anomaly_score"].rank(ascending=False, method="first").astype(int)
    df["main_driver"] = _main_driver(df[FEATURES])
    return df.sort_values("anomaly_rank")


def run(warehouse: str) -> pd.DataFrame:
    with duckdb.connect(warehouse) as con:
        scored = score(con)
        con.register("scored_df", scored)
        con.execute("create or replace table ml_anomaly_scores as select * from scored_df")
    return scored
