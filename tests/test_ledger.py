import json
import time
from datetime import UTC, date, datetime
from decimal import Decimal as D
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from ledger import cli
from ledger.connectors.chain import payouts_from_txs
from ledger.importer import import_payouts
from ledger.prices import parse_historical_price
from ledger.simulator import TaxRates, estimate_tax, simulate_sale
from spine import LotEngine, Method, db

FIX = Path(__file__).parent / "fixtures"
ADDR = "bc1qexamplepayoutaddress0000000000000000000"


def mem():
    con = duckdb.connect(":memory:")
    db.init(con)
    return con


def test_parse_price():
    assert parse_historical_price(
        {"prices": [{"time": 1757998800, "USD": 115536}], "exchangeRates": {}}
    ) == D("115536")


def test_payouts_from_txs_skips_unconfirmed_and_other_outputs():
    txs = json.loads((FIX / "address_txs.json").read_text())
    p = payouts_from_txs(txs, ADDR)
    assert [x.id for x in p] == ["tx02:0", "cb01:1"]
    assert p[1].coinbase and not p[0].coinbase
    assert p[1].qty_btc == D("0.00012345")


class FakeWatcher:
    def payouts(self, address, own_addresses=()):
        txs = json.loads((FIX / "address_txs.json").read_text())
        return payouts_from_txs(txs, address, own_addresses)


class FakePrices:
    def usd_at(self, ts):
        return D("100000")


def test_import_dedupes_and_replays():
    con = mem()
    db.upsert_wallet(con, "payout", "self_custody", ADDR, "fifo")
    r1 = import_payouts(con, "payout", ADDR, "ocean", FakeWatcher(), FakePrices())
    r2 = import_payouts(con, "payout", ADDR, "ocean", FakeWatcher(), FakePrices())
    assert (r1.new, r2.new, r2.skipped) == (2, 0, 2)
    assert r1.usd == D("12.35") + D("50.00")
    engine, realized = db.replay(con)
    assert engine.balance("payout") == D("0.00062345")
    assert realized == []


def test_replay_applies_transfers_and_disposals_in_order():
    con = mem()
    db.upsert_wallet(con, "a", "self_custody")
    db.upsert_wallet(con, "b", "exchange", method="hifo")
    db.insert_income(
        con,
        id="i1",
        ts=datetime(2025, 1, 1),
        wallet="a",
        source="t",
        qty=D("0.01"),
        fmv_usd=D("900"),
    )
    db.insert_income(
        con,
        id="i2",
        ts=datetime(2025, 2, 1),
        wallet="a",
        source="t",
        qty=D("0.01"),
        fmv_usd=D("1200"),
    )
    con.execute("INSERT INTO transfers VALUES ('t1', '2025-03-01', 'a', 'b', 'BTC', 0.02, 0)")
    con.execute(
        "INSERT INTO disposals VALUES ('d1', '2026-06-01', 'b', 'BTC', 0.01, 1000, 0, NULL)"
    )
    engine, realized = db.replay(con)
    assert len(realized) == 1 and realized[0].basis_usd == D("1200")  # HIFO on wallet b
    assert engine.balance("b") == D("0.01")


def test_simulator_splits_terms_and_estimates_tax():
    e = LotEngine()
    e.add_lot("w", date(2024, 1, 1), D("0.01"), D("500"))  # long
    e.add_lot("w", date(2026, 6, 1), D("0.01"), D("1000"))  # short
    rates = TaxRates(federal_ordinary=D("0.24"), federal_ltcg=D("0.15"), state=D("0.03"))
    r = simulate_sale(e, "w", D("0.02"), D("110000"), date(2026, 9, 28), rates, method=Method.FIFO)
    assert r.long_gain == D("600.00") and r.short_gain == D("100.00")
    assert r.federal_tax == D("114.00")  # 600*.15 + 100*.24
    assert r.state_tax == D("21.00")
    assert e.balance("w") == D("0.02")  # real book untouched


def _tx(txid, from_addr, outs):
    return {
        "txid": txid,
        "status": {"confirmed": True, "block_time": 1758000000},
        "vin": [{"is_coinbase": False, "prevout": {"scriptpubkey_address": from_addr}}],
        "vout": [{"scriptpubkey_address": a, "value": v} for a, v in outs],
    }


def test_change_and_self_transfers_are_not_income():
    txs = [
        _tx("spend", ADDR, [("bc1qexchange", 40000), (ADDR, 9000)]),  # change back to us
        _tx("move", "bc1qmycold", [(ADDR, 70000)]),  # from another of our wallets
        _tx("payout", "bc1qpool", [(ADDR, 5000)]),
    ]
    assert [p.id for p in payouts_from_txs(txs, ADDR, {"bc1qmycold"})] == ["payout:0"]
    assert [p.id for p in payouts_from_txs(txs, ADDR)] == ["move:0", "payout:0"]


RATES = TaxRates(federal_ordinary=D("0.24"), federal_ltcg=D("0.15"), state=D("0.03"))


@pytest.mark.parametrize(
    ("st", "lt", "fed", "state"),
    [
        ("100", "600", "114.00", "21.00"),  # both gains: each at its own rate
        ("1000", "-600", "96.00", "12.00"),  # 400 left, still short-term
        ("-600", "1000", "60.00", "12.00"),  # 400 left, still long-term
        ("-500", "-500", "-240.00", "-30.00"),  # net loss deducts at the ordinary rate
        ("-9000", "1000", "-720.00", "-90.00"),  # deduction capped at 3,000
    ],
)
def test_estimate_tax_nets_short_and_long(st, lt, fed, state):
    assert estimate_tax(D(st), D(lt), RATES) == (D(fed), D(state))


def test_replay_keeps_assets_apart():
    con = mem()
    db.upsert_wallet(con, "w", "exchange")
    con.execute("INSERT INTO purchases VALUES ('b1', '2025-01-01', 'w', 'BTC', 0.01, 900)")
    con.execute("INSERT INTO purchases VALUES ('e1', '2025-01-02', 'w', 'ETH', 2, 6000)")
    con.execute("INSERT INTO disposals VALUES ('d1', '2025-06-01', 'w', 'ETH', 1, 3500, 0, NULL)")
    engine, realized = db.replay(con)
    assert engine.balance("w") == D("0.01")
    assert engine.balance("w", "ETH") == D("1")
    assert realized[0].basis_usd == D("3000")


def test_sell_sim_asks_for_the_current_utc_hour(tmp_path, monkeypatch):
    asked = []

    class Prices:
        def __init__(self, *a):
            pass

        def usd_at(self, ts):
            asked.append(ts)
            return D("100000")

    monkeypatch.setenv("TZ", "America/Indiana/Indianapolis")
    time.tzset()
    monkeypatch.setattr(cli, "PriceService", Prices)
    cfg = tmp_path / "ledger.toml"
    cfg.write_text(f'db_path = "{tmp_path / "l.duckdb"}"\n[[wallets]]\nname = "w"\nkind = "x"\n')
    con = db.connect(tmp_path / "l.duckdb")
    con.execute("INSERT INTO purchases VALUES ('b1', '2025-01-01', 'w', 'BTC', 0.01, 900)")
    con.close()
    try:
        args = ["sell-sim", "--wallet", "w", "--qty", "0.001", "--config", str(cfg)]
        r = CliRunner().invoke(cli.app, args)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert r.exit_code == 0, r.output
    now = datetime.now(UTC).replace(tzinfo=None)
    assert abs((now - asked[0]).total_seconds()) < 2 * 3600
