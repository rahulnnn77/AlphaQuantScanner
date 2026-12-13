"""
Phase 4: the Top 500 universe, custom screens from the scanner's filters, and stock-futures sizing.

Checks that each new piece does what the rules text says, uses no future data, and keeps the books
balanced; and that F&O-only runs are unchanged by the wider bundle.
"""
import datetime
import glob
import io
import os
import sys
import zipfile

import numpy as np
import pandas as pd
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.schemas.backtest import BacktestRunRequest  # noqa: E402
from app.services import backtest_engine as eng  # noqa: E402

ROOT_DIR = os.path.dirname(BACKEND_DIR)
FO_ZIPS = os.path.join(ROOT_DIR, "backtest_data", "nse_2020_2026", "fo_raw_zips")


@pytest.fixture(scope="module")
def store():
    st = eng.get_store()
    if "in_top500_pit" not in st.arrays:
        pytest.skip("bundle built before Phase 4")
    return st


@pytest.fixture(scope="module")
def presets():
    return {p.id: p.config for p in eng.get_presets()}


def _with(cfg: BacktestRunRequest, **paths) -> BacktestRunRequest:
    """_with(cfg, portfolio__instrument="futures", universe="TOP500_PIT")"""
    data = cfg.model_dump(by_alias=True)
    for path, val in paths.items():
        node = data
        *parents, leaf = path.split("__")
        for p in parents:
            node = node[p]
        node[leaf] = val
    return BacktestRunRequest.model_validate(data)


SCREEN = {"name": "RSI momentum", "rsi_min": 60.0, "moving_average": "ABOVE_EMA50", "min_volume_ratio": 1.5}


# ----------------------------------------------------------------------------- universes
def test_fo_columns_come_first_and_fo_runs_never_see_the_rest(store, presets):
    n_fo = store.universe_columns("NIFTY_FO_PIT")
    assert 0 < n_fo < store.N
    fo = np.asarray(store.arrays["in_fo_pit"])
    assert not fo[:, n_fo:].any(), "a non-F&O column is marked as F&O"
    arr, n = eng.universe_arrays(store, "NIFTY_FO_PIT")
    assert n == n_fo and arr["adj_close"].shape[1] == n_fo and arr["member"] is not None
    r = eng.run_backtest(presets["52w_high_momentum"])
    keys = {store.security_keys[i] for i in range(n_fo)}
    assert all(t["security_key"] in keys for t in r["trades"])


def test_top500_is_ranked_only_on_the_previous_six_months(store):
    """Re-rank three months from the bundle's own turnover (sessions strictly before the month)."""
    turnover = np.asarray(store.arrays["turnover"], dtype=np.float64)
    member = np.asarray(store.arrays["in_top500_pit"])
    valid = np.asarray(store.arrays["valid"])
    for ym in ("2021-03", "2023-07", "2026-01"):
        first = next(i for i, d in enumerate(store.dates) if d.startswith(ym))
        win = turnover[first - 126:first]
        win = np.where(win > 0, win, np.nan)
        cnt = np.isfinite(win).sum(axis=0)
        with np.errstate(all="ignore"):
            med = np.nanmedian(np.where(cnt >= 100, win, np.nan), axis=0)
        ok = np.flatnonzero(np.isfinite(med))
        top = set(ok[np.argsort(-med[ok], kind="mergesort")[:500]].tolist())
        expected = {s for s in top if valid[first, s]}
        got = set(np.flatnonzero(member[first]).tolist())
        overlap = len(expected & got) / max(len(got), 1)
        assert overlap >= 0.99, (ym, overlap)
        # membership is fixed for the whole month (only non-trading days drop out)
        last = max(i for i, d in enumerate(store.dates) if d.startswith(ym))
        assert set(np.flatnonzero(member[last]).tolist()) <= got | {s for s in top}


def test_top500_signals_come_from_members_and_rank_within_them(store, presets):
    cfg = _with(presets["hps_alpha_momentum"], universe="TOP500_PIT", filters__min_rs_rank=70.0)
    r = eng.run_backtest(cfg)
    assert r["kpis"]["total_trades"] > 50
    member = store.arrays["in_top500_pit"]
    rs = store.arrays["rs_rank_63_t500"]
    for t in r["trades"]:
        s_i = store.key_to_idx[t["security_key"]]
        sig = store.date_to_idx[t["signal_date"]]
        assert member[sig, s_i] == 1
        assert rs[sig, s_i] >= 70.0
    assert any(store.key_to_idx[t["security_key"]] >= store.universe_columns("NIFTY_FO_PIT") for t in r["trades"])
    assert "Top 500" in " ".join(r["notes"])


# ----------------------------------------------------------------------------- custom screens
def test_screen_indicators_match_independent_formulas(store):
    s_i = store.symbols.index("RELIANCE")
    v = np.flatnonzero(np.asarray(store.arrays["valid"][:, s_i]) == 1)
    c = pd.Series(np.asarray(store.arrays["adj_close"][v, s_i], dtype=np.float64))
    d = c.diff()
    au = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    ad = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi_pd = 100 - 100 / (1 + au / ad)
    ours = np.asarray(store.arrays["rsi_14"][v, s_i], dtype=np.float64)
    # Wilder seeds with a simple mean, pandas with the first value; they agree after ~100 bars
    assert np.allclose(ours[300:], rsi_pd.to_numpy()[300:], atol=0.05)
    sma = c.rolling(20).mean().to_numpy()
    assert np.allclose(np.asarray(store.arrays["sma_20"][v, s_i])[30:], sma[30:], rtol=1e-5)
    vol = pd.Series(np.asarray(store.arrays["adj_volume"][v, s_i], dtype=np.float64))
    prior10 = vol.rolling(10).mean().shift(1).to_numpy()
    assert np.allclose(np.asarray(store.arrays["vol_sma_10"][v, s_i])[30:], prior10[30:], rtol=1e-4)


def test_custom_screen_signals_on_the_first_day_it_passes(store, presets):
    cfg = _with(presets["hps_alpha_momentum"], entry__pattern="custom_screen", entry__screen=SCREEN)
    r = eng.run_backtest(cfg)
    trades = r["trades"]
    assert len(trades) > 30 and r["funnel"]["signals"] > len(trades)
    arr, _ = eng.universe_arrays(store, "NIFTY_FO_PIT")
    scr = cfg.entry.screen
    for t in trades[:200]:
        s_i = store.key_to_idx[t["security_key"]]
        sig = store.date_to_idx[t["signal_date"]]
        today = eng.screen_mask(arr, sig, sig + 1, scr)[0, s_i]
        yday = eng.screen_mask(arr, sig - 1, sig, scr)[0, s_i]
        assert today and not yday, t["symbol"]
        assert arr["rsi_14"][sig, s_i] >= 60.0
        assert arr["adj_close"][sig, s_i] > arr["ema_50"][sig, s_i]
        assert t["pattern_meta"]["screen"] == "RSI momentum"
    rules = str(r["rules"])
    assert "RSI(14) at least 60" in rules and "volume at least 1.5× its 10-day average" in rules


def test_custom_screen_needs_a_condition(presets):
    cfg = _with(presets["hps_alpha_momentum"], entry__pattern="custom_screen", entry__screen={"name": "empty"})
    with pytest.raises(ValueError, match="no conditions"):
        eng.run_backtest(cfg)


def test_scanner_rule_criteria_validate_as_a_screen():
    # The live scanner's criteria dict (app/schemas/schemas.py ScreenerCriteria) loads unchanged
    from app.schemas.schemas import ScreenerCriteria
    crit = ScreenerCriteria(rsi_min=55, moving_average="GOLDEN_CROSS", breakout="DAY_HIGH", min_volume_ratio=2).model_dump()
    req = BacktestRunRequest.model_validate({"entry": {"pattern": "custom_screen", "screen": crit}})
    assert req.entry.screen.active_conditions() == 6  # incl. the scanner's default price band


# ----------------------------------------------------------------------------- futures
def _futures(presets, **extra):
    kw = dict(portfolio__instrument="futures", portfolio__initial_capital=10_000_000.0,
              portfolio__max_positions=10, portfolio__max_alloc_pct=10.0)
    kw.update(extra)
    return _with(presets["hps_alpha_momentum"], **kw)


def test_futures_trade_whole_lots_and_the_books_balance(store, presets):
    r = eng.run_backtest(_futures(presets))
    k = r["kpis"]
    trades = r["trades"]
    assert len(trades) > 100
    lot_arr = store.arrays["lot_size"]
    for t in trades:
        f = t["futures"]
        s_i = store.key_to_idx[t["security_key"]]
        e = store.date_to_idx[t["entry_date"]]
        assert f["lots"] >= 1 and f["lot_size"] == int(round(float(lot_arr[e, s_i])))
        ratio = float(store.arrays["raw_close"][e, s_i]) / float(store.arrays["adj_close"][e, s_i])
        assert t["qty"] == pytest.approx(f["lots"] * float(lot_arr[e, s_i]) * ratio, rel=1e-6, abs=0.01)
        assert f["margin"] == pytest.approx(t["qty"] * t["entry_price"] * 0.20, rel=1e-3)
    # Equity = start + every trade's net P&L (open trades marked at the last close, no exit charges)
    total = sum(t["net_pnl"] for t in trades)
    assert k["final_equity"] == pytest.approx(k["initial_capital"] + total, abs=len(trades) * 0.02)
    assert r["funnel"]["rolls"] == sum(t["futures"]["rolls"] for t in trades)
    assert k["total_costs"] == pytest.approx(sum(t["costs"] for t in trades), rel=1e-4)


def test_futures_carry_and_rolls_are_charged(presets):
    free = eng.run_backtest(_futures(presets, portfolio__carry_pct=0.0))
    paid = eng.run_backtest(_futures(presets, portfolio__carry_pct=7.0))
    assert paid["kpis"]["final_equity"] < free["kpis"]["final_equity"]
    t = next(x for x in paid["trades"] if x["hold_days"] > 40 and not x["is_open"])
    entry, exit_ = datetime.date.fromisoformat(t["entry_date"]), datetime.date.fromisoformat(t["exit_date"])
    months_crossed = (exit_.year - entry.year) * 12 + exit_.month - entry.month
    assert 1 <= t["futures"]["rolls"] <= months_crossed
    # ~7% a year on the contract value, for the calendar days held
    approx = t["qty"] * t["entry_price"] * 0.07 * (exit_ - entry).days / 365
    assert 0.5 * approx < t["futures"]["carry_cost"] < 2.0 * approx


def test_a_lot_that_does_not_fit_is_skipped_and_explained(presets):
    r = eng.run_backtest(_with(presets["hps_alpha_momentum"], portfolio__instrument="futures"))
    assert r["funnel"]["passed_up"]["lot_too_big"] > 100
    assert any("one futures lot" in n for n in r["notes"])


def test_leverage_scales_exposure(presets):
    one = eng.run_backtest(_futures(presets))
    two = eng.run_backtest(_futures(presets, portfolio__leverage=2.0))
    assert two["funnel"]["avg_invested_pct"] > 1.5 * one["funnel"]["avg_invested_pct"]


def test_futures_only_for_fo_stocks(presets):
    with pytest.raises(ValueError, match="only for F&O"):
        eng.run_backtest(_futures(presets, universe="TOP500_PIT"))


def test_idle_cash_interest_is_off_by_default_and_adds_up(presets):
    base = presets["hps_alpha_momentum"]
    plain = eng.run_backtest(base)
    paid = eng.run_backtest(_with(base, portfolio__cash_interest_pct=6.0))
    assert plain["kpis"]["interest_earned"] == 0.0
    assert paid["kpis"]["interest_earned"] > 0 and paid["kpis"]["final_equity"] > plain["kpis"]["final_equity"]


def test_exact_lot_sizes_match_nse_files(store):
    """From July 2024 the bundle's lots are NSE's own (NewBrdLotQty) for every F&O stock."""
    zips = sorted(glob.glob(os.path.join(FO_ZIPS, "fo_2025_03_*.zip")))
    if not zips:
        pytest.skip("cached F&O zips not present")
    with open(zips[0], "rb") as f:
        zf = zipfile.ZipFile(io.BytesIO(f.read()))
    df = pd.read_csv(zf.open(zf.namelist()[0]))
    stf = df[df["FinInstrmTp"] == "STF"].drop_duplicates("TckrSymb").set_index("TckrSymb")["NewBrdLotQty"]
    day = next(i for i, d in enumerate(store.dates) if d.startswith("2025-03"))
    checked = 0
    for sym in ("RELIANCE", "SBIN", "TCS", "INFY", "HDFCBANK", "TATASTEEL"):
        if sym in stf.index and sym in store.symbols:
            assert float(store.arrays["lot_size"][day, store.symbols.index(sym)]) == float(stf[sym]), sym
            checked += 1
    assert checked >= 4
