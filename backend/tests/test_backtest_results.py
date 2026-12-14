"""
Tests for what the results page shows: the plain-language rules and each trade's path.

Run from backend/:   python3 -m pytest tests/test_backtest_results.py -q
"""
import os
import re
import sys

import numpy as np
import pytest
from pydantic import BaseModel

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.schemas.backtest import BacktestRunRequest, BacktestRunResponse  # noqa: E402
from app.services import backtest_engine as eng  # noqa: E402
from app.services.backtest_rules import describe_rules  # noqa: E402


@pytest.fixture(scope="module")
def presets():
    return {p.id: p.config for p in eng.get_presets()}


@pytest.fixture(scope="module")
def store():
    return eng.get_store()


def _with(cfg: BacktestRunRequest, changes: dict) -> BacktestRunRequest:
    data = cfg.model_dump()
    for path, val in changes.items():
        node = data
        *parents, leaf = path.split(".")
        for p in parents:
            node = node[p]
        node[leaf] = val
    return BacktestRunRequest.model_validate(data)


def _leaf_paths(model: type, prefix: str = ""):
    for name, field in model.model_fields.items():
        ann = field.annotation
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            yield from _leaf_paths(ann, f"{prefix}{name}.")
        else:
            yield f"{prefix}{name}"


# Settings shown elsewhere on the page, or with nothing to say.
NOT_IN_RULES = {
    "benchmark": "one benchmark; named in the hero and chart",
    "start_date": "shown in the results paragraph",
    "end_date": "shown in the results paragraph",
    "portfolio.execution_timing": "single allowed value",
    "entry.params.pivot_left": "alias of pivot_k",
}

# For every other setting: (preset to start from, extra changes that make the setting matter, new value)
CHANGES = {
    "entry.pattern": ("52w_high_momentum", {}, "hps_alpha"),
    "entry.fill": ("52w_high_momentum", {}, "buy_stop"),
    "entry.params.lookback_days": ("52w_high_momentum", {}, 126),
    "entry.params.breakout_buffer_pct": ("52w_high_momentum", {}, 1.0),
    "entry.params.pivot_k": ("trendline_breakout", {}, 8),
    "entry.params.min_touches": ("trendline_breakout", {}, 3),
    "entry.params.min_span_bars": ("trendline_breakout", {}, 30),
    "entry.params.max_span_bars": ("trendline_breakout", {}, 60),
    "entry.params.min_range_pct": ("52w_high_momentum", {"entry.pattern": "defender_bullish"}, 4.0),
    "entry.params.pullback_ma": ("52w_high_momentum", {"entry.pattern": "ema_pullback"}, "ema_50"),
    "entry.params.vcp_max_tightness": ("52w_high_momentum", {"entry.pattern": "vcp_breakout"}, 0.45),
    "entry.params.fast_ma": ("52w_high_momentum", {"entry.pattern": "ma_crossover"}, "ema_10"),
    "entry.params.slow_ma": ("52w_high_momentum", {"entry.pattern": "ma_crossover"}, "ema_63"),
    "entry.params.rsi_level": ("52w_high_momentum", {"entry.pattern": "rsi_reversal"}, 40.0),
    "entry.params.macd_zone": ("52w_high_momentum", {"entry.pattern": "macd_cross"}, "below_zero"),
    "entry.params.range_setup": ("52w_high_momentum", {"entry.pattern": "inside_bar_breakout"}, "nr7"),
    "entry.params.vol_breakout_days": ("52w_high_momentum", {"entry.pattern": "volume_breakout"}, 50),
    "entry.params.vol_mult": ("52w_high_momentum", {"entry.pattern": "volume_breakout"}, 3.0),
    "filters.min_price": ("52w_high_momentum", {}, 100.0),
    "filters.min_avg_turnover_cr": ("52w_high_momentum", {}, 25.0),
    "filters.above_sma200": ("52w_high_momentum", {}, False),
    "filters.sma50_above_sma200": ("52w_high_momentum", {}, True),
    "filters.nifty_regime": ("52w_high_momentum", {}, "above_sma200"),
    "filters.stage2_template": ("52w_high_momentum", {}, True),
    "filters.rs_vs_nifty_positive": ("trendline_breakout", {}, True),
    "filters.min_rs_rank": ("trendline_breakout", {}, 80.0),
    "filters.min_vol_ratio_20d": ("52w_high_momentum", {}, 2.0),
    "filters.min_adx_14": ("52w_high_momentum", {}, 25.0),
    "filters.rank_by": ("52w_high_momentum", {}, "turnover"),
    "exit.stop_loss_pct": ("52w_high_momentum", {}, 5.0),
    "exit.stop_loss_mode": ("52w_high_momentum", {}, "close"),
    "exit.stop_anchor": ("52w_high_momentum", {}, "breakout_level"),
    "exit.target_pct": ("52w_high_momentum", {}, 20.0),
    "exit.trailing_ma": ("52w_high_momentum", {}, "ema_50"),
    "exit.trailing_stop_pct": ("52w_high_momentum", {"exit.trailing_ma": "trailing_pct"}, 15.0),
    "exit.atr_mult": ("52w_high_momentum", {"exit.trailing_ma": "atr_chandelier"}, 2.0),
    "exit.partial_book_at_pct": ("52w_high_momentum", {}, 20.0),
    "exit.partial_book_qty_pct": ("52w_high_momentum", {"exit.partial_book_at_pct": 20.0}, 40.0),
    "exit.max_hold_days": ("52w_high_momentum", {}, 30),
    "exit.move_sl_to_be_at_pct": ("52w_high_momentum", {}, 5.0),
    "exit.skip_gap_up_pct": ("52w_high_momentum", {}, 3.0),
    "exit.exit_on_universe_drop": ("52w_high_momentum", {}, True),
    "portfolio.initial_capital": ("52w_high_momentum", {}, 2_500_000.0),
    "portfolio.sizing_mode": ("52w_high_momentum", {}, "risk_pct"),
    "portfolio.risk_per_trade_pct": ("52w_high_momentum", {"portfolio.sizing_mode": "risk_pct"}, 1.0),
    "portfolio.max_positions": ("52w_high_momentum", {}, 8),
    "portfolio.max_alloc_pct": ("52w_high_momentum", {}, 20.0),
    "portfolio.max_turnover_pct": ("52w_high_momentum", {}, 2.0),
    "portfolio.include_statutory_costs": ("52w_high_momentum", {}, False),
    "portfolio.slippage_pct": ("52w_high_momentum", {}, 0.3),
    "universe": ("52w_high_momentum", {}, "TOP500_PIT"),
    "entry.screen.name": ("52w_high_momentum", {"entry.pattern": "custom_screen", "entry.screen.rsi_min": 60.0}, "Momo"),
    "entry.screen.min_price": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, 100.0),
    "entry.screen.max_price": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, 5000.0),
    "entry.screen.min_change_pct": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, 2.0),
    "entry.screen.max_change_pct": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, 8.0),
    "entry.screen.min_volume_ratio": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, 1.5),
    "entry.screen.rsi_min": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, 60.0),
    "entry.screen.rsi_max": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, 80.0),
    "entry.screen.moving_average": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, "ABOVE_EMA50"),
    "entry.screen.breakout": ("52w_high_momentum", {"entry.pattern": "custom_screen"}, "DAY_HIGH"),
    "portfolio.instrument": ("52w_high_momentum", {}, "futures"),
    "portfolio.leverage": ("52w_high_momentum", {"portfolio.instrument": "futures"}, 3.0),
    "portfolio.margin_pct": ("52w_high_momentum", {"portfolio.instrument": "futures"}, 30.0),
    "portfolio.carry_pct": ("52w_high_momentum", {"portfolio.instrument": "futures"}, 5.0),
    "portfolio.cash_interest_pct": ("52w_high_momentum", {}, 6.0),
}


def test_every_setting_is_described_or_exempt():
    missing = [p for p in _leaf_paths(BacktestRunRequest) if p not in NOT_IN_RULES and p not in CHANGES]
    assert not missing, f"new settings need a sentence in backtest_rules.py and an entry in CHANGES: {missing}"


@pytest.mark.parametrize("path", sorted(CHANGES))
def test_changing_a_setting_changes_the_rules(presets, path):
    pid, setup, new_val = CHANGES[path]
    base = _with(presets[pid], setup)
    before = describe_rules(base)
    after = describe_rules(_with(base, {path: new_val}))
    assert before != after, f"{path} -> {new_val!r} did not change the rules text"


def test_rules_read_as_plain_language(presets):
    for cfg in presets.values():
        for variant in (cfg, _with(cfg, {"exit.trailing_ma": "sma_50", "filters.sma50_above_sma200": True})):
            secs = describe_rules(variant)
            assert [s["section"] for s in secs] == ["When to buy", "Only if", "When to sell", "Your account"]
            for sec in secs:
                assert sec["rules"]
                for r in sec["rules"]:
                    assert r["title"] and r["detail"]
                    # no config codes like ema_21 / rs_63d leaking into the text
                    assert not re.search(r"[a-z]+_[a-z0-9]+", r["title"] + r["detail"]), r


def test_rules_say_what_the_engine_really_does(presets):
    text = str(describe_rules(_with(presets["52w_high_momentum"],
                                    {"exit.trailing_ma": "sma_50", "filters.sma50_above_sma200": True})))
    assert text.count("50-day EMA") >= 2  # both "SMA 50" settings use the 50-day EMA in the engine
    bs = str(describe_rules(_with(presets["52w_high_momentum"], {"entry.fill": "buy_stop"})))
    assert "Volume filter not applied" in bs


def test_run_response_matches_schema_and_carries_rules(presets):
    r = eng.run_backtest(presets["hps_alpha_momentum"])
    BacktestRunResponse.model_validate(r)
    assert r["rules"] == describe_rules(presets["hps_alpha_momentum"])


@pytest.mark.parametrize("pid", ["52w_high_momentum", "trendline_breakout", "hps_alpha_momentum"])
def test_trade_path_matches_the_bars(presets, store, pid):
    cfg = presets[pid]
    r = eng.run_backtest(cfg)
    hi_a, lo_a, cl_a = store.arrays["adj_high"], store.arrays["adj_low"], store.arrays["adj_close"]
    valid = store.arrays["valid"]
    be = cfg.exit.move_sl_to_be_at_pct / 100.0
    for t in r["trades"]:
        p, pm = t["path"], t["pattern_meta"]
        s = store.key_to_idx[t["security_key"]]
        i0, i1 = store.date_to_idx[t["entry_date"]], store.date_to_idx[t["exit_date"]]
        entry, exit_px = t["entry_price"], t["exit_price"]
        rows = [i for i in range(i0, i1 + 1) if valid[i, s]]
        # Best / worst bracket the exit and come from bars inside the holding period
        assert p["worst_pct"] <= 0.0 <= p["best_pct"]
        assert entry * (1 + p["worst_pct"] / 100) <= exit_px * 1.0002 + 0.01
        assert entry * (1 + p["best_pct"] / 100) >= exit_px * 0.9998 - 0.01
        assert t["entry_date"] <= p["best_date"] <= t["exit_date"]
        assert t["entry_date"] <= p["worst_date"] <= t["exit_date"]
        max_high = max([float(hi_a[i, s]) for i in rows] + [entry, exit_px])
        min_low = min([float(lo_a[i, s]) for i in rows] + [entry, exit_px])
        assert entry * (1 + p["best_pct"] / 100) <= max_high * 1.0002 + 0.01
        assert entry * (1 + p["worst_pct"] / 100) >= min_low * 0.9998 - 0.01
        # Breakeven only after a close far enough above the buy price; the stop never moves down
        if p["breakeven_date"]:
            j = store.date_to_idx[p["breakeven_date"]]
            assert float(cl_a[j, s]) >= entry * (1 + be) * 0.9999
            assert p["final_sl"] == pytest.approx(entry, abs=0.011)
        assert p["final_sl"] >= pm["initial_sl"] - 0.011
        if p["signal_close"] is not None:
            assert p["signal_close"] == pytest.approx(float(cl_a[store.date_to_idx[t["signal_date"]], s]), abs=0.011)
