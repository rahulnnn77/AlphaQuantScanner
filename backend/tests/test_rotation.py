"""Momentum Rotation engine: picks, fills, accounting, no look-ahead, market filter, settings checks."""
import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from app.schemas.backtest import RotationRunRequest
from app.services.backtest_engine import get_store, universe_arrays
from app.services.backtest_rotation import run_rotation

store = get_store()
pytestmark = pytest.mark.skipif(not store.arrays and not store.T, reason="no backtest bundle")


def _req(**kw):
    base = {"universe": "NIFTY_FO_PIT", "start_date": "2021-01-01", "end_date": "2023-12-29"}
    base.update(kw)
    return RotationRunRequest.model_validate(base)


@pytest.fixture(scope="module")
def no_filter_run():
    req = _req(filters={"min_price": 0, "min_avg_turnover_cr": 0})
    return req, run_rotation(req)


def test_holdings_after_each_rebalance_are_the_independent_top_n(no_filter_run):
    req, r = no_filter_run
    A, _ = universe_arrays(store, req.universe)
    dates = pd.Index(store.dates)
    close = pd.DataFrame(np.where(np.asarray(A["valid"]) == 1, np.asarray(A["adj_close"], dtype=float), np.nan)).ffill()
    for rb in r["rotation"]["rebalances"]:
        t = dates.get_loc(rb["signal_date"])
        sc = sum(w * (close.iloc[t] / close.iloc[t - k] - 1) for k, w in ((10, .1), (20, .4), (60, .4), (125, .1)))
        ok = (A["member"][t] == 1) & (A["valid"][t] == 1) & np.isfinite(sc.values)
        want = set(sc[ok].sort_values(ascending=False).index[:10])
        got = {store.symbols.index(x["symbol"]) for x in rb["buys"] + rb["kept"]}
        assert got == want, rb["signal_date"]


def test_fills_at_next_open_with_slippage_and_books_balance(no_filter_run):
    req, r = no_filter_run
    A, _ = universe_arrays(store, req.universe)
    for x in r["trades"]:
        t, s = store.dates.index(x["entry_date"]), store.security_keys.index(x["security_key"])
        assert x["entry_price"] == pytest.approx(float(A["adj_open"][t, s]) * 1.0015, abs=0.011)
        assert x["entry_date"] > x["signal_date"]
    total = req.portfolio.initial_capital + sum(x["net_pnl"] for x in r["trades"]) + r["kpis"]["interest_earned"]
    assert r["kpis"]["final_equity"] == pytest.approx(total, abs=1.0)


def test_rebalances_monthly_on_the_first_session():
    r = run_rotation(_req(schedule={"rebalance_months": 3, "offset_months": 1}))
    months = [rb["trade_date"][5:7] for rb in r["rotation"]["rebalances"]]
    assert months[0] == "01"                                  # the start
    assert set(months[1:]) <= {"02", "05", "08", "11"}        # (month - 1) % 3 == 0, 0-based Feb = 1


def test_no_look_ahead_shorter_run_matches_longer_run():
    short = run_rotation(_req(end_date="2022-06-30"))
    long = run_rotation(_req(end_date="2023-12-29"))
    n = len(short["rotation"]["rebalances"])
    for a, b in zip(short["rotation"]["rebalances"], long["rotation"]["rebalances"][:n]):
        assert [x["symbol"] for x in a["buys"]] == [x["symbol"] for x in b["buys"]]
        assert [x["symbol"] for x in a["sells"]] == [x["symbol"] for x in b["sells"]]
    eq_s = {p["date"]: p["equity"] for p in short["equity_curve"]}
    for p in long["equity_curve"]:
        if p["date"] in eq_s:
            assert p["equity"] == pytest.approx(eq_s[p["date"]], abs=0.01)


def test_market_filter_off_keeps_everything_in_cash():
    r = run_rotation(_req(regime={"mode": "nifty_rsi", "rsi_level": 99}))
    assert r["kpis"]["total_trades"] == 0 and r["kpis"]["open_trades"] == 0
    assert r["kpis"]["final_equity"] == pytest.approx(r["kpis"]["initial_capital"])
    assert all(not rb["regime_on"] for rb in r["rotation"]["rebalances"])


def test_rank_buffer_trades_less():
    tight = run_rotation(_req())
    loose = run_rotation(_req(schedule={"top_n": 10, "exit_rank": 30}))
    assert loose["kpis"]["total_trades"] < tight["kpis"]["total_trades"]


def test_filters_apply_to_new_buys():
    r = run_rotation(_req(filters={"rsi_buy": 70, "rsi_sell": 50, "max_below_high_pct": 10}))
    for rb in r["rotation"]["rebalances"]:
        for b in rb["buys"]:
            assert b["rsi"] is None or b["rsi"] >= 70


def test_current_orders_have_quantities():
    r = run_rotation(_req(end_date=store.dates[-1]))
    cur = r["rotation"]["current"]
    assert cur["as_of"] == store.dates[-1]
    assert cur["if_following"]["applies"]
    for p in cur["portfolio"]:
        assert p["qty"] * p["raw_close"] <= cur["per_stock"] + 1e-6


@pytest.mark.parametrize("bad", [
    {"score": {"w10": 0, "w20": 0, "w60": 0, "w125": 0}},
    {"filters": {"rsi_buy": 50, "rsi_sell": 60}},
    {"schedule": {"top_n": 10, "exit_rank": 5}},
    {"filters": {"min_days_since_high": 30, "max_days_since_high": 10}},
])
def test_bad_settings_are_refused(bad):
    with pytest.raises(ValidationError):
        RotationRunRequest.model_validate(bad)
