from app.schemas.backtest import BacktestRunRequest
from app.services.backtest_signals import scan_signals_for_config


def _sample_snapshot():
    return {
        "as_of": "2026-12-13 16:15 IST",
        "signal_date": "2026-12-13",
        "universe": "NIFTY_FO",
        "count": 3,
        "rows": [
            {
                "symbol": "HAL",
                "open": 5650.0,
                "high": 5720.0,
                "low": 5640.0,
                "close": 5710.0,
                "prev_close": 5600.0,
                "change_pct": 1.96,
                "volume": 2500000,
                "vol_ratio": 1.8,
                "turnover_cr": 1400.0,
                "sma_200": 4600.0,
                "ema_50": 5100.0,
                "ema_20": 5400.0,
                "ema_63": 5050.0,
                "prev_ema_63": 5040.0,
                "adx_14": 28.0,
                "rsi_14": 68.0,
                "rs_63d": 22.5,
                "ath": 5700.0,
                "high_52w": 5700.0,
                "high_126d": 5700.0,
                "high_63d": 5700.0,
                "high_20d": 5700.0,
                "tl_levels": {"8": 5650.0},
            },
            {
                "symbol": "TRENT",
                "open": 6800.0,
                "high": 6900.0,
                "low": 6780.0,
                "close": 6880.0,
                "prev_close": 6820.0,
                "change_pct": 0.88,
                "volume": 1200000,
                "vol_ratio": 1.3,
                "turnover_cr": 820.0,
                "sma_200": 5900.0,
                "ema_50": 6500.0,
                "ema_20": 6700.0,
                "ema_63": 6450.0,
                "prev_ema_63": 6440.0,
                "adx_14": 24.0,
                "rsi_14": 62.0,
                "rs_63d": 18.0,
                "ath": 7000.0,
                "high_52w": 7000.0,
                "high_126d": 7000.0,
                "high_63d": 7000.0,
                "high_20d": 7000.0,
                "tl_levels": {"8": 6950.0},
            },
            {
                "symbol": "WEAKCO",
                "open": 100.0,
                "high": 102.0,
                "low": 98.0,
                "close": 99.0,
                "prev_close": 101.0,
                "change_pct": -1.98,
                "volume": 100000,
                "vol_ratio": 0.5,
                "turnover_cr": 2.0,
                "sma_200": 150.0,
                "ema_50": 120.0,
                "ema_20": 105.0,
                "ema_63": 125.0,
                "prev_ema_63": 126.0,
                "adx_14": 10.0,
                "rsi_14": 35.0,
                "rs_63d": -15.0,
                "ath": 250.0,
                "high_52w": 200.0,
                "high_126d": 180.0,
                "high_63d": 150.0,
                "high_20d": 115.0,
                "tl_levels": {},
            },
        ],
    }


def test_scan_ath_separates_triggered_and_buystop_watchlist():
    cfg = BacktestRunRequest(
        universe="NIFTY_FO_PIT",
        entry={"pattern": "52w_high", "fill": "buy_stop", "params": {"lookback_days": 0}},
        filters={"above_sma200": True, "min_adx_14": 15.0, "rank_by": "rs_63d"},
        exit={"stop_loss_pct": 15.0},
    )
    res = scan_signals_for_config(cfg, snapshot=_sample_snapshot())
    assert [c["symbol"] for c in res["triggered"]] == ["HAL"]
    assert [c["symbol"] for c in res["watchlist"]] == ["TRENT"]
    # TRENT Buy-Stop trigger is 7000, SL 15% below trigger = 5950
    trent = res["watchlist"][0]
    assert trent["trigger_price"] == 7000.0
    assert trent["stop_loss_price"] == 5950.0
    assert 1.5 < trent["distance_pct"] < 2.0


def test_scan_hps_alpha_detects_cross_and_near_trigger():
    snap = _sample_snapshot()
    # Make HAL freshly cross above EMA 63
    snap["rows"][0]["prev_close"] = 5000.0
    snap["rows"][0]["close"] = 5080.0
    cfg = BacktestRunRequest(
        universe="NIFTY_FO_PIT",
        entry={"pattern": "hps_alpha", "fill": "next_open"},
        filters={"above_sma200": False, "min_vol_ratio_20d": 1.0, "min_adx_14": 15.0},
        exit={"stop_loss_pct": 12.0},
    )
    res = scan_signals_for_config(cfg, snapshot=snap)
    assert [c["symbol"] for c in res["triggered"]] == ["HAL"]


def test_scan_trendline_detects_breakout_and_watchlist():
    cfg = BacktestRunRequest(
        universe="NIFTY_FO_PIT",
        entry={"pattern": "trendline_breakout", "fill": "next_open", "params": {"pivot_k": 8, "min_touches": 2}},
        filters={"above_sma200": True, "min_vol_ratio_20d": 1.0, "min_adx_14": 0.0},
        exit={"stop_loss_pct": 8.0},
    )
    res = scan_signals_for_config(cfg, snapshot=_sample_snapshot())
    assert [c["symbol"] for c in res["triggered"]] == ["HAL"]
    assert [c["symbol"] for c in res["watchlist"]] == ["TRENT"]
