"""
Regression tests for the Phase 1/2 audit fixes:
  C1  live signals never run on a stale price history
  H1  a partial booking stays inside its trade (no inflated trade count / win rate)
  H2  Stage-2 checks a rising 200-day SMA and RS >= 70, and the rules say so
  H3  the 10-day EMA pullback runs
  H4  a missing or mis-shaped indicator file is an error, not a silent no-op
  H5  live triggers for the new setups match the backtest's signals on the same day
"""
import datetime
import os
import sys

import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.schemas.backtest import BacktestRunRequest  # noqa: E402
from app.services import backtest_engine as eng  # noqa: E402
from app.services import backtest_signals as sig  # noqa: E402
from app.services.backtest_indicators import phase2_last_two  # noqa: E402
from app.services.backtest_rules import describe_rules  # noqa: E402

PHASE2 = ("atr_14", "st_10_3_dir", "st_10_3_val", "vcp_tightness", "bb_upper", "squeeze_on")


@pytest.fixture(scope="module")
def store():
    st = eng.get_store()
    if any(n not in st.arrays for n in PHASE2):
        pytest.skip("bundle has no Phase 2 indicators")
    return st


@pytest.fixture(scope="module")
def presets():
    return {p.id: p.config for p in eng.get_presets()}


def _with(cfg, **paths):
    data = cfg.model_dump(by_alias=True)
    for path, val in paths.items():
        node = data
        *parents, leaf = path.split("__")
        for p in parents:
            node = node[p]
        node[leaf] = val
    return BacktestRunRequest.model_validate(data)


def _rules_text(req):
    return " ".join(r["title"] + " " + r["detail"] for sec in describe_rules(req) for r in sec["rules"])


# ----------------------------------------------------------------------------- H1
def test_partial_booking_does_not_add_trades_or_change_equity(presets):
    base = presets["52w_high_momentum"]
    plain = eng.run_backtest(base)
    booked = eng.run_backtest(_with(base, exit__partial_book_at_pct=20.0))
    assert booked["funnel"]["partial_books"] > 20
    # Same entries, so the same number of trades; the booked leg lives inside each trade
    assert booked["kpis"]["total_trades"] == plain["kpis"]["total_trades"]
    ids = [t["id"] for t in booked["trades"]]
    assert ids == list(range(ids[0], ids[0] + len(ids))), "trade ids must be consecutive"
    k = booked["kpis"]
    assert k["final_equity"] == pytest.approx(k["initial_capital"] + sum(t["net_pnl"] for t in booked["trades"]), abs=1.0)


def test_partial_booking_with_futures_is_refused(presets):
    cfg = _with(presets["hps_alpha_momentum"], portfolio__instrument="futures", exit__partial_book_at_pct=10.0)
    with pytest.raises(ValueError, match="shares only"):
        eng.run_backtest(cfg)


# ----------------------------------------------------------------------------- H2
def test_stage2_requires_rising_200_sma_and_rs_70(store, presets):
    cfg = _with(presets["52w_high_momentum"], filters__stage2_template=True)
    r = eng.run_backtest(cfg)
    assert r["kpis"]["total_trades"] > 20
    sma = store.arrays["sma_200"]
    rs = store.arrays["rs_rank_63"]
    for t in r["trades"]:
        s_i = store.key_to_idx[t["security_key"]]
        d = store.date_to_idx[t["signal_date"]]
        assert sma[d, s_i] > sma[d - eng.STAGE2_SLOPE_BARS, s_i]
        assert rs[d, s_i] >= eng.STAGE2_MIN_RS
    txt = _rules_text(cfg)
    assert "20 sessions earlier" in txt and "RS rank of at least 70" in txt


# ----------------------------------------------------------------------------- H3
def test_ema10_pullback_runs(presets):
    cfg = _with(presets["52w_high_momentum"], entry__pattern="ema_pullback", entry__params__pullback_ma="ema_10")
    assert eng.run_backtest(cfg)["kpis"]["total_trades"] > 0
    assert "10-day EMA" in _rules_text(cfg)


# ----------------------------------------------------------------------------- H4
@pytest.mark.parametrize("path,value,array", [
    ("entry__pattern", "supertrend_flip", "st_10_3_dir"),
    ("entry__pattern", "vcp_breakout", "vcp_tightness"),
    ("entry__pattern", "bb_squeeze", "squeeze_on"),
    ("exit__trailing_ma", "atr_chandelier", "atr_14"),
    ("exit__trailing_ma", "supertrend_10_3", "st_10_3_dir"),
])
def test_missing_indicator_is_an_error(store, presets, path, value, array):
    saved = store.arrays.pop(array)
    try:
        with pytest.raises(ValueError, match="augment_phase2_indicators"):
            eng.run_backtest(_with(presets["52w_high_momentum"], **{path: value}))
    finally:
        store.arrays[array] = saved


def test_misshaped_indicator_file_is_ignored(tmp_path, store):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    src = store.bundle_dir
    for fn in os.listdir(src):
        if fn.endswith(".npy") or fn == "meta.json":
            os.symlink(os.path.join(src, fn), bundle / fn)
    os.remove(bundle / "atr_14.npy")
    np.save(bundle / "atr_14.npy", np.zeros((store.T - 5, store.N), dtype=np.float32))  # left from an older build
    st2 = eng.BacktestStore(str(bundle))
    st2.ensure_loaded()
    assert "atr_14" not in st2.arrays and "atr_14" in st2.stale_arrays
    assert "st_10_3_dir" in st2.arrays


# ----------------------------------------------------------------------------- C1
def _ist(y, m, d, hh=16, mm=30):
    return datetime.datetime(y, m, d, hh, mm, tzinfo=sig.IST)


def test_bundle_alignment_modes(store):
    last = datetime.date.fromisoformat(store.dates[-1])
    nxt = last + datetime.timedelta(days=1)
    while not sig._is_session(nxt):
        nxt += datetime.timedelta(days=1)
    later = nxt + datetime.timedelta(days=1)
    while not sig._is_session(later):
        later += datetime.timedelta(days=1)
    at = lambda d, hh=16: sig.bundle_alignment(store, _ist(d.year, d.month, d.day, hh))  # noqa: E731
    assert at(last)["mode"] == "same_day" and at(last)["base_t"] == store.T - 2
    assert at(nxt)["mode"] == "append" and at(nxt)["base_t"] == store.T - 1
    assert at(nxt, hh=8)["mode"] == "same_day"          # before 9:15 the live quote is still the last session
    assert at(later)["mode"] == "stale"


def _snap(**kw):
    base = {"as_of": "x", "signal_date": "x", "count": 0, "rows": [], "bundle_stale": False,
            "nifty_above_sma200": True, "nifty_above_ema50": True,
            "bundle_last_date": "2026-12-11", "live_session_date": "2026-12-14"}
    base.update(kw)
    return base


def test_stale_history_pauses_history_based_signals(presets):
    stale = _snap(bundle_stale=True)
    for pat in ("hps_alpha", "supertrend_flip", "bb_squeeze", "vcp_breakout", "ema_pullback", "trendline_breakout"):
        out = sig.scan_signals_for_config(_with(presets["52w_high_momentum"], entry__pattern=pat), snapshot=stale)
        assert out["triggered"] == [] and "2026-12-11" in out["note"], pat
    # A regime filter also needs the history
    out = sig.scan_signals_for_config(_with(presets["52w_high_momentum"], filters__nifty_regime="above_sma200"),
                                      snapshot=stale)
    assert "paused" in out["note"].lower()


def test_unknown_nifty_level_pauses_regime_strategies(presets):
    cfg = _with(presets["52w_high_momentum"], filters__nifty_regime="above_ema50")
    out = sig.scan_signals_for_config(cfg, snapshot=_snap(nifty_above_ema50=None))
    assert out["triggered"] == [] and "NIFTY 50 level" in out["note"]


# ----------------------------------------------------------------------------- H5 / C1 parity
def test_live_indicator_replay_matches_bundle(store):
    """Today's values computed from history + today's bar equal the bundle's stored values for that day."""
    A = store.arrays
    t = store.T - 1
    checked = 0
    for s_i in range(0, store.universe_columns("NIFTY_FO_PIT"), 7):
        if A["valid"][t, s_i] != 1:
            continue
        v = np.flatnonzero(np.asarray(A["valid"][: t + 1, s_i]) == 1)[-sig._HIST_BARS - 1:]
        cols = [np.asarray(A[n][v, s_i], dtype=np.float64) for n in ("adj_high", "adj_low", "adj_close", "adj_volume")]
        got = phase2_last_two(*cols)
        pairs = {"st_dir": "st_10_3_dir", "st_val": "st_10_3_val", "bb_upper": "bb_upper",
                 "squeeze_on": "squeeze_on", "vcp_tightness": "vcp_tightness", "atr_14": "atr_14",
                 "prior_high_20": "prior_high_20", "vol_sma_10": "vol_sma_10", "vol_sma_20": "vol_sma_20"}
        for k, arr_name in pairs.items():
            want = float(A[arr_name][t, s_i])
            if np.isfinite(want):
                assert got[k] == pytest.approx(want, rel=2e-4, abs=1e-3), (store.symbols[s_i], k)
        checked += 1
    assert checked > 20


def _fake_snapshot(store, t, monkeypatch):
    """The live snapshot for past day t, with day t's stored bar standing in for the live TradingView quote."""
    A = store.arrays
    monkeypatch.setattr(sig, "bundle_alignment", lambda st, now_ist=None: {
        "mode": "append", "base_t": t - 1, "bundle_last_date": store.dates[t - 1], "live_session_date": store.dates[t]})

    class _Resp:
        def __init__(self, data):
            self._d = data

        def raise_for_status(self):
            pass

        def json(self):
            return {"data": self._d}

    def fake_post(url, json=None, timeout=None):
        out = []
        for tk in json["symbols"]["tickers"]:
            sym = tk.split(":")[1]
            if sym == "NIFTY":
                out.append({"s": tk, "d": [None] * 3 + [float(store.nifty50_close[t])] + [None] * 15})
                continue
            c = store.symbols.index(sym)
            if A["valid"][t, c] != 1:
                continue
            o, h, lo, cl, v = (float(A[n][t, c]) for n in ("adj_open", "adj_high", "adj_low", "adj_close", "adj_volume"))
            pc = float(A["adj_close"][t - 1, c])
            out.append({"s": tk, "d": [o, h, lo, cl, v, (cl / pc - 1) * 100, 1.0, 1.0, 1.0, 20.0, 50.0,
                                       h, h, h, h, h, v, cl * v, 0.0]})
        return _Resp(out)

    monkeypatch.setattr(sig.requests, "post", fake_post)
    sig._SNAPSHOT_CACHE["data"] = None
    snap = sig.fetch_fo_live_snapshot(force=True)
    sig._SNAPSHOT_CACHE["data"] = None
    return snap


def _backtest_signal_set(store, pattern, t, cols):
    A = store.arrays

    def g(n, tt):
        return np.asarray(A[n][tt, cols], dtype=np.float64)

    if pattern in eng.QUICK_LEVELS:
        req = BacktestRunRequest.model_validate({"entry": {"pattern": pattern}})
        m = eng.quick_setup_mask(A, pattern, req.entry.params, t, t + 1)[0, cols]
        return {store.symbols[cols[i]].upper() for i in np.flatnonzero(m & (A["valid"][t, cols] == 1))}
    c, cp = g("adj_close", t), g("adj_close", t - 1)
    with np.errstate(invalid="ignore"):
        if pattern == "supertrend_flip":
            m = (g("st_10_3_dir", t) > 0) & (g("st_10_3_dir", t - 1) < 0)
        elif pattern == "bb_squeeze":
            m = (g("squeeze_on", t) > 0.5) & (c > g("bb_upper", t)) & (cp <= g("bb_upper", t - 1))
        elif pattern == "vcp_breakout":
            m = ((g("vcp_tightness", t) <= 0.55) & (g("vol_sma_10", t) <= g("vol_sma_20", t) * 1.05)
                 & (c > g("prior_high_20", t)) & (cp <= g("prior_high_20", t - 1)))
        else:  # ema_pullback on the 21-day EMA
            ma = g("ema_21", t)
            m = ((g("ema_50", t) > g("sma_200", t)) & (g("adj_low", t) <= ma * 1.01) & (c > ma)
                 & (c > g("adj_open", t)) & (c > cp))
    return {store.symbols[cols[i]].upper() for i in np.flatnonzero(m & (A["valid"][t, cols] == 1))}


@pytest.mark.parametrize("t_back", [12, 62, 112, 162])
def test_live_triggers_match_backtest_signals(store, monkeypatch, t_back):
    t = store.T - t_back
    snap = _fake_snapshot(store, t, monkeypatch)
    assert snap["data_mode"] == "append" and snap["nifty_above_sma200"] is not None
    cols = np.array([store.symbols.index(r["symbol"]) for r in snap["rows"]])
    loose = {"min_price": 0, "min_avg_turnover_cr": 0, "above_sma200": False, "min_vol_ratio_20d": 0,
             "min_adx_14": 0, "min_rs_rank": 0, "rs_vs_nifty_positive": False}
    for pat in ("supertrend_flip", "bb_squeeze", "vcp_breakout", "ema_pullback", *eng.QUICK_LEVELS):
        cfg = BacktestRunRequest.model_validate({"entry": {"pattern": pat}, "filters": loose})
        live = {c["symbol"] for c in sig.scan_signals_for_config(cfg, snapshot=snap)["triggered"]}
        want = _backtest_signal_set(store, pat, t, cols)
        if len(want) <= 25:   # the live list shows at most 25
            assert live == want, (store.dates[t], pat, sorted(live ^ want))
        else:
            assert live <= want and len(live) == 25
