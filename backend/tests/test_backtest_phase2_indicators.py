"""
Tests for Phase 1 + Phase 2 backtester indicators, filters, exits, and live signal parity:
  - Entry patterns: ema_pullback, vcp_breakout, supertrend_flip, bb_squeeze
  - Filters: nifty_regime (above_sma200, above_ema50), stage2_template
  - Exits: atr_chandelier, supertrend_10_3, partial_book_at_pct / partial_book_qty_pct
  - Plain-English rules and live signal scanner support
"""

import numpy as np
import pytest

from app.schemas.backtest import BacktestRunRequest
from app.services.backtest_engine import get_store, run_backtest
from app.services.backtest_rules import describe_rules
from app.services.backtest_signals import scan_signals_for_config


def _base_req(pattern: str = "52w_high", **overrides) -> BacktestRunRequest:
    data = {
        "universe": "NIFTY_FO_PIT",
        "start_date": "2022-01-01",
        "end_date": "2024-12-31",
        "entry": {"pattern": pattern, "params": {}},
        "filters": {
            "min_price": 50.0,
            "min_avg_turnover_cr": 10.0,
            "above_sma200": False,
            "min_vol_ratio_20d": 0.0,
            "min_adx_14": 0.0,
        },
        "exit": {
            "stop_loss_pct": 8.0,
            "trailing_ma": "ema_21",
        },
        "portfolio": {
            "initial_capital": 1_000_000.0,
            "max_positions": 10,
        },
    }
    for k, v in overrides.items():
        if isinstance(v, dict) and k in data:
            data[k].update(v)
        else:
            data[k] = v
    return BacktestRunRequest.model_validate(data)


def test_phase2_mmapped_arrays_loaded_and_finite():
    store = get_store()
    for key in ("atr_14", "st_10_3_dir", "st_10_3_val", "vcp_tightness", "bb_upper", "squeeze_on"):
        assert key in store.arrays, f"Missing mmapped array {key}"
        arr = store.arrays[key]
        assert arr.shape == (store.T, store.N)
        assert np.isfinite(arr).any(), f"Array {key} has no finite values"
    assert len(store.nifty50_sma200) == store.T
    assert len(store.nifty50_ema50) == store.T


@pytest.mark.parametrize(
    "pattern,params",
    [
        ("ema_pullback", {"pullback_ma": "ema_21"}),
        ("vcp_breakout", {"vcp_max_tightness": 0.65}),
        ("supertrend_flip", {}),
        ("bb_squeeze", {}),
    ],
)
def test_new_entry_patterns_produce_valid_trades(pattern, params):
    req = _base_req(pattern=pattern, entry={"pattern": pattern, "params": params})
    res = run_backtest(req)
    assert res["kpis"]["total_trades"] > 0, f"{pattern} produced 0 trades"
    assert res["kpis"]["final_equity"] > 0
    assert len(res["equity_curve"]) > 100
    assert any(res["rules"])


def test_nifty_regime_filter_reduces_signals_in_downtrends():
    base = run_backtest(_base_req("52w_high", start_date="2021-06-01", end_date="2023-06-01"))
    reg200 = run_backtest(
        _base_req(
            "52w_high",
            start_date="2021-06-01",
            end_date="2023-06-01",
            filters={"nifty_regime": "above_sma200"},
        )
    )
    reg50 = run_backtest(
        _base_req(
            "52w_high",
            start_date="2021-06-01",
            end_date="2023-06-01",
            filters={"nifty_regime": "above_ema50"},
        )
    )
    assert reg200["funnel"]["signals"] < base["funnel"]["signals"]
    assert reg50["funnel"]["signals"] <= reg200["funnel"]["signals"]


def test_stage2_template_filter_is_stricter_than_plain_sma200():
    sma200_only = run_backtest(_base_req("52w_high", filters={"above_sma200": True}))
    stage2 = run_backtest(_base_req("52w_high", filters={"above_sma200": True, "stage2_template": True}))
    assert stage2["funnel"]["signals"] > 0
    assert stage2["funnel"]["signals"] <= sma200_only["funnel"]["signals"]


def test_atr_chandelier_and_supertrend_trailing_exits():
    res_atr = run_backtest(
        _base_req("52w_high", exit={"stop_loss_pct": 10.0, "trailing_ma": "atr_chandelier", "atr_mult": 2.5})
    )
    # The chandelier raises the stop, so its exits are stop exits; it must change results vs a fixed stop
    res_fixed = run_backtest(_base_req("52w_high", exit={"stop_loss_pct": 10.0, "trailing_ma": "none"}))
    assert res_atr["kpis"]["total_trades"] > 0
    assert res_atr["kpis"]["final_equity"] != res_fixed["kpis"]["final_equity"]
    raised = [t for t in res_atr["trades"] if t["path"]["final_sl"] > t["pattern_meta"]["initial_sl"] + 0.01]
    assert raised, "ATR chandelier never raised a stop"

    res_st = run_backtest(
        _base_req("supertrend_flip", exit={"stop_loss_pct": 12.0, "trailing_ma": "supertrend_10_3"})
    )
    reasons_st = {t["exit_reason"] for t in res_st["trades"]}
    assert "TRAIL_SUPERTREND_10_3" in reasons_st
    assert res_st["kpis"]["total_trades"] > 0


def test_partial_profit_booking_is_one_trade_with_two_exits():
    res = run_backtest(
        _base_req(
            "52w_high",
            exit={
                "stop_loss_pct": 10.0,
                "trailing_ma": "ema_50",
                "partial_book_at_pct": 15.0,
                "partial_book_qty_pct": 50.0,
            },
        )
    )
    assert not any(t["exit_reason"] == "PARTIAL_BOOK" for t in res["trades"])
    partials = [t for t in res["trades"] if t.get("partial")]
    assert len(partials) > 0 and len(partials) == res["funnel"]["partial_books"]
    for t in partials:
        pb = t["partial"]
        assert pb["qty"] + pb["rest_qty"] == t["qty"]
        assert pb["price"] >= t["entry_price"] * 1.15 * (1 - 0.01)   # booked at +15% (less slippage)
        # exit_price is the average of both sales, so (exit - entry) x qty reproduces the gross P&L
        assert abs((t["exit_price"] - t["entry_price"]) * t["qty"] - t["gross_pnl"]) <= 0.01 * t["qty"] + 1
    k = res["kpis"]
    assert k["final_equity"] == pytest.approx(k["initial_capital"] + sum(t["net_pnl"] for t in res["trades"]), abs=1.0)


def test_describe_rules_covers_all_phase1_phase2_settings():
    req = _base_req(
        "vcp_breakout",
        entry={"pattern": "vcp_breakout", "params": {"vcp_max_tightness": 0.55}},
        filters={"nifty_regime": "above_sma200", "stage2_template": True},
        exit={
            "stop_loss_pct": 8.0,
            "trailing_ma": "atr_chandelier",
            "atr_mult": 2.5,
            "partial_book_at_pct": 20.0,
            "partial_book_qty_pct": 50.0,
        },
    )
    txt = " ".join(
        r["title"] + " " + r["detail"]
        for sec in describe_rules(req)
        for r in sec["rules"]
    )
    assert "VCP" in txt and "55%" in txt
    assert "Stage-2" in txt and "20 sessions" in txt and "RS rank of at least 70" in txt
    assert "NIFTY 50 above 200-day SMA" in txt
    assert "ATR Chandelier" in txt and "2.5" in txt
    assert "Books 50% profit at +20%" in txt


def test_live_signal_scanner_supports_new_patterns_and_regime():
    mock_snap = {
        "as_of": "2026-12-14 15:35 IST",
        "signal_date": "2026-12-14",
        "universe": "NIFTY_FO",
        "count": 1,
        "nifty_above_sma200": True,
        "nifty_above_ema50": False,
        "rows": [
            {
                "symbol": "TESTCO",
                "open": 100.0,
                "high": 106.0,
                "low": 99.5,
                "close": 105.0,
                "prev_close": 100.0,
                "change_pct": 5.0,
                "volume": 2_000_000,
                "vol_ratio": 2.0,
                "turnover_cr": 50.0,
                "sma_200": 85.0,
                "ema_50": 95.0,
                "ema_20": 100.0,
                "ema_10": 101.0,
                "ema_21": 100.0,
                "ema_50_adj": 95.0,
                "sma_200_adj": 85.0,
                "sma200_back": 84.0,
                "rs_rank": 90.0,
                "ema_63": 94.0,
                "prev_ema_63": 93.8,
                "adx_14": 25.0,
                "rsi_14": 62.0,
                "rs_63d": 18.0,
                "ath": 120.0,
                "high_52w": 110.0,
                "high_126d": 108.0,
                "high_63d": 106.0,
                "high_20d": 104.0,
                "st_dir": 1.0,
                "prev_st_dir": -1.0,
                "st_val": 96.0,
                "vcp_tightness": 0.50,
                "prior_high_20": 104.0,
                "prev_prior_high_20": 104.0,
                "vol_sma_10": 900_000.0,
                "vol_sma_20": 1_000_000.0,
                "bb_upper": 103.5,
                "prev_bb_upper": 102.0,
                "squeeze_on": True,
                "atr_14": 3.0,
                "tl_levels": {},
            }
        ],
    }

    for pat in ("ema_pullback", "vcp_breakout", "supertrend_flip", "bb_squeeze"):
        cfg = _base_req(pat, filters={"stage2_template": True, "nifty_regime": "above_sma200"})
        out = scan_signals_for_config(cfg, snapshot=mock_snap)
        assert len(out["triggered"]) == 1, f"{pat} failed to trigger in live signal scan"
        assert out["triggered"][0]["symbol"] == "TESTCO"

    # Regime paused when NIFTY < 50 EMA
    cfg_paused = _base_req("supertrend_flip", filters={"nifty_regime": "above_ema50"})
    out_paused = scan_signals_for_config(cfg_paused, snapshot=mock_snap)
    assert out_paused["triggered"] == []
    assert "paused" in out_paused["note"].lower()
