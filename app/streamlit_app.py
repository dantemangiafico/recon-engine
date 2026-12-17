"""Finance review console: KPIs, leakage trend, prioritised review queue and ML anomalies."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pandas as pd
import plotly.express as px
import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
WAREHOUSE = ROOT / "data" / "warehouse.duckdb"
EVALUATION = ROOT / "reports" / "evaluation.json"

TYPE_LABELS = {
    "duplicate_charge": "Cobro duplicado",
    "settlement_without_invoice": "Liquidación sin factura",
    "fee_overcharge": "Comisión sobre contrato",
    "missing_settlement": "Liquidación faltante",
    "settlement_amount_mismatch": "Diferencia de importe",
    "expired_chargeback": "Contracargo vencido",
    "unexplained_bank_movement": "Movimiento bancario sin origen",
}

st.set_page_config(page_title="Recon Engine", layout="wide")


@st.cache_data(show_spinner=False)
def query(sql: str) -> pd.DataFrame:
    with duckdb.connect(str(WAREHOUSE), read_only=True) as con:
        return con.execute(sql).df()


if not WAREHOUSE.exists():
    st.error("No existe data/warehouse.duckdb. Corré primero: `python run_pipeline.py`")
    st.stop()

st.title("Motor de conciliación y detección de fugas")
st.caption("Pasarela de pagos ↔ banco ↔ facturación · datos sintéticos 2026")

kpi = query("""
    select
        count(*)                                                    as events,
        count(*) filter (where settlement_status = 'settled')       as settled,
        count(*) filter (where settlement_status = 'in_transit')    as in_transit,
        sum(amount) filter (where event_type = 'charge')            as gross_volume
    from fct_reconciliation
""").iloc[0]
leak = query("""
    select count(*) as n, coalesce(sum(impact_usd), 0) as usd,
           count(*) filter (where is_material) as material
    from fct_discrepancies
""").iloc[0]

c1, c2, c3, c4 = st.columns(4)
c1.metric("Eventos conciliados", f"{kpi.settled / kpi.events:.2%}", f"{int(kpi.events):,} eventos", delta_color="off")
c2.metric("Volumen cobrado", f"USD {kpi.gross_volume / 1e6:,.1f} M")
c3.metric("Fuga detectada", f"USD {leak.usd:,.0f}", f"{leak.usd / kpi.gross_volume:.2%} del volumen", delta_color="off")
c4.metric(
    "Hallazgos materiales",
    f"{int(leak.material):,}",
    f"{int(kpi.in_transit):,} en tránsito (no alertados)",
    delta_color="off",
)

tab_queue, tab_trend, tab_ml, tab_quality = st.tabs(
    ["Cola de revisión", "Tendencia mensual", "Anomalías (ML)", "Calidad del modelo"]
)

with tab_queue:
    disc = query("select * from fct_discrepancies order by priority_rank")
    disc["tipo"] = disc["discrepancy_type"].map(TYPE_LABELS)
    left, right = st.columns([3, 1])
    types = left.multiselect("Tipo", sorted(disc["tipo"].unique()), default=sorted(disc["tipo"].unique()))
    material_only = right.toggle("Solo materiales", value=True)
    view = disc[disc["tipo"].isin(types) & (disc["is_material"] | (not material_only))]
    st.caption(f"{len(view):,} hallazgos · USD {view['impact_usd'].sum():,.2f} en juego · ordenado por impacto")
    st.dataframe(
        view[
            [
                "priority_rank",
                "tipo",
                "impact_usd",
                "impact_pct",
                "occurred_at_utc",
                "customer_id",
                "gateway_event_id",
                "bank_line_id",
                "invoice_id",
                "evidence",
            ]
        ],
        hide_index=True,
        use_container_width=True,
        column_config={
            "priority_rank": st.column_config.NumberColumn("#", width="small"),
            "impact_usd": st.column_config.NumberColumn("Impacto USD", format="%.2f"),
            "impact_pct": st.column_config.NumberColumn("% de la operación", format="percent"),
            "occurred_at_utc": st.column_config.DatetimeColumn("Fecha (UTC)", format="YYYY-MM-DD HH:mm"),
        },
    )
    st.download_button("Exportar CSV", view.to_csv(index=False).encode("utf-8"), "cola_revision.csv")

with tab_trend:
    monthly = query("select * from rpt_leakage_monthly")
    monthly["tipo"] = monthly["discrepancy_type"].map(TYPE_LABELS)
    fig = px.bar(
        monthly, x="month", y="impact_usd", color="tipo", labels={"month": "", "impact_usd": "Impacto USD", "tipo": ""}
    )
    fig.update_layout(legend=dict(orientation="h", y=-0.15), margin=dict(t=10))
    st.plotly_chart(fig, use_container_width=True)
    match_mix = query("""
        select coalesce(bank_match_method, 'sin match') as metodo, count(*) as eventos
        from fct_reconciliation group by all order by eventos desc
    """)
    st.subheader("Cómo se concilió cada evento contra el banco")
    st.dataframe(match_mix, hide_index=True)

with tab_ml:
    st.write(
        "Isolation Forest sobre features por cobro (monto, hora local, devoluciones, comisión, "
        "demora de liquidación). Detecta patrones sin regla, como devoluciones fragmentadas."
    )
    ml = query("""
        select anomaly_rank, gateway_event_id, customer_id, amount, refund_count, refund_ratio,
               night_refund_share, main_driver, anomaly_score
        from ml_anomaly_scores where is_anomaly order by anomaly_rank
    """)
    st.dataframe(ml, hide_index=True, use_container_width=True)

with tab_quality:
    if EVALUATION.exists():
        report = json.loads(EVALUATION.read_text(encoding="utf-8"))
        scores = pd.DataFrame(report["scores"])
        st.dataframe(
            scores[
                ["error_type", "detector", "injected", "true_positives", "precision", "recall", "detected_impact_usd"]
            ],
            hide_index=True,
            use_container_width=True,
            column_config={
                "precision": st.column_config.ProgressColumn("Precisión", min_value=0, max_value=1, format="percent"),
                "recall": st.column_config.ProgressColumn("Recall", min_value=0, max_value=1, format="percent"),
            },
        )
        st.caption("Medido contra el ground truth de errores inyectados por el generador.")
    else:
        st.info("Todavía no hay evaluación. Corré `python run_pipeline.py`.")
