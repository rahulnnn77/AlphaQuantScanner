"""
Bias and accounting tests for the point-in-time F&O backtester.

Run from backend/:   python3 -m pytest tests/test_backtest_bias.py -q

They read the real bundle in backend/data/backtest_bundle (build it first with
scripts/build_backtest_bundle.py). Nothing here touches the network or writes to the bundle.

What each group guards against:
  * look-ahead      - builder indicators and the engine must not change when future bars change
  * survivorship    - delisted / merged names stay in the universe
  * bad adjustment  - no fake one-day crashes from missed splits / bonuses
  * warm-up         - no trade before its indicators exist; warm-up rows are never tradable
  * accounting      - every signal is accounted for; trade P&L adds up to the equity change
  * execution rules - buy-stop fills and turnover caps stay inside their stated bounds
"""
import copy
import importlib.util
import os
import sys

import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.schemas.backtest import BacktestRunRequest  # noqa: E402
from app.services import backtest_engine as eng  # noqa: E402


def _load_builder():
    path = os.path.join(BACKEND_DIR, "scripts", "build_backtest_bundle.py")
    spec = importlib.util.spec_from_file_location("build_backtest_bundle", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


builder = _load_builder()

PRESET_IDS = ["52w_high_momentum", "trendline_breakout", "hps_alpha_momentum"]
CUT_DATE = "2023-06-30"  # truncation point for the causality tests

# Real one-day moves beyond the -40% / +60% band, checked by hand against NSE prices.
PRICE_JUMP_ALLOWLIST = {
    ("YESBANK", "2020-03-06"),  # RBI moratorium crash
}


# ----------------------------------------------------------------------------- fixtures / helpers
@pytest.fixture(scope="module")
def store():
    return eng.get_store()


@pytest.fixture(scope="module")
def presets():
    return {p.id: p.config for p in eng.get_presets()}


def _cfg(presets, pid, **changes):
    """Deep copy of a preset with overrides; nested fields use double underscores, e.g. exit__max_hold_days=5."""
    data = presets[pid].model_dump(by_alias=True)  # alias names, as the UI sends them
    for path, val in changes.items():
        node = data
        *parents, leaf = path.split("__")
        for p in parents:
            node = node[p]
        node[leaf] = val
    return BacktestRunRequest.model_validate(data)


def _run(cfg, store=None):
    return eng.run_backtest(cfg, store=store)


def _trade_key(t):
    return (t["security_key"], t["signal_date"], t["entry_date"], t["exit_date"], t["qty"],
            round(t["entry_price"], 4), round(t["exit_price"], 4), t["exit_reason"])


def _future_scrambled_store(store, cut_idx, seed=7):
    """In-memory copy of the store with every row after cut_idx replaced by noise."""
    rng = np.random.default_rng(seed)
    fake = copy.copy(store)
    fake.first_finite = {}
    fake.arrays = {}
    for name, arr in store.arrays.items():
        a = np.array(arr, copy=True)
        tail = a[cut_idx + 1:]
        if a.dtype.kind == "u":
            tail[...] = rng.integers(0, 2, size=tail.shape).astype(a.dtype)
        else:
            tail[...] = (np.abs(rng.normal(1.0, 0.5, size=tail.shape)) * np.nanmedian(a[:cut_idx + 1])).astype(a.dtype)
        fake.arrays[name] = a
    fake.tl_events = {}
    for k, ev in store.tl_events.items():
        ev = np.array(ev, copy=True)
        keep = ev[ev[ev.dtype.names[0]] <= cut_idx] if ev.dtype.names else ev
        fake.tl_events[k] = keep
    fake.nifty50_close = np.array(store.nifty50_close, copy=True)
    fake.nifty50_close[cut_idx + 1:] = rng.uniform(5000, 30000, size=len(fake.nifty50_close) - cut_idx - 1)
    return fake


# ----------------------------------------------------------------------------- builder causality
def _random_ohlc(n=400, seed=1):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    o = c * np.exp(rng.normal(0, 0.005, n))
    h = np.maximum(o, c) * np.exp(np.abs(rng.normal(0, 0.01, n)))
    lo = np.minimum(o, c) * np.exp(-np.abs(rng.normal(0, 0.01, n)))
    return o.astype(np.float32), h.astype(np.float32), lo.astype(np.float32), c.astype(np.float32)


def _perturb_after(arrs, cut, seed=99):
    rng = np.random.default_rng(seed)
    out = []
    for a in arrs:
        b = a.copy()
        b[cut + 1:] = b[cut + 1:] * rng.uniform(0.5, 2.0, size=len(b) - cut - 1).astype(np.float32)
        out.append(b)
    return out


def test_ema_is_causal():
    _, _, _, c = _random_ohlc()
    cut = 250
    (c2,) = _perturb_after([c], cut)
    np.testing.assert_array_equal(builder._compute_ema_1d(c, 21)[:cut + 1], builder._compute_ema_1d(c2, 21)[:cut + 1])


def test_adx_is_causal():
    o, h, lo, c = _random_ohlc()
    cut = 250
    h2, l2, c2 = _perturb_after([h, lo, c], cut)
    a1 = builder._compute_adx_1d(h, lo, c)[:cut + 1]
    a2 = builder._compute_adx_1d(h2, l2, c2)[:cut + 1]
    np.testing.assert_array_equal(np.nan_to_num(a1, nan=-1), np.nan_to_num(a2, nan=-1))


@pytest.mark.parametrize("k", [3, 5, 8])
def test_trendline_detector_is_causal(k):
    # Many seeds so at least some breakouts are found before the cut.
    found = 0
    for seed in range(12):
        o, h, _, c = _random_ohlc(n=500, seed=seed)
        cut = 320
        o2, h2, c2 = _perturb_after([o, h, c], cut, seed=seed + 100)
        idx = np.arange(len(c))
        ev1 = [e for e in builder._detect_causal_trendlines_for_stock(0, idx, o, h, c, k=k) if e[0] <= cut]
        ev2 = [e for e in builder._detect_causal_trendlines_for_stock(0, idx, o2, h2, c2, k=k) if e[0] <= cut]
        assert [tuple(map(float, e)) for e in ev1] == [tuple(map(float, e)) for e in ev2]
        # Every pivot used was confirmed (k bars after it) on or before the breakout bar.
        for e in ev1:
            assert e[3] + k <= e[0] and e[2] < e[3]
        found += len(ev1)
    assert found > 0, "synthetic data produced no trendline breakouts; the test checked nothing"


# ----------------------------------------------------------------------------- engine causality
@pytest.mark.parametrize("pid", PRESET_IDS)
def test_truncated_run_matches_full_run(presets, store, pid):
    full = _run(presets[pid])
    cut = _run(_cfg(presets, pid, end_date=CUT_DATE))
    eq_full = {r["date"]: r["equity"] for r in full["equity_curve"]}
    for r in cut["equity_curve"][:-1]:
        assert eq_full[r["date"]] == pytest.approx(r["equity"], abs=1e-6), r["date"]
    # The last day only differs in how open positions are valued (both mark to the close).
    last = cut["equity_curve"][-1]
    assert eq_full[last["date"]] == pytest.approx(last["equity"], abs=1e-6)
    closed_full = {_trade_key(t) for t in full["trades"] if not t["is_open"] and t["exit_date"] <= CUT_DATE}
    closed_cut = {_trade_key(t) for t in cut["trades"] if not t["is_open"]}
    assert closed_full == closed_cut


@pytest.mark.parametrize("pid", PRESET_IDS)
def test_run_never_reads_rows_after_end_date(presets, store, pid):
    cut_idx = store.date_to_idx[CUT_DATE]
    cfg = _cfg(presets, pid, end_date=CUT_DATE)
    real = _run(cfg)
    fake = _run(cfg, store=_future_scrambled_store(store, cut_idx))
    assert [_trade_key(t) for t in real["trades"]] == [_trade_key(t) for t in fake["trades"]]
    assert [r["equity"] for r in real["equity_curve"]] == [r["equity"] for r in fake["equity_curve"]]
    assert real["funnel"] == fake["funnel"]


def test_buy_stop_never_reads_rows_after_end_date(presets, store):
    cut_idx = store.date_to_idx[CUT_DATE]
    cfg = _cfg(presets, "52w_high_momentum", end_date=CUT_DATE, entry__fill="buy_stop")
    real = _run(cfg)
    fake = _run(cfg, store=_future_scrambled_store(store, cut_idx))
    assert [_trade_key(t) for t in real["trades"]] == [_trade_key(t) for t in fake["trades"]]


# ----------------------------------------------------------------------------- survivorship & data
def test_delisted_names_are_in_the_universe(store):
    for sym in ("HDFC", "MINDTREE", "IDFC"):
        assert sym in store.symbols, sym
        assert store.is_delisted[store.symbols.index(sym)], sym
    assert sum(store.is_delisted) >= 5


def test_no_unadjusted_price_jumps(store):
    close = np.asarray(store.arrays["adj_close"], dtype=np.float64)
    opn = np.asarray(store.arrays["adj_open"], dtype=np.float64)
    valid = np.asarray(store.arrays["valid"]).astype(bool)
    bad = set()
    for s in range(store.N):
        v = np.flatnonzero(valid[:, s])
        if len(v) < 2:
            continue
        prev_c = close[v[:-1], s]
        for ratio in (opn[v[1:], s] / prev_c, close[v[1:], s] / prev_c):
            for b in np.flatnonzero((ratio < 0.6) | (ratio > 1.6)):
                bad.add((store.symbols[s], store.dates[v[b + 1]]))
    assert bad <= PRICE_JUMP_ALLOWLIST, sorted(bad - PRICE_JUMP_ALLOWLIST)


def test_raw_close_is_not_back_adjusted(store):
    # min_price filters on raw_close; it must stay the traded price (BAJAJFINSV traded ~17,000 before its 2022 split).
    s = store.symbols.index("BAJAJFINSV")
    assert float(store.arrays["raw_close"][store.date_to_idx["2022-09-12"], s]) > 15000


# ----------------------------------------------------------------------------- warm-up
def test_warmup_rows_are_never_tradable(store):
    f = store.first_tradable_idx
    assert f > 0, "bundle has no warm-up history"
    assert int(np.asarray(store.arrays["in_fo_pit"][:f]).sum()) == 0
    assert eng.get_presets_payload()["dataset_meta"]["min_date"] == store.dates[f]


@pytest.mark.parametrize("pid", PRESET_IDS)
def test_presets_start_without_warmup_clamp(presets, pid):
    r = _run(presets[pid])
    assert r["meta"]["start_date"] == presets[pid].start_date
    assert not r["meta"]["warmup_adjusted"]
    assert min(t["entry_date"] for t in r["trades"]) >= presets[pid].start_date


def test_every_52w_signal_had_its_indicators(presets, store):
    r = _run(presets["52w_high_momentum"])
    ph = store.arrays["prior_high_252"]
    sma = store.arrays["sma_200"]
    for t in r["trades"]:
        i, s = store.date_to_idx[t["signal_date"]], store.key_to_idx[t["security_key"]]
        assert np.isfinite(ph[i, s]) and np.isfinite(sma[i, s]), (t["symbol"], t["signal_date"])


def test_early_start_is_clamped_to_indicator_warmup(presets):
    r = _run(_cfg(presets, "52w_high_momentum", start_date="2019-01-01"))
    assert r["meta"]["start_date"] >= "2020-01-01"


# ----------------------------------------------------------------------------- accounting
def _variants(presets):
    yield "52w", presets["52w_high_momentum"]
    yield "trendline", presets["trendline_breakout"]
    yield "hps", presets["hps_alpha_momentum"]
    yield "52w_buystop", _cfg(presets, "52w_high_momentum", entry__fill="buy_stop")
    yield "hps_buystop", _cfg(presets, "hps_alpha_momentum", entry__fill="buy_stop", exit__stop_anchor="breakout_level")
    yield "52w_turnover", _cfg(presets, "52w_high_momentum", portfolio__max_turnover_pct=0.005)
    yield "52w_risk", _cfg(presets, "52w_high_momentum", portfolio__sizing_mode="risk_pct", portfolio__risk_per_trade_pct=0.5)


def test_funnel_and_pnl_identities(presets):
    for name, cfg in _variants(presets):
        r = _run(cfg)
        f, k, trades = r["funnel"], r["kpis"], r["trades"]
        assert f["signals"] == f["taken"] + sum(f["passed_up"].values()), name
        assert f["taken"] == len(trades), name
        assert f["still_open"] == sum(t["is_open"] for t in trades) == k["open_trades"], name
        assert sum(f["size_set_by"].values()) == f["taken"], name
        assert k["total_trades"] == sum(not t["is_open"] for t in trades), name
        pnl = sum(t["net_pnl"] for t in trades)
        assert pnl == pytest.approx(k["final_equity"] - k["initial_capital"], abs=0.5 + 0.01 * len(trades)), name
        assert all(t["exit_reason"] == "OPEN" for t in trades if t["is_open"]), name
        assert all(t["costs"] >= 0 for t in trades), name


def test_open_trades_carry_no_exit_costs(presets, store):
    r = _run(presets["52w_high_momentum"])
    last = r["meta"]["end_date"]
    for t in (t for t in r["trades"] if t["is_open"]):
        assert t["exit_date"] == last
        s = store.key_to_idx[t["security_key"]]
        assert t["exit_price"] == pytest.approx(float(store.arrays["adj_close"][store.date_to_idx[last], s]), rel=1e-5)


def test_each_exit_rule_fires(presets):
    seen = set()
    for cfg in (
        presets["52w_high_momentum"],
        _cfg(presets, "trendline_breakout", exit__max_hold_days=5),
        _cfg(presets, "52w_high_momentum", exit__exit_on_index_drop=True),
        _cfg(presets, "52w_high_momentum", exit__stop_loss_mode="close"),
        _cfg(presets, "52w_high_momentum", exit__target_pct=10.0),
    ):
        seen |= {t["exit_reason"] for t in _run(cfg)["trades"]}
    for reason in ("STOP_LOSS", "TRAIL_EMA_21", "MAX_HOLD", "UNIVERSE_DROP", "STOP_LOSS_CLOSE", "TARGET", "OPEN"):
        assert reason in seen, (reason, sorted(seen))


# ----------------------------------------------------------------------------- execution rules
@pytest.mark.parametrize("pid", ["52w_high_momentum", "hps_alpha_momentum"])
def test_buy_stop_fill_bounds(presets, store, pid):
    cfg = _cfg(presets, pid, entry__fill="buy_stop")
    slip = cfg.portfolio.slippage_pct / 100.0
    r = _run(cfg)
    assert r["trades"]
    for t in r["trades"]:
        i, s = store.date_to_idx[t["entry_date"]], store.key_to_idx[t["security_key"]]
        level = t["pattern_meta"]["breakout_level"]  # rounded to 2 decimals, hence the 0.006 slack
        o, h = float(store.arrays["adj_open"][i, s]), float(store.arrays["adj_high"][i, s])
        assert t["entry_date"] == t["signal_date"]
        assert h >= level - 0.006, "filled on a day the price never reached the level"
        assert t["entry_price"] == pytest.approx(max(o, level) * (1 + slip), abs=0.02)


def test_turnover_cap_is_respected(presets, store):
    pct = 0.005
    r = _run(_cfg(presets, "52w_high_momentum", portfolio__max_turnover_pct=pct))
    capped = 0
    for t in r["trades"]:
        i, s = store.date_to_idx[t["entry_date"]], store.key_to_idx[t["security_key"]]
        cap = pct / 100.0 * float(store.arrays["turnover_med_20"][i, s])
        assert t["qty"] * t["entry_price"] <= cap * 1.0001 + t["entry_price"], t["symbol"]
        capped += t["pattern_meta"]["size_set_by"] == "turnover"
    assert capped > 0, "cap never bound; lower pct so the test checks something"


def test_invalid_combinations_are_rejected(presets):
    with pytest.raises(ValueError):
        _run(_cfg(presets, "trendline_breakout", entry__fill="buy_stop"))
    with pytest.raises(ValueError):
        _run(_cfg(presets, "52w_high_momentum", entry__fill="buy_stop", exit__stop_anchor="signal_close"))


# ----------------------------------------------------------------------------- reproducibility
def test_preset_round_trip_keeps_hash(presets):
    for pid, cfg in presets.items():
        again = BacktestRunRequest.model_validate(cfg.model_dump())
        assert eng.compute_config_hash(again, "v") == eng.compute_config_hash(cfg, "v"), pid


def test_engine_version_is_part_of_hash(presets, monkeypatch):
    cfg = presets["52w_high_momentum"]
    h1 = eng.compute_config_hash(cfg, "v")
    monkeypatch.setattr(eng, "ENGINE_VERSION", eng.ENGINE_VERSION + "-x")
    assert eng.compute_config_hash(cfg, "v") != h1


def test_runs_are_deterministic(presets):
    a = _run(presets["trendline_breakout"])
    b = _run(presets["trendline_breakout"])
    a["meta"].pop("compute_ms")
    b["meta"].pop("compute_ms")
    assert a == b
