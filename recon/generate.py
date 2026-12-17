"""Reproducible synthetic dataset for payment reconciliation.

Three disconnected sources, each with the quirks of its real-world counterpart:

* ``gateway_events.jsonl``  Payment-gateway export: UTC ISO timestamps, integer cents, nested
  objects, failed attempts, refunds and chargebacks, ``metadata.invoice_id`` sometimes missing.
* ``bank_statement.csv``    Bank statement: local time (UTC-3), ``;`` delimiter, decimal comma,
  full / truncated / missing references, non-gateway movements, 1-cent rounding noise.
* ``billing.duckdb``        Internal billing system: SQL tables ``customers`` and ``invoices``,
  timestamps stored as naive local time.

A share of the data (``error_rate``) is corrupted with real leakage patterns. Labels are written to
``_ground_truth.csv`` so that detection quality can be measured, never eyeballed.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from faker import Faker

GATEWAY_NAME = "PAGOFLUX"
LOCAL_UTC_OFFSET = timedelta(hours=-3)  # Buenos Aires, no DST
FIXED_FEE_CENTS = 30
CHARGEBACK_WINDOW_DAYS = 120
PARTIAL_REF_LEN = 14  # bank truncates references, e.g. "ch_3f9a2b1c04d"

# (tier, valid_from UTC, pct). Mirrors dbt/seeds/fee_contracts.csv.
FEE_TIERS: tuple[tuple[str, datetime, float], ...] = (
    ("standard", datetime(2026, 1, 1, tzinfo=UTC), 0.0399),
    ("growth", datetime(2026, 7, 1, tzinfo=UTC), 0.0299),
)

ERROR_MIX: dict[str, float] = {
    "duplicate_charge": 0.25,
    "fee_overcharge": 0.25,
    "settlement_without_invoice": 0.20,
    "missing_settlement": 0.15,
    "expired_chargeback": 0.075,
    "fragmented_refund": 0.075,
}

# Relative weight of each local hour for business payments.
_HOUR_WEIGHTS = np.array(
    [1, 1, 1, 1, 1, 2, 4, 7, 10, 13, 14, 14, 12, 12, 13, 14, 13, 11, 9, 7, 5, 4, 3, 2], dtype=float
)
_HOUR_WEIGHTS /= _HOUR_WEIGHTS.sum()

SEGMENTS = {"SMB": (0.70, 1.0), "MidMarket": (0.25, 3.0), "Enterprise": (0.05, 8.0)}


@dataclass(frozen=True)
class GeneratorConfig:
    n_charges: int = 100_000
    n_customers: int = 5_000
    error_rate: float = 0.025
    seed: int = 42
    start: datetime = datetime(2026, 1, 1, tzinfo=UTC)
    end: datetime = datetime(2027, 1, 1, tzinfo=UTC)  # exclusive

    @property
    def statement_end(self) -> datetime:
        """Bank statement closes at local midnight of ``end``."""
        return self.end - LOCAL_UTC_OFFSET


# --------------------------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------------------------- #
def _ids(rng: np.random.Generator, prefix: str, n: int, nbytes: int = 12) -> list[str]:
    raw = rng.bytes(n * nbytes)
    return [prefix + raw[i * nbytes : (i + 1) * nbytes].hex() for i in range(n)]


def _business_timestamps(rng: np.random.Generator, n: int, start: datetime, end: datetime) -> pd.Series:
    """Random UTC timestamps in [start, end) whose local hour follows business activity."""
    n_days = (end - start).days
    days = rng.integers(0, n_days, n)
    local_hours = rng.choice(24, n, p=_HOUR_WEIGHTS)
    seconds = rng.integers(0, 3600, n)
    offset = _td(days, "D") + _td(local_hours, "h") + _td(seconds, "s") - np.timedelta64(LOCAL_UTC_OFFSET)
    return pd.Series(pd.Timestamp(start) + offset)


def _td(values, unit: str) -> np.ndarray:
    """Vectorised timedelta as a plain numpy array (no index alignment surprises)."""
    return pd.to_timedelta(np.asarray(values), unit=unit).to_numpy()


def _fee_cents(amount_cents: np.ndarray, created_at: pd.Series, force_tier: str | None = None) -> np.ndarray:
    pct = np.full(len(amount_cents), FEE_TIERS[0][2])
    if force_tier is None:
        for _, valid_from, tier_pct in FEE_TIERS:
            pct = np.where((created_at >= pd.Timestamp(valid_from)).to_numpy(), tier_pct, pct)
    else:
        pct[:] = dict((t, p) for t, _, p in FEE_TIERS)[force_tier]
    # round half away from zero, same as SQL round()
    return (np.floor(amount_cents * pct + 0.5) + FIXED_FEE_CENTS).astype(np.int64)


def _naive_utc(ts: pd.Series) -> pd.Series:
    return ts.dt.tz_convert("UTC").dt.tz_localize(None)


# --------------------------------------------------------------------------------------------- #
# generation
# --------------------------------------------------------------------------------------------- #
def _customers(cfg: GeneratorConfig, rng: np.random.Generator) -> pd.DataFrame:
    fake = Faker("es_AR")
    fake.seed_instance(cfg.seed)
    ids = [f"CUS-{i:05d}" for i in range(1, cfg.n_customers + 1)]
    names = [fake.company() for _ in ids]
    seg_names = list(SEGMENTS)
    segments = rng.choice(seg_names, cfg.n_customers, p=[SEGMENTS[s][0] for s in seg_names])
    created = _business_timestamps(rng, cfg.n_customers, cfg.start - timedelta(days=730), cfg.start)
    return pd.DataFrame(
        {
            "customer_id": ids,
            "legal_name": names,
            "email": [f"finanzas.{i.lower()}@{fake.domain_name()}" for i in ids],
            "segment": segments,
            "country": "AR",
            "created_at": _naive_utc(created) + LOCAL_UTC_OFFSET,  # billing stores local time
        }
    )


def _invoices(cfg: GeneratorConfig, rng: np.random.Generator, customers: pd.DataFrame) -> pd.DataFrame:
    n_open = int(cfg.n_charges * 0.05)
    n = cfg.n_charges + n_open
    # Pareto-like concentration: a few customers generate most of the volume.
    weights = rng.pareto(1.5, len(customers)) + 0.05
    weights /= weights.sum()
    cust_idx = rng.choice(len(customers), n, p=weights)
    mult = customers["segment"].map({k: v[1] for k, v in SEGMENTS.items()}).to_numpy()[cust_idx]
    amount_cents = np.maximum(500, np.rint(rng.lognormal(np.log(80), 0.8, n) * mult * 100)).astype(np.int64)
    issued = _business_timestamps(rng, n, cfg.start, cfg.end - timedelta(days=10))
    inv = pd.DataFrame(
        {
            "customer_id": customers["customer_id"].to_numpy()[cust_idx],
            "issued_at_utc": issued,
            "amount_cents": amount_cents,
            "status": np.where(np.arange(n) < cfg.n_charges, "paid", "open"),
        }
    )
    inv = inv.sort_values("issued_at_utc", kind="stable")
    inv["invoice_id"] = [f"INV-2026-{i:06d}" for i in range(1, n + 1)]
    return inv.reset_index(drop=True)


def _charges_for_invoices(cfg: GeneratorConfig, rng: np.random.Generator, invoices: pd.DataFrame) -> pd.DataFrame:
    paid = invoices[invoices["status"] == "paid"].reset_index(drop=True)
    lag = _td(np.minimum(rng.exponential(2.0, len(paid)), 25), "D")
    created = (paid["issued_at_utc"] + lag).clip(upper=pd.Timestamp(cfg.end) - timedelta(seconds=1))
    ch = pd.DataFrame(
        {
            "id": _ids(rng, "ch_", len(paid)),
            "object": "charge",
            "status": "succeeded",
            "created_at": created,
            "amount_cents": paid["amount_cents"].to_numpy(),
            "customer_id": paid["customer_id"].to_numpy(),
            "invoice_id": paid["invoice_id"].to_numpy(),
            "source_charge": None,
        }
    )
    # 3% of legitimate charges arrive without metadata: must be matched fuzzily.
    ch.loc[rng.random(len(ch)) < 0.03, "invoice_id"] = None
    ch["fee_cents"] = _fee_cents(ch["amount_cents"].to_numpy(), ch["created_at"])
    return ch


def _derived(base: pd.DataFrame, rng: np.random.Generator, prefix: str, obj: str, **cols) -> pd.DataFrame:
    out = pd.DataFrame(
        {
            "id": _ids(rng, prefix, len(base)),
            "object": obj,
            "status": "succeeded",
            "customer_id": base["customer_id"].to_numpy(),
            "invoice_id": None,
            "source_charge": base["id"].to_numpy(),
            "fee_cents": 0,
            "_settles": True,
        }
    )
    for k, v in cols.items():
        out[k] = v.reset_index(drop=True) if isinstance(v, pd.Series) else v
    return out


def generate(cfg: GeneratorConfig, out_dir: Path) -> dict[str, int]:
    rng = np.random.default_rng(cfg.seed)
    out_dir.mkdir(parents=True, exist_ok=True)
    end = pd.Timestamp(cfg.end)

    customers = _customers(cfg, rng)
    invoices = _invoices(cfg, rng, customers)
    charges = _charges_for_invoices(cfg, rng, invoices)
    charges["_settles"] = True
    gt: list[pd.DataFrame] = []

    # --- legitimate refunds (1.5%) and chargebacks (0.3%) -------------------------------------
    r_sel = charges.sample(frac=0.015, random_state=cfg.seed + 1)
    full = rng.random(len(r_sel)) < 0.4
    r_amt = np.where(full, r_sel["amount_cents"], np.rint(r_sel["amount_cents"] * rng.uniform(0.1, 0.9, len(r_sel))))
    refunds = _derived(
        r_sel,
        rng,
        "re_",
        "refund",
        created_at=r_sel["created_at"] + _td(rng.uniform(1, 30, len(r_sel)), "D"),
        amount_cents=pd.Series(r_amt.astype(np.int64)),
    )
    cb_sel = charges.drop(r_sel.index).sample(frac=0.003, random_state=cfg.seed + 2)
    chargebacks = _derived(
        cb_sel,
        rng,
        "cb_",
        "chargeback",
        created_at=cb_sel["created_at"] + _td(rng.uniform(10, 90, len(cb_sel)), "D"),
        amount_cents=cb_sel["amount_cents"],
    )

    # --- error injection ----------------------------------------------------------------------
    n_errors = round(cfg.n_charges * cfg.error_rate)
    counts = {k: round(n_errors * v) for k, v in ERROR_MIX.items()}
    taken = np.zeros(len(charges), dtype=bool)
    taken[charges.index.get_indexer(r_sel.index.union(cb_sel.index))] = True
    eligible = charges["invoice_id"].notna().to_numpy() & (charges["created_at"] < end - timedelta(days=7)).to_numpy()

    def pick(mask: np.ndarray, k: int) -> np.ndarray:
        pool = np.flatnonzero(mask & ~taken)
        if len(pool) < k:
            raise ValueError(f"Not enough eligible charges ({len(pool)}) to inject {k} errors")
        sel = np.sort(rng.choice(pool, k, replace=False))
        taken[sel] = True
        return sel

    def label(ids: pd.Series, kind: str, impact_cents: pd.Series | np.ndarray) -> None:
        gt.append(
            pd.DataFrame(
                {"gateway_event_id": ids.to_numpy(), "error_type": kind, "impact_usd": np.asarray(impact_cents) / 100}
            )
        )

    # 1. fee overcharge: old tier still applied after the contract moved to "growth".
    growth_from = pd.Timestamp(FEE_TIERS[1][1])
    sel = pick(eligible & (charges["created_at"] >= growth_from).to_numpy(), counts["fee_overcharge"])
    over = _fee_cents(charges.loc[sel, "amount_cents"].to_numpy(), charges.loc[sel, "created_at"], "standard")
    label(charges.loc[sel, "id"], "fee_overcharge", over - charges.loc[sel, "fee_cents"].to_numpy())
    charges.loc[sel, "fee_cents"] = over

    # 2. duplicate charge: same invoice charged twice within minutes.
    sel = pick(eligible, counts["duplicate_charge"])
    dups = charges.loc[sel].copy()
    dups["id"] = _ids(rng, "ch_", len(dups))
    dups["created_at"] += _td(rng.integers(60, 1200, len(dups)), "s")
    dups["fee_cents"] = _fee_cents(dups["amount_cents"].to_numpy(), dups["created_at"])
    label(dups["id"], "duplicate_charge", dups["amount_cents"])

    # 3. missing settlement: the gateway says "paid", the money never hits the bank.
    sel = pick(eligible, counts["missing_settlement"])
    charges.loc[sel, "_settles"] = False
    label(
        charges.loc[sel, "id"], "missing_settlement", charges.loc[sel, "amount_cents"] - charges.loc[sel, "fee_cents"]
    )

    # 4. expired chargeback: dispute accepted after the contractual window.
    late = (charges["created_at"] < end - timedelta(days=200)).to_numpy()
    sel = pick(eligible & late, counts["expired_chargeback"])
    base = charges.loc[sel]
    exp_cb = _derived(
        base,
        rng,
        "cb_",
        "chargeback",
        created_at=base["created_at"] + _td(rng.uniform(CHARGEBACK_WINDOW_DAYS + 5, 190, len(base)), "D"),
        amount_cents=base["amount_cents"],
    )
    label(exp_cb["id"], "expired_chargeback", exp_cb["amount_cents"])

    # 5. fragmented refund: 4-8 small refunds at night summing ~the full amount (rule-free: ML layer).
    sel = pick(eligible, counts["fragmented_refund"])
    frag_rows = []
    for _, ch in charges.loc[sel].iterrows():
        parts = rng.integers(4, 9)
        total = int(ch["amount_cents"] * rng.uniform(0.85, 1.0))
        split = np.maximum(1, np.floor(rng.dirichlet(np.ones(parts)) * total)).astype(np.int64)
        day = (ch["created_at"] + LOCAL_UTC_OFFSET).normalize() + timedelta(days=int(rng.integers(1, 4)))
        for amt in split:
            local = day + timedelta(hours=int(rng.integers(1, 5)), seconds=int(rng.integers(0, 3600)))
            frag_rows.append(
                {
                    "source": ch["id"],
                    "customer_id": ch["customer_id"],
                    "created_at": local - LOCAL_UTC_OFFSET,
                    "amount_cents": amt,
                }
            )
    frag_df = pd.DataFrame(frag_rows)
    frag = _derived(
        frag_df.rename(columns={"source": "id"}),
        rng,
        "re_",
        "refund",
        created_at=frag_df["created_at"],
        amount_cents=frag_df["amount_cents"],
    )
    label(
        charges.loc[sel, "id"],
        "fragmented_refund",
        frag_df.groupby("source", sort=False)["amount_cents"].sum().reindex(charges.loc[sel, "id"]).to_numpy(),
    )

    # 6. settlement without invoice: money collected with no billing document behind it.
    k = counts["settlement_without_invoice"]
    cust = customers["customer_id"].to_numpy()[rng.integers(0, len(customers), k)]
    orphan = pd.DataFrame(
        {
            "id": _ids(rng, "ch_", k),
            "object": "charge",
            "status": "succeeded",
            "created_at": _business_timestamps(rng, k, cfg.start, cfg.end - timedelta(days=7)),
            "amount_cents": np.rint(rng.lognormal(np.log(150), 0.9, k) * 100).astype(np.int64) + 7,
            "customer_id": cust,
            "invoice_id": None,
            "source_charge": None,
            "_settles": True,
        }
    )
    orphan["fee_cents"] = _fee_cents(orphan["amount_cents"].to_numpy(), orphan["created_at"])
    label(orphan["id"], "settlement_without_invoice", orphan["amount_cents"])

    # --- failed attempts before a successful retry (2%): must never count as duplicates ------
    f_sel = charges[charges["invoice_id"].notna()].sample(frac=0.02, random_state=cfg.seed + 3)
    failed = f_sel.copy()
    failed["id"] = _ids(rng, "ch_", len(failed))
    failed["status"] = "failed"
    failed["created_at"] -= _td(rng.integers(60, 1800, len(failed)), "s")
    failed["fee_cents"] = 0
    failed["_settles"] = False

    events = pd.concat([charges, dups, orphan, failed, refunds, chargebacks, exp_cb, frag], ignore_index=True)
    events["created_at"] = pd.to_datetime(events["created_at"], utc=True)
    events = events[events["created_at"] < end].sort_values("created_at", kind="stable").reset_index(drop=True)
    is_charge = events["object"] == "charge"
    events["net_cents"] = np.where(
        events["status"] != "succeeded",
        0,
        np.where(is_charge, events["amount_cents"] - events["fee_cents"], -events["amount_cents"]),
    ).astype(np.int64)

    _write_gateway(events, customers, out_dir / "gateway_events.jsonl")
    n_bank = _write_bank(cfg, rng, events, out_dir / "bank_statement.csv")
    _write_billing(customers, invoices, out_dir / "billing.duckdb")

    truth = pd.concat(gt, ignore_index=True)
    truth = truth[truth["gateway_event_id"].isin(events["id"])]
    truth.to_csv(out_dir / "_ground_truth.csv", index=False)

    return {
        "gateway_events": len(events),
        "bank_lines": n_bank,
        "invoices": len(invoices),
        "customers": len(customers),
        "injected_errors": len(truth),
    }


# --------------------------------------------------------------------------------------------- #
# writers
# --------------------------------------------------------------------------------------------- #
def _write_gateway(events: pd.DataFrame, customers: pd.DataFrame, path: Path) -> None:
    emails = dict(zip(customers["customer_id"], customers["email"], strict=True))
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in events.itertuples(index=False):
            rec: dict = {
                "id": row.id,
                "object": row.object,
                "status": row.status,
                "created": row.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "amount": int(row.amount_cents),
                "currency": "usd",
                "fee": int(row.fee_cents),
                "net": int(row.net_cents),
                "customer": {"id": row.customer_id, "email": emails[row.customer_id]},
                "metadata": {"invoice_id": row.invoice_id} if isinstance(row.invoice_id, str) else {},
                "livemode": True,
            }
            if isinstance(row.source_charge, str):
                rec["source_charge"] = row.source_charge
            if row.status == "failed":
                rec["failure_code"] = "card_declined"
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


def _write_bank(cfg: GeneratorConfig, rng: np.random.Generator, events: pd.DataFrame, path: Path) -> int:
    settle = events[(events["status"] == "succeeded") & events["_settles"]].copy()
    is_charge = (settle["object"] == "charge").to_numpy()
    lag_h = np.where(is_charge, rng.uniform(12, 44, len(settle)), rng.uniform(2, 30, len(settle)))
    settle["booked_at"] = settle["created_at"] + _td(lag_h, "h")
    settle = settle[settle["booked_at"] < pd.Timestamp(cfg.statement_end)]

    amount = settle["net_cents"].to_numpy().copy()
    noise = rng.random(len(settle)) < 0.004  # 1-cent rounding differences from the bank
    amount[noise] += rng.choice([-1, 1], noise.sum())

    ref_kind = rng.choice(["full", "partial", "none"], len(settle), p=[0.65, 0.28, 0.07])
    credit = amount >= 0
    verb = np.where(credit, "LIQ", "DEB")
    ids = settle["id"].to_numpy()
    concept = np.where(
        ref_kind == "full",
        [f"{GATEWAY_NAME} {v} {i}" for v, i in zip(verb, ids, strict=True)],
        np.where(
            ref_kind == "partial",
            [f"{GATEWAY_NAME} {v} {i[:PARTIAL_REF_LEN]}" for v, i in zip(verb, ids, strict=True)],
            np.where(credit, f"TRANSF RECIBIDA {GATEWAY_NAME} SA", f"DEBITO AUTOMATICO {GATEWAY_NAME} SA"),
        ),
    )
    gw = pd.DataFrame({"booked_at": settle["booked_at"].to_numpy(), "concept": concept, "amount_cents": amount})

    # Non-gateway movements: taxes, account fees, suppliers, payroll.
    days = pd.date_range(cfg.start, cfg.end - timedelta(days=1), freq="D", tz="UTC")
    other = [
        *(
            {
                "booked_at": d + timedelta(hours=23),
                "concept": "IMP DEB/CRED LEY 25413",
                "amount_cents": -int(rng.integers(5_000, 60_000)),
            }
            for d in days
        ),
        *(
            {
                "booked_at": d + timedelta(hours=14),
                "concept": "COMISION MANTENIMIENTO CUENTA",
                "amount_cents": -1_850_00,
            }
            for d in days
            if d.day == 1
        ),
        *(
            {
                "booked_at": d + timedelta(hours=int(rng.integers(12, 20))),
                "concept": "TRANSF ENVIADA PROVEEDOR",
                "amount_cents": -int(rng.integers(50_000, 3_000_000)),
            }
            for d in days
            if rng.random() < 0.35
        ),
        *(
            {
                "booked_at": d + timedelta(hours=13),
                "concept": "PAGO HABERES",
                "amount_cents": -int(rng.integers(8_000_000, 9_000_000)),
            }
            for d in days
            if d.day == 5
        ),
    ]
    bank = pd.concat([gw, pd.DataFrame(other)], ignore_index=True)
    bank["booked_at"] = pd.to_datetime(bank["booked_at"], utc=True)
    bank = bank.sort_values("booked_at", kind="stable").reset_index(drop=True)

    local = (bank["booked_at"] + LOCAL_UTC_OFFSET).dt.tz_localize(None)
    out = pd.DataFrame(
        {
            "Fecha": local.dt.strftime("%d/%m/%Y %H:%M:%S"),
            "Concepto": bank["concept"],
            "Importe": [f"{c / 100:.2f}".replace(".", ",") for c in bank["amount_cents"]],
            "Nro. Comprobante": [f"BNK-{i:07d}" for i in range(1, len(bank) + 1)],
        }
    )
    out.to_csv(path, sep=";", index=False, encoding="utf-8")
    return len(out)


def _write_billing(customers: pd.DataFrame, invoices: pd.DataFrame, path: Path) -> None:
    path.unlink(missing_ok=True)
    inv = pd.DataFrame(
        {
            "invoice_id": invoices["invoice_id"],
            "customer_id": invoices["customer_id"],
            "issued_at": (invoices["issued_at_utc"] + LOCAL_UTC_OFFSET).dt.tz_localize(None),
            "due_date": ((invoices["issued_at_utc"] + LOCAL_UTC_OFFSET).dt.normalize() + timedelta(days=15)).dt.date,
            "amount": invoices["amount_cents"] / 100,
            "currency": "USD",
            "status": invoices["status"],
        }
    )
    with duckdb.connect(str(path)) as con:
        con.register("customers_df", customers)
        con.register("invoices_df", inv)
        con.execute("""
            create table customers as
            select customer_id, legal_name, email, segment, country, created_at::timestamp as created_at
            from customers_df
        """)
        con.execute("""
            create table invoices as
            select invoice_id, customer_id, issued_at::timestamp as issued_at, due_date::date as due_date,
                   amount::decimal(14, 2) as amount, currency, status
            from invoices_df
        """)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=Path("data/raw"))
    parser.add_argument("--n-charges", type=int, default=GeneratorConfig.n_charges)
    parser.add_argument("--error-rate", type=float, default=GeneratorConfig.error_rate)
    parser.add_argument("--seed", type=int, default=GeneratorConfig.seed)
    args = parser.parse_args()
    cfg = GeneratorConfig(n_charges=args.n_charges, error_rate=args.error_rate, seed=args.seed)
    stats = generate(cfg, args.out)
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
