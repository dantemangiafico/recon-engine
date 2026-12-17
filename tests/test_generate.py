from __future__ import annotations

import hashlib
import json
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from recon.generate import CHARGEBACK_WINDOW_DAYS, ERROR_MIX, GeneratorConfig, generate

N = 4_000


@pytest.fixture(scope="module")
def raw(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("raw")
    generate(GeneratorConfig(n_charges=N, n_customers=500), out)
    return out


@pytest.fixture(scope="module")
def events(raw: Path) -> pd.DataFrame:
    return pd.read_json(raw / "gateway_events.jsonl", lines=True)


@pytest.fixture(scope="module")
def truth(raw: Path) -> pd.DataFrame:
    return pd.read_csv(raw / "_ground_truth.csv")


def test_all_sources_written(raw: Path) -> None:
    for name in ["gateway_events.jsonl", "bank_statement.csv", "billing.duckdb", "_ground_truth.csv"]:
        assert (raw / name).stat().st_size > 0


def test_error_rate_and_mix(truth: pd.DataFrame) -> None:
    assert len(truth) == pytest.approx(N * GeneratorConfig.error_rate, rel=0.05)
    assert set(truth["error_type"]) == set(ERROR_MIX)
    assert (truth["impact_usd"] > 0).all()


def test_ground_truth_points_to_real_events(events: pd.DataFrame, truth: pd.DataFrame) -> None:
    assert truth["gateway_event_id"].isin(events["id"]).all()
    assert events["id"].is_unique


def test_expired_chargebacks_are_outside_window(events: pd.DataFrame, truth: pd.DataFrame) -> None:
    created = pd.to_datetime(events.set_index("id")["created"])
    cb = events[events["id"].isin(truth.loc[truth["error_type"] == "expired_chargeback", "gateway_event_id"])]
    age = (created[cb["id"]].to_numpy() - created[cb["source_charge"]].to_numpy()) / pd.Timedelta(days=1)
    assert (age > CHARGEBACK_WINDOW_DAYS).all()


def test_bank_statement_uses_local_format(raw: Path) -> None:
    first = (raw / "bank_statement.csv").read_text(encoding="utf-8").splitlines()[:2]
    assert first[0] == "Fecha;Concepto;Importe;Nro. Comprobante"
    date, _, amount, _ = first[1].split(";")
    assert date[2] == "/" and "," in amount


def test_billing_is_queryable_sql(raw: Path) -> None:
    with duckdb.connect(str(raw / "billing.duckdb"), read_only=True) as con:
        n_inv = con.execute("select count(*) from invoices").fetchone()[0]
        orphans = con.execute("select count(*) from invoices i anti join customers c using (customer_id)").fetchone()[0]
    assert n_inv == int(N * 1.05) and orphans == 0


def test_generation_is_deterministic(tmp_path: Path, raw: Path) -> None:
    generate(GeneratorConfig(n_charges=N, n_customers=500), tmp_path)

    def digest(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    for name in ["gateway_events.jsonl", "bank_statement.csv", "_ground_truth.csv"]:
        assert digest(tmp_path / name) == digest(raw / name), name


def test_failed_attempts_carry_no_money(events: pd.DataFrame) -> None:
    failed = events[events["status"] == "failed"]
    assert len(failed) > 0
    assert (failed[["fee", "net"]] == 0).all().all()
    assert json.loads(failed.iloc[0].to_json())["failure_code"] == "card_declined"
