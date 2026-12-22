"""
NumPy-only Survivorship-Bias-Free Pattern Backtesting Engine for AlphaQuantScanner.

STRICT CONSTRAINT: ZERO pandas, pyarrow, or scipy imports.
All market data & precomputed indicators are opened read-only via np.load(..., mmap_mode='r')
so both uvicorn workers share clean kernel page-cache memory on a 909 MB RAM EC2.
"""

import bisect
import datetime
import hashlib
import json
import math
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from app.schemas.backtest import MA_LABELS, MA_SPANS, BacktestPreset, BacktestRunRequest
from app.services.backtest_rules import describe_rules

logger = logging.getLogger(__name__)

BASE_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_BUNDLE_DIR = os.path.join(BASE_BACKEND_DIR, "data", "backtest_bundle")

# Indian NSE Equity Delivery (CNC) Statutory Cost Rates (decimal)
# Buy: STT 0.10% + Stamp 0.015% + NSE/SEBI/IPFT 0.0032% + 18% GST on exch = ~0.1188%
# Sell: STT 0.10% + NSE/SEBI/IPFT 0.0032% + 18% GST on exch = ~0.1038%
NSE_BUY_COST_RATE = 0.001188
NSE_SELL_COST_RATE = 0.001038

# Bump whenever simulation logic changes, so cached results / share links keyed by config hash never
# serve numbers produced by older engine logic.
ENGINE_VERSION = "2026.12-phase2ind-fix1"
STAGE2_SLOPE_BARS = 20   # Stage-2: the 200-day SMA must be higher than 20 sessions earlier
STAGE2_MIN_RS = 70.0     # Stage-2: 3-month RS rank of at least 70

# Indicator arrays each setup / trailing exit needs, with a readable name (added by augment_phase2_indicators.py)
PATTERN_ARRAYS = {
    "vcp_breakout": (("vcp_tightness", "vol_sma_10"), "VCP tightness"),
    "supertrend_flip": (("st_10_3_dir", "st_10_3_val"), "Supertrend (10,3)"),
    "bb_squeeze": (("squeeze_on", "bb_upper"), "Bollinger squeeze"),
    "rsi_reversal": (("rsi_14",), "RSI(14)"),
    "macd_cross": (("macd_line", "macd_signal"), "MACD (12, 26, 9)"),
    "volume_breakout": (("vol_sma_20",), "20-day volume average"),
}
TRAIL_ARRAYS = {
    "atr_chandelier": (("atr_14",), "ATR(14)"),
    "supertrend_10_3": (("st_10_3_dir",), "Supertrend (10,3)"),
}

# Stock futures (per side, on the contract value): stamp duty 0.002% on buys; STT 0.02% on sells
# (the rate from Oct 2024, applied to the whole period); NSE transaction 0.00173%, SEBI fee and 18% GST on both.
FUT_BUY_COST_RATE = 0.000041
FUT_SELL_COST_RATE = 0.000221
# Extra price given up rolling to the next month's contract (calendar-spread bid/ask), on top of both legs' costs
FUT_ROLL_SPREAD = 0.0005

UNIVERSE_LABELS = {"NIFTY_FO_PIT": "Nifty F&O stocks", "TOP500_PIT": "Top 500 by trading value"}


class BacktestStore:
    """Singleton read-only memory-mapped store for the precomputed PIT F&O bundle."""

    def __init__(self, bundle_dir: str = DEFAULT_BUNDLE_DIR):
        self.bundle_dir = bundle_dir
        self._loaded = False
        self.meta: Dict[str, Any] = {}
        self.dates: List[str] = []
        self.date_to_idx: Dict[str, int] = {}
        self.security_keys: List[str] = []
        self.key_to_idx: Dict[str, int] = {}
        self.symbols: List[str] = []
        self.last_valid_idx: np.ndarray = np.empty(0, dtype=np.int32)
        self.is_delisted: List[bool] = []
        self.nifty50_close: np.ndarray = np.empty(0, dtype=np.float32)
        self.T: int = 0
        self.N: int = 0
        self.arrays: Dict[str, np.ndarray] = {}
        self.tl_events: Dict[int, np.ndarray] = {}
        # First date index that may be traded. Earlier rows (if any) are indicator warm-up history only.
        self.first_tradable_idx: int = 0
        self.first_finite: Dict[str, int] = {}
        self.stale_arrays: List[str] = []   # optional arrays skipped because their shape doesn't match

    def ensure_loaded(self) -> None:
        if self._loaded:
            return
        meta_path = os.path.join(self.bundle_dir, "meta.json")
        if not os.path.exists(meta_path):
            raise FileNotFoundError(
                f"Backtest bundle not found at {self.bundle_dir}. Run backend/scripts/build_backtest_bundle.py first."
            )
        self.meta_mtime_ns = os.stat(meta_path).st_mtime_ns
        with open(meta_path, "r") as f:
            self.meta = json.load(f)

        self.dates = self.meta["dates"]
        self.date_to_idx = {d: i for i, d in enumerate(self.dates)}
        self.security_keys = self.meta["security_keys"]
        self.key_to_idx = {k: i for i, k in enumerate(self.security_keys)}
        self.symbols = self.meta["symbols"]
        self.last_valid_idx = np.array(self.meta["last_valid_idx"], dtype=np.int32)
        self.is_delisted = [bool(x) for x in self.meta["is_delisted"]]
        self.nifty50_close = np.array(self.meta["nifty50_close"], dtype=np.float32)
        self.T = len(self.dates)
        self.N = len(self.security_keys)
        self.first_tradable_idx = int(self.meta.get("first_tradable_idx", 0))

        array_names = [
            "raw_close",
            "adj_open", "adj_high", "adj_low", "adj_close", "adj_volume", "turnover",
            "prior_high_20", "prior_high_50", "prior_high_63", "prior_high_126", "prior_high_252", "prior_high_ath",
            "ema_10", "ema_21", "ema_50", "ema_63", "sma_200",
            "vol_sma_20", "turnover_med_20", "adx_14", "rs_rank_63",
            "in_fo_pit", "valid",
        ]
        for name in array_names:
            path = os.path.join(self.bundle_dir, f"{name}.npy")
            self.arrays[name] = np.load(path, mmap_mode="r")
        # Phase 4 + Phase 2 indicator arrays; absent in older bundles
        for name in (
            "in_top500_pit", "rs_rank_63_t500", "lot_size", "rsi_14", "sma_20", "vol_sma_10",
            "atr_14", "st_10_3_dir", "st_10_3_val", "vcp_tightness", "bb_upper", "squeeze_on",
            "sma_50", "macd_line", "macd_signal",
        ):
            path = os.path.join(self.bundle_dir, f"{name}.npy")
            if os.path.exists(path):
                a = np.load(path, mmap_mode="r")
                if a.shape == (self.T, self.N):
                    self.arrays[name] = a
                else:
                    # Left over from an older build with different dates or stocks: unusable, treat as absent
                    self.stale_arrays.append(name)

        # Precompute NIFTY 50 regime MAs once (~15 KB RAM)
        n50 = self.nifty50_close.astype(np.float64)
        self.nifty50_sma200 = np.full(self.T, np.nan, dtype=np.float64)
        self.nifty50_ema50 = np.full(self.T, np.nan, dtype=np.float64)
        if self.T >= 200:
            cs = np.cumsum(np.insert(np.nan_to_num(n50, nan=0.0), 0, 0.0))
            self.nifty50_sma200[199:] = (cs[200:] - cs[:-200]) / 200.0
        if self.T >= 50:
            alpha50 = 2.0 / 51.0
            e_val = float(n50[0]) if np.isfinite(n50[0]) else 0.0
            for idx_n in range(self.T):
                v = float(n50[idx_n])
                if np.isfinite(v) and v > 0:
                    e_val = v if e_val <= 0 else (alpha50 * v + (1.0 - alpha50) * e_val)
                    if idx_n >= 49:
                        self.nifty50_ema50[idx_n] = e_val

        for k in (3, 5, 8):
            tl_path = os.path.join(self.bundle_dir, f"tl_events_k{k}_w120.npy")
            if os.path.exists(tl_path):
                self.tl_events[k] = np.load(tl_path, mmap_mode="r")

        self._loaded = True


    def universe_columns(self, universe: str) -> int:
        """Columns a universe can ever use. F&O names come first in the bundle, so F&O-only runs slice them
        off as views and keep their old speed and column order."""
        if universe == "TOP500_PIT":
            if "in_top500_pit" not in self.arrays:
                raise ValueError("This data bundle has no Top 500 universe. Rebuild it with build_backtest_bundle.py.")
            return self.N
        return int(self.meta.get("n_fo_cols", self.N))


def universe_arrays(store: BacktestStore, universe: str) -> Tuple[Dict[str, np.ndarray], int]:
    """Plain ndarray views of the read-only memmaps, cut to the universe's columns, with `member` (that day's
    universe membership) and `rs_rank` (RS rank within that universe) aliased. Same pages, no copy:
    np.memmap's Python-level __getitem__ otherwise costs ~a third of a run in the per-bar scalar reads."""
    n = store.universe_columns(universe)
    arr = {k: (v.view(np.ndarray) if isinstance(v, np.memmap) else v)[:, :n] for k, v in store.arrays.items()}
    if universe == "TOP500_PIT":
        arr["member"], arr["rs_rank"] = arr["in_top500_pit"], arr["rs_rank_63_t500"]
    else:
        arr["member"], arr["rs_rank"] = arr["in_fo_pit"], arr["rs_rank_63"]
    return arr, n


def screen_mask(arr: Dict[str, np.ndarray], a: int, b: int, scr: Any) -> np.ndarray:
    """Rows a..b-1 where every set scanner-screen condition holds on that day's close (NaN never passes).
    Same definitions as the live scanner: price on the unadjusted close, change vs the previous close,
    volume against the prior 10-day average, Wilder RSI(14), SMA(20) and EMA(50) of the close."""
    rows, prev = slice(a, b), slice(a - 1, b - 1)
    c = arr["adj_close"][rows]
    m = (arr["valid"][rows] == 1) & np.isfinite(c)
    with np.errstate(invalid="ignore", divide="ignore"):
        if scr.min_price is not None:
            m &= arr["raw_close"][rows] >= scr.min_price
        if scr.max_price is not None:
            m &= arr["raw_close"][rows] <= scr.max_price
        if scr.min_change_pct is not None or scr.max_change_pct is not None:
            chg = (c / arr["adj_close"][prev] - 1.0) * 100.0
            if scr.min_change_pct is not None:
                m &= chg >= scr.min_change_pct
            if scr.max_change_pct is not None:
                m &= chg <= scr.max_change_pct
        if scr.min_volume_ratio is not None:
            m &= arr["adj_volume"][rows] >= scr.min_volume_ratio * arr["vol_sma_10"][rows]
        if scr.rsi_min is not None:
            m &= arr["rsi_14"][rows] >= scr.rsi_min
        if scr.rsi_max is not None:
            m &= arr["rsi_14"][rows] <= scr.rsi_max
        if scr.moving_average == "ABOVE_SMA20":
            m &= c > arr["sma_20"][rows]
        elif scr.moving_average == "ABOVE_EMA50":
            m &= c > arr["ema_50"][rows]
        elif scr.moving_average == "GOLDEN_CROSS":
            m &= arr["sma_20"][rows] > arr["ema_50"][rows]
        if scr.breakout == "DAY_HIGH":
            m &= c >= 0.995 * arr["adj_high"][rows]
        elif scr.breakout == "52W_HIGH":
            m &= c > arr["prior_high_252"][rows]
    return m


QUICK_LEVELS = ("ma_crossover", "rsi_reversal", "macd_cross", "inside_bar_breakout", "volume_breakout")


def quick_setup_mask(arr: Dict[str, np.ndarray], pattern: str, ep: Any, r0: int, r1: int) -> np.ndarray:
    """
    Signal rows r0..r1-1 for the quick setups, decided on each row's close with nothing from later rows.
    The live scanner uses the same rules on today's bar (backtest_signals.scan_signals_for_config).
    """
    def cur(name: str) -> np.ndarray:
        return np.asarray(arr[name][r0:r1], dtype=np.float64)

    def back(name: str, k: int) -> np.ndarray:
        return np.asarray(arr[name][r0 - k:r1 - k], dtype=np.float64)

    with np.errstate(invalid="ignore"):
        if pattern == "ma_crossover":
            f0, s0, f1, s1 = cur(ep.fast_ma), cur(ep.slow_ma), back(ep.fast_ma, 1), back(ep.slow_ma, 1)
            m = (f0 > s0) & (f1 <= s1)
        elif pattern == "rsi_reversal":
            r0_, r1_ = cur("rsi_14"), back("rsi_14", 1)
            m = (r1_ < ep.rsi_level) & (r0_ >= ep.rsi_level)
        elif pattern == "macd_cross":
            ml, ms, ml1, ms1 = cur("macd_line"), cur("macd_signal"), back("macd_line", 1), back("macd_signal", 1)
            m = (ml > ms) & (ml1 <= ms1)
            if ep.macd_zone == "below_zero":
                m &= ml < 0
            elif ep.macd_zone == "above_zero":
                m &= ml > 0
        elif pattern == "inside_bar_breakout":
            h1, l1 = back("adj_high", 1), back("adj_low", 1)
            if ep.range_setup == "inside_bar":
                setup = (h1 <= back("adj_high", 2)) & (l1 >= back("adj_low", 2))
            else:  # NR7: yesterday's range was the narrowest of the last 7 days
                rng1 = h1 - l1
                older = np.min(np.stack([back("adj_high", k) - back("adj_low", k) for k in range(2, 8)]), axis=0)
                setup = rng1 <= older
            m = setup & (cur("adj_close") > h1)
        elif pattern == "volume_breakout":
            ph = f"prior_high_{ep.vol_breakout_days}"
            m = ((cur("adj_close") > cur(ph)) & (back("adj_close", 1) <= back(ph, 1))
                 & (cur("adj_volume") >= ep.vol_mult * cur("vol_sma_20")))
        else:
            m = np.zeros((r1 - r0, arr["adj_close"].shape[1]), dtype=bool)
    return m & np.isfinite(cur("adj_close"))


def quick_setup_level(arr: Dict[str, np.ndarray], pattern: str, ep: Any, t: int, s_i: int) -> float:
    """The setup's reference price on the signal day (used to anchor a breakout-level stop)."""
    if pattern == "ma_crossover":
        v = float(arr[ep.slow_ma][t, s_i])
    elif pattern == "inside_bar_breakout":
        v = float(arr["adj_high"][t - 1, s_i])
    elif pattern == "volume_breakout":
        v = float(arr[f"prior_high_{ep.vol_breakout_days}"][t, s_i])
    else:
        v = float("nan")
    return v if np.isfinite(v) and v > 0 else float(arr["adj_close"][t, s_i])


_STORE = BacktestStore()
_STORE_LOCK = threading.Lock()
_RELOAD_CHECK_SECONDS = 30.0
_last_reload_check = float("-inf")


def _maybe_reload() -> None:
    """
    Pick up a refreshed bundle. scripts/apply_bundle_update.py replaces every array file before meta.json,
    so a changed meta.json means the whole new set is in place. Requests already running keep the old
    store (its memory maps still point at the old files).
    """
    global _STORE, _last_reload_check
    now = time.monotonic()
    if now - _last_reload_check < _RELOAD_CHECK_SECONDS:
        return
    _last_reload_check = now
    try:
        mtime = os.stat(os.path.join(_STORE.bundle_dir, "meta.json")).st_mtime_ns
    except OSError:
        return
    if mtime == getattr(_STORE, "meta_mtime_ns", mtime):
        return
    with _STORE_LOCK:
        if mtime == getattr(_STORE, "meta_mtime_ns", mtime):
            return
        fresh = BacktestStore(_STORE.bundle_dir)
        try:
            fresh.ensure_loaded()
        except Exception as e:  # keep serving the old bundle
            logger.error("Backtest bundle reload failed, keeping %s: %s", _STORE.meta.get("end_date"), e)
            _STORE.meta_mtime_ns = mtime
            return
        logger.info("Backtest bundle reloaded: %s -> %s", _STORE.meta.get("end_date"), fresh.meta.get("end_date"))
        _STORE = fresh


def get_store() -> BacktestStore:
    if _STORE._loaded:
        _maybe_reload()
    _STORE.ensure_loaded()
    return _STORE


def get_presets() -> List[BacktestPreset]:
    return [
        BacktestPreset(
            id="52w_high_momentum",
            title="52-Week High Breakout",
            tag="NIFTY F&O PIT",
            tagline="What if I buy PIT F&O stocks making a fresh 52W High above 200 SMA with volume?",
            subtitle="What if I buy PIT F&O stocks making a fresh 52W High above 200 SMA with volume?",
            badge="NIFTY F&O PIT",
            config=BacktestRunRequest(
                universe="NIFTY_FO_PIT",
                start_date="2020-06-01",
                end_date="2026-12-11",
                entry={"pattern": "52w_high", "params": {"lookback_days": 252, "breakout_buffer_pct": 0.0}},
                filters={
                    "min_price": 50.0,
                    "min_avg_turnover_cr": 10.0,
                    "above_sma200": True,
                    "sma50_above_sma200": False,
                    "rs_vs_nifty_positive": True,
                    "min_vol_ratio_20d": 1.3,
                    "min_adx_14": 0.0,
                    "rank_by": "rs_63d",
                },
                exit={
                    "stop_loss_pct": 8.0,
                    "stop_loss_mode": "intraday_low",
                    "target_pct": 0.0,
                    "trailing_ma": "ema_21",
                    "max_hold_days": 0,
                    "move_sl_to_be_at_pct": 10.0,
                    "skip_gap_up_pct": 5.0,
                },
                portfolio={
                    "initial_capital": 1000000.0,
                    "sizing_mode": "equal_weight",
                    "max_positions": 12,
                    "max_alloc_pct": 15.0,
                    "include_statutory_costs": True,
                    "slippage_pct": 0.15,
                },
            ),
        ),
        BacktestPreset(
            id="trendline_breakout",
            title="Trendline Breakout",
            tag="CAUSAL PIVOTS",
            tagline="What if I buy stocks breaking a downward-sloping resistance trendline with volume?",
            subtitle="What if I buy stocks breaking a downward-sloping resistance trendline with volume?",
            badge="CAUSAL PIVOTS",
            config=BacktestRunRequest(
                universe="NIFTY_FO_PIT",
                start_date="2020-06-01",
                end_date="2026-12-11",
                entry={
                    "pattern": "trendline_breakout",
                    "params": {
                        "pivot_k": 5,
                        "min_touches": 2,
                        "min_span_bars": 15,
                        "max_span_bars": 120,
                        "breakout_buffer_pct": 0.5,
                    },
                },
                filters={
                    "min_price": 50.0,
                    "min_avg_turnover_cr": 10.0,
                    "above_sma200": True,
                    "sma50_above_sma200": False,
                    "rs_vs_nifty_positive": False,
                    "min_vol_ratio_20d": 1.2,
                    "min_adx_14": 0.0,
                    "rank_by": "rs_63d",
                },
                exit={
                    "stop_loss_pct": 7.0,
                    "stop_loss_mode": "intraday_low",
                    "target_pct": 0.0,
                    "trailing_ma": "ema_21",
                    "max_hold_days": 90,
                    "move_sl_to_be_at_pct": 8.0,
                    "skip_gap_up_pct": 5.0,
                },
                portfolio={
                    "initial_capital": 1000000.0,
                    "sizing_mode": "equal_weight",
                    "max_positions": 12,
                    "max_alloc_pct": 15.0,
                    "include_statutory_costs": True,
                    "slippage_pct": 0.15,
                },
            ),
        ),
        BacktestPreset(
            id="hps_alpha_momentum",
            title="HPS Alpha Momentum",
            tag="ALPHAQUANT HPS",
            tagline="What if I buy daily HPS (63 EMA) bullish breakouts ranked by highest ADX(14)?",
            subtitle="What if I buy daily HPS (63 EMA) bullish breakouts ranked by highest ADX(14)?",
            badge="ALPHAQUANT HPS",
            config=BacktestRunRequest(
                universe="NIFTY_FO_PIT",
                start_date="2020-06-01",
                end_date="2026-12-11",
                entry={"pattern": "hps_alpha", "params": {}},
                filters={
                    "min_price": 50.0,
                    "min_avg_turnover_cr": 10.0,
                    "above_sma200": True,
                    "sma50_above_sma200": False,
                    "rs_vs_nifty_positive": False,
                    "min_vol_ratio_20d": 1.0,
                    "min_adx_14": 20.0,
                    "rank_by": "adx_14",
                },
                exit={
                    "stop_loss_pct": 8.0,
                    "stop_loss_mode": "intraday_low",
                    "target_pct": 0.0,
                    "trailing_ma": "ema_63",
                    "max_hold_days": 0,
                    "move_sl_to_be_at_pct": 10.0,
                    "skip_gap_up_pct": 5.0,
                },
                portfolio={
                    "initial_capital": 1000000.0,
                    "sizing_mode": "equal_weight",
                    "max_positions": 10,
                    "max_alloc_pct": 15.0,
                    "include_statutory_costs": True,
                    "slippage_pct": 0.15,
                },
            ),
        ),
    ]


def get_presets_payload() -> Dict[str, Any]:
    store = get_store()
    return {
        "dataset_meta": {
            "min_date": store.dates[store.first_tradable_idx],
            "history_start_date": store.dates[0],
            "engine_version": ENGINE_VERSION,
            "max_date": store.dates[-1],
            "dataset_version": store.meta.get("dataset_version", "v1"),
            "delisted_or_merged_count": int(store.meta.get("delisted_or_merged_count", 0)),
            "universes": [
                {"id": "NIFTY_FO_PIT", "label": UNIVERSE_LABELS["NIFTY_FO_PIT"],
                 "security_count": store.universe_columns("NIFTY_FO_PIT")},
            ] + ([
                {"id": "TOP500_PIT", "label": UNIVERSE_LABELS["TOP500_PIT"], "security_count": store.N},
            ] if "in_top500_pit" in store.arrays else []),
            "futures_available": "lot_size" in store.arrays,
            "lots_exact_from": store.meta.get("lots_exact_from"),
        },
        "presets": get_presets(),
    }


def compute_config_hash(req: BacktestRunRequest, dataset_version: str) -> str:
    canonical = (
        json.dumps(req.model_dump(), sort_keys=True, separators=(",", ":"))
        + "|" + dataset_version + "|" + ENGINE_VERSION
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _resolve_date_range(
    dates: List[str], start_date: str, end_date: str, first_tradable_idx: int = 0
) -> Tuple[int, int]:
    s_idx = bisect.bisect_left(dates, start_date)
    e_idx = bisect.bisect_right(dates, end_date) - 1
    # Never start before the first tradable row: earlier rows are indicator warm-up history only.
    s_idx = max(1, first_tradable_idx, min(s_idx, len(dates) - 2))
    e_idx = max(s_idx + 1, min(e_idx, len(dates) - 1))
    return s_idx, e_idx


def _first_finite_row(store: BacktestStore, name: str) -> int:
    """First global date index on which `name` is finite for at least one security (cached per store)."""
    if name not in store.first_finite:
        rows = np.flatnonzero(np.isfinite(store.arrays[name]).any(axis=1))
        store.first_finite[name] = int(rows[0]) if len(rows) else store.T
    return store.first_finite[name]


def _required_warmup_idx(store: BacktestStore, req: BacktestRunRequest) -> Tuple[int, str]:
    """
    Earliest date index on which the requested entry pattern + filters can produce a signal at all.
    Starting the simulation (and the NIFTY benchmark) before indicators exist would force the strategy
    into cash during that dead period and understate alpha.
    Returns (warmup_idx, human-readable reason for the binding constraint).
    """
    needs: List[Tuple[int, str]] = []

    def need(name: str, extra_bars: int, why: str) -> None:
        needs.append((_first_finite_row(store, name) + extra_bars, why))

    flt = req.filters
    pattern = req.entry.pattern
    buy_stop = req.entry.fill == "buy_stop"
    if pattern == "52w_high":
        L = req.entry.params.lookback_days
        name = "prior_high_ath" if L == 0 else f"prior_high_{L}"
        # +1: the fresh-cross test also needs the prior bar's high level
        need(name, 1, "All-Time High level" if L == 0 else f"{L}-day high")
    elif pattern == "hps_alpha":
        # EMA is seeded with the first close; require one full span of bars (+1 for the prior-bar cross)
        need("ema_63", 63 + 1, "63-day EMA (HPS line)")
    elif pattern == "ema_pullback":
        ma_key = getattr(req.entry.params, "pullback_ma", "ema_21") or "ema_21"
        span_map = {"ema_10": 10, "ema_21": 21, "ema_50": 50}
        need(ma_key, span_map.get(ma_key, 21) + 1, f"{span_map.get(ma_key, 21)}-day EMA")
    elif pattern == "vcp_breakout":
        need("prior_high_20", 20, "20-day VCP pivot")
        if "vcp_tightness" in store.arrays:
            need("vcp_tightness", 1, "VCP tightness")
    elif pattern == "supertrend_flip":
        if "st_10_3_dir" in store.arrays:
            need("st_10_3_dir", 1, "Supertrend (10,3)")
    elif pattern == "bb_squeeze":
        if "bb_upper" in store.arrays:
            need("bb_upper", 1, "Bollinger Band squeeze")
    elif pattern == "ma_crossover":
        # +1: a cross compares today with yesterday. EMAs are seeded with the first close, so wait one span.
        for key in (req.entry.params.fast_ma, req.entry.params.slow_ma):
            if key in store.arrays:
                need(key, (MA_SPANS[key] if key.startswith("ema") else 0) + 1, MA_LABELS[key])
    elif pattern == "rsi_reversal":
        need("rsi_14", 1, "RSI(14)")
    elif pattern == "macd_cross":
        if "macd_signal" in store.arrays:
            need("macd_signal", 1, "MACD (12, 26, 9)")
    elif pattern == "inside_bar_breakout":
        need("adj_high", 7, "the last 7 daily ranges")
    elif pattern == "volume_breakout":
        need(f"prior_high_{req.entry.params.vol_breakout_days}", 1, f"{req.entry.params.vol_breakout_days}-day high")
        need("vol_sma_20", 0, "20-day volume average")
    elif pattern == "custom_screen":
        scr = req.entry.screen
        # +1 everywhere: a signal is the first day the screen passes, so the day before must be testable too
        if scr.rsi_min is not None or scr.rsi_max is not None:
            need("rsi_14", 1, "RSI(14)")
        if scr.min_volume_ratio is not None:
            need("vol_sma_10", 1, "10-day volume average")
        if scr.moving_average in ("ABOVE_SMA20", "GOLDEN_CROSS"):
            need("sma_20", 1, "20-day SMA")
        if scr.moving_average in ("ABOVE_EMA50", "GOLDEN_CROSS"):
            need("ema_50", 50 + 1, "50-day EMA")
        if scr.breakout == "52W_HIGH":
            need("prior_high_252", 1, "52-week high")

    # Buy-stop setups are screened on the prior close, so every filter needs one more bar of history.
    lag = 1 if buy_stop else 0
    if flt.above_sma200 or flt.sma50_above_sma200 or getattr(flt, "stage2_template", False):
        need("sma_200", lag, "200-day SMA")
    if flt.sma50_above_sma200 or getattr(flt, "stage2_template", False):
        need("ema_50", 50 + lag, "50-day EMA")
    if getattr(flt, "stage2_template", False):
        need("prior_high_252", lag, "52-week high (Stage-2)")
        need("sma_200", STAGE2_SLOPE_BARS + lag, "rising 200-day SMA (Stage-2)")
    if max(flt.min_rs_rank, 50.0 if flt.rs_vs_nifty_positive else 0.0) > 0.0:
        need("rs_rank_63_t500" if req.universe == "TOP500_PIT" else "rs_rank_63", lag, "3-month RS rank")
    if flt.min_avg_turnover_cr > 0.0:
        need("turnover_med_20", lag, "20-day turnover median")
    if flt.min_vol_ratio_20d > 0.0 and not buy_stop:
        need("vol_sma_20", 0, "20-day volume average")
    if flt.min_adx_14 > 0.0:
        need("adx_14", lag, "ADX(14)")

    if not needs:
        return 0, ""
    idx, why = max(needs, key=lambda x: x[0])
    return idx, why


def _is_locked_circuit(o: float, h: float, l: float, c: float, prev_c: float, direction: str) -> bool:
    """Detect NSE circuit lock (O == H == L == C and +/- ~5% move from prev_close)."""
    if prev_c <= 0.0:
        return False
    if abs(h - l) > max(1e-4, 0.0005 * c):
        return False
    ratio = c / prev_c
    if direction == "upper":
        return ratio >= 1.049
    return ratio <= 0.951


def _eligibility(
    arr: Dict[str, np.ndarray],
    rows: slice,
    flt: Any,
    skip_volume: bool = False,
    store: Optional[BacktestStore] = None,
) -> np.ndarray:
    """Vectorized filter mask for the given date rows, using only data known at each row's close."""
    raw_close = arr["raw_close"]
    adj_close = arr["adj_close"]
    sma_200 = arr["sma_200"]
    member = arr["member"] if "member" in arr else arr["in_fo_pit"]
    elig = (member[rows] == 1) & (arr["valid"][rows] == 1)

    # Market Regime Gate (NIFTY 50 > 200 SMA or 50 EMA)
    regime = getattr(flt, "nifty_regime", "none") or "none"
    if store is not None and regime != "none":
        n50 = store.nifty50_close[rows]
        ref_ma = store.nifty50_sma200[rows] if regime == "above_sma200" else store.nifty50_ema50[rows]
        reg_ok = np.isfinite(n50) & np.isfinite(ref_ma) & (n50 > ref_ma)
        elig &= reg_ok[:, None]

    # min_price on unadjusted raw_close (no split look-ahead)
    if flt.min_price > 0.0:
        elig &= np.isfinite(raw_close[rows]) & (raw_close[rows] >= flt.min_price)
    # turnover_med_20 is the median of the 20 bars before the row (row excluded)
    if flt.min_avg_turnover_cr > 0.0:
        tm = arr["turnover_med_20"][rows]
        elig &= np.isfinite(tm) & (tm >= flt.min_avg_turnover_cr * 1e7)
    if flt.above_sma200:
        elig &= np.isfinite(sma_200[rows]) & (adj_close[rows] > sma_200[rows])
    if flt.sma50_above_sma200:
        e50 = arr["ema_50"][rows]
        elig &= np.isfinite(e50) & np.isfinite(sma_200[rows]) & (e50 > sma_200[rows])
    # Minervini Stage-2 Trend Template: Close > EMA50 > SMA200, 200-day SMA rising over 20 sessions,
    # within 25% of the 52-week high, RS rank >= 70
    if getattr(flt, "stage2_template", False):
        e50 = arr["ema_50"][rows]
        h52 = arr["prior_high_252"][rows]
        rs_m = (arr["rs_rank"] if "rs_rank" in arr else arr["rs_rank_63"])[rows]
        back0 = rows.start - STAGE2_SLOPE_BARS
        if back0 >= 0:
            s200_back = sma_200[back0:rows.stop - STAGE2_SLOPE_BARS]
            rising = np.isfinite(s200_back) & (sma_200[rows] > s200_back)
        else:
            rising = np.zeros_like(elig)
        elig &= (
            np.isfinite(e50) & np.isfinite(sma_200[rows]) & (adj_close[rows] > e50) & (e50 > sma_200[rows])
            & rising
            & np.isfinite(h52) & (h52 > 0) & (adj_close[rows] >= 0.75 * h52)
            & np.isfinite(rs_m) & (rs_m >= STAGE2_MIN_RS)
        )
    min_rs = max(flt.min_rs_rank, 50.0 if flt.rs_vs_nifty_positive else 0.0)
    if min_rs > 0.0:
        rs = (arr["rs_rank"] if "rs_rank" in arr else arr["rs_rank_63"])[rows]
        elig &= np.isfinite(rs) & (rs >= min_rs)
    if flt.min_vol_ratio_20d > 0.0 and not skip_volume:
        vs = arr["vol_sma_20"][rows]
        elig &= np.isfinite(vs) & (vs > 0.0) & (arr["adj_volume"][rows] >= flt.min_vol_ratio_20d * vs)
    if flt.min_adx_14 > 0.0:
        adx = arr["adx_14"][rows]
        elig &= np.isfinite(adx) & (adx >= flt.min_adx_14)
    return elig


# Every signal ends in exactly one of: taken, or one of these "passed up" reasons.
PASS_REASONS = (
    "book_full",          # all position slots were in use
    "no_cash",            # not enough cash left for even one share
    "already_held",       # the stock was already in the portfolio
    "gap_up",             # opened more than skip_gap_up_pct above the signal close / breakout level
    "upper_circuit",      # locked at upper circuit on the fill day (no sellers)
    "no_trade_next_day",  # no valid bar / zero volume on the fill day
    "stop_above_entry",   # the anchored stop would sit at or above the fill price
    "too_small",          # size cap (risk / turnover / slot) allowed less than one share
    "last_day",           # signal on the final test day; no fill day left inside the test
    "no_futures",         # futures only: the stock had no futures contract on the fill day
    "lot_too_big",        # futures only: one lot was worth more than the position-size cap
)
SIZE_LIMITS = ("risk", "turnover", "slot", "cash")


def run_backtest(
    req: BacktestRunRequest,
    store: Optional[BacktestStore] = None,
    *,
    random_seed: Optional[int] = None,
) -> Dict[str, Any]:
    """Run one backtest.

    random_seed (robustness baseline only): keep every rule, exit, sizing and cost, but replace
    the setup's picks with the same NUMBER of stocks drawn at random from those passing the filters
    that day, filled at the next open (or that morning's open for buy-stop configs) and ranked at
    random. Answers "would any eligible stock have done as well?".
    """
    t0 = time.perf_counter()
    random_mode = random_seed is not None
    store = store or get_store()
    arr, N = universe_arrays(store, req.universe)
    T = store.T

    pattern = req.entry.pattern
    fill_mode = req.entry.fill
    buy_stop = fill_mode == "buy_stop"
    ep = req.entry.params
    flt = req.filters
    ex = req.exit
    pf = req.portfolio

    futures = pf.instrument == "futures"
    if futures and req.universe != "NIFTY_FO_PIT":
        raise ValueError("Stock futures exist only for F&O stocks. Choose the Nifty F&O universe to trade futures.")
    if futures and "lot_size" not in arr:
        raise ValueError("This data bundle has no futures lot sizes. Rebuild it with build_backtest_bundle.py.")
    if pattern == "custom_screen":
        if "rsi_14" not in arr:
            raise ValueError("This data bundle has no scanner indicators. Rebuild it with build_backtest_bundle.py.")
        if req.entry.screen.active_conditions() == 0:
            raise ValueError("The custom screen has no conditions. Set at least one, such as RSI or a moving average.")
    pattern_arrays = PATTERN_ARRAYS.get(pattern, ((), ""))
    if pattern == "ma_crossover":
        pattern_arrays = ((ep.fast_ma, ep.slow_ma), "moving average")
    for needed, label in (pattern_arrays, TRAIL_ARRAYS.get(ex.trailing_ma, ((), ""))):
        if needed and any(nm not in arr for nm in needed):
            raise ValueError(
                f"This data bundle has no {label} data. Run scripts/augment_phase2_indicators.py on the bundle."
            )
    if futures and ex.partial_book_at_pct > 0.0:
        raise ValueError("Partial profit booking works with shares only. Set it to 0 for futures.")
    if buy_stop and pattern not in ("52w_high", "hps_alpha"):
        raise ValueError(
            "Buy-stop entry works with the N-day / all-time high and HPS setups only. "
            "Use next morning's open for trendline and Defender setups."
        )
    if buy_stop and ex.stop_anchor == "signal_close":
        raise ValueError(
            "A stop measured from the breakout-day close needs next-morning entry: "
            "with a buy-stop, that close isn't known when you buy."
        )

    s_idx, e_idx = _resolve_date_range(store.dates, req.start_date, req.end_date, store.first_tradable_idx)

    # Clamp the start (strategy AND benchmark) to the first date the chosen setup can actually trade.
    requested_start = store.dates[s_idx]
    warm_idx, warm_why = _required_warmup_idx(store, req)
    warmup_adjusted = warm_idx > s_idx
    if warmup_adjusted:
        s_idx = warm_idx
    if s_idx >= e_idx:
        raise ValueError(
            f"Test period too short: the {warm_why or 'selected indicators'} first becomes available on "
            f"{store.dates[min(warm_idx, T - 1)]}. Choose an end date after that."
        )
    warmup_note = (
        f"Start moved from {requested_start} to {store.dates[s_idx]}: the {warm_why} needs more "
        f"history than the data (from {store.dates[0]}) has before then."
        if warmup_adjusted else ""
    )
    notes: List[str] = [warmup_note] if warmup_note else []

    adj_open = arr["adj_open"]
    adj_high = arr["adj_high"]
    adj_low = arr["adj_low"]
    adj_close = arr["adj_close"]
    adj_volume = arr["adj_volume"]
    member = arr["member"]
    valid = arr["valid"]
    raw_close = arr["raw_close"]
    lot_size = arr.get("lot_size")
    ema_63 = arr["ema_63"]
    vol_sma_20 = arr["vol_sma_20"]
    turnover_med_20 = arr["turnover_med_20"]
    adx_14 = arr["adx_14"]
    rs_rank_63 = arr["rs_rank"]

    sl = slice(s_idx, e_idx + 1)
    win_T = e_idx - s_idx + 1

    # 1. Signal mask sig_mask[rel_t, s]
    #    next_open: setup confirmed on the close of rel_t, filled at the next open.
    #    buy_stop:  setup screened on the close of rel_t-1; fills on rel_t when the high reaches level_mat.
    tl_meta_lookup: Dict[Tuple[int, int], Dict[str, Any]] = {}
    prior_high_mat: Optional[np.ndarray] = None
    level_mat: Optional[np.ndarray] = None

    if not buy_stop:
        elig = _eligibility(arr, sl, flt, store=store)

        if pattern == "52w_high":
            L = ep.lookback_days
            prior_high_mat = arr["prior_high_ath" if L == 0 else f"prior_high_{L}"]
            buf_mult = 1.0 + (ep.breakout_buffer_pct / 100.0)
            c_cur = adj_close[sl]
            c_prev = adj_close[s_idx - 1 : e_idx]
            ph_cur = prior_high_mat[sl]
            ph_prev = prior_high_mat[s_idx - 1 : e_idx]
            pat_mask = (
                np.isfinite(ph_cur)
                & np.isfinite(c_prev)
                & np.isfinite(ph_prev)
                & (c_cur > ph_cur * buf_mult)
                & (c_prev <= ph_prev * buf_mult)
            )
            sig_mask = elig & pat_mask

        elif pattern == "trendline_breakout":
            k = ep.pivot_left if ep.pivot_left in (3, 5, 8) else ep.pivot_k
            if k not in store.tl_events:
                k = 5
            ev_arr = store.tl_events[k]
            ev_t = ev_arr["t_idx"]
            keep = (
                (ev_arr["s_idx"] < N)
                & (ev_t >= s_idx)
                & (ev_t <= e_idx)
                & (ev_arr["touches"] >= ep.min_touches)
                & (ev_arr["span"] >= ep.min_span_bars)
                & (ev_arr["span"] <= ep.max_span_bars)
                & (ev_arr["breakout_pct"] >= ep.breakout_buffer_pct)
            )
            sig_mask = np.zeros((win_T, N), dtype=bool)
            for row in ev_arr[keep]:
                ti = int(row["t_idx"])
                si = int(row["s_idx"])
                if elig[ti - s_idx, si]:
                    sig_mask[ti - s_idx, si] = True
                    tl_meta_lookup[(ti, si)] = {
                        "type": "trendline_breakout",
                        "pivot_k": int(k),
                        "p1_date": store.dates[int(row["p1_idx"])],
                        "p1_price": round(float(row["p1_price"]), 2),
                        "p2_date": store.dates[int(row["p2_idx"])],
                        "p2_price": round(float(row["p2_price"]), 2),
                        "breakout_level": round(float(row["tl_val_t"]), 2),
                        "touches": int(row["touches"]),
                        "span_bars": int(row["span"]),
                    }

        elif pattern == "hps_alpha":
            c_cur = adj_close[sl]
            c_prev = adj_close[s_idx - 1 : e_idx]
            e_cur = ema_63[sl]
            e_prev = ema_63[s_idx - 1 : e_idx]
            pat_mask = (
                np.isfinite(e_cur) & np.isfinite(e_prev) & np.isfinite(c_prev)
                & (c_prev <= e_prev) & (c_cur > e_cur)
            )
            sig_mask = elig & pat_mask

        elif pattern == "defender_bullish":
            o_c = adj_open[sl]
            h_c = adj_high[sl]
            l_c = adj_low[sl]
            c_c = adj_close[sl]
            rng = h_c - l_c
            body = np.abs(c_c - o_c)
            upper_w = h_c - np.maximum(o_c, c_c)
            lower_w = np.minimum(o_c, c_c) - l_c
            min_hl_ratio = 1.0 + (ep.min_range_pct / 100.0)
            pat_mask = (
                (rng > 0.0)
                & ((h_c / np.maximum(l_c, 1e-6)) > min_hl_ratio)
                & (body < 0.30 * rng)
                & (upper_w < 0.50 * rng)
                & (lower_w < 0.50 * rng)
                & (c_c >= o_c)
            )
            sig_mask = elig & pat_mask

        elif pattern == "custom_screen":
            scr = req.entry.screen
            # Fresh matches only: the stock passes today and did not pass yesterday
            sig_mask = elig & screen_mask(arr, s_idx, e_idx + 1, scr) & ~screen_mask(arr, s_idx - 1, e_idx, scr)

        elif pattern == "ema_pullback":
            pb_ma = arr[ep.pullback_ma] if ep.pullback_ma in arr else arr["ema_21"]
            ma_cur = pb_ma[sl]
            e50_cur = arr["ema_50"][sl]
            s200_cur = arr["sma_200"][sl]
            o_c, l_c, c_c = adj_open[sl], adj_low[sl], adj_close[sl]
            c_prev = adj_close[s_idx - 1 : e_idx]
            pat_mask = (
                np.isfinite(e50_cur) & np.isfinite(s200_cur) & (e50_cur > s200_cur)
                & np.isfinite(ma_cur) & (ma_cur > 0)
                & (l_c <= ma_cur * 1.01)
                & (c_c > ma_cur)
                & (c_c > o_c)
                & np.isfinite(c_prev) & (c_c > c_prev)
            )
            sig_mask = elig & pat_mask

        elif pattern == "vcp_breakout":
            vcp_mat = arr.get("vcp_tightness")
            ph20 = arr["prior_high_20"]
            vs10 = arr.get("vol_sma_10")
            vs20 = arr["vol_sma_20"]
            if vcp_mat is not None:
                v_cur = vcp_mat[sl]
                p20_cur = ph20[sl]
                c_cur = adj_close[sl]
                c_prev = adj_close[s_idx - 1 : e_idx]
                p20_prev = ph20[s_idx - 1 : e_idx]
                vol_dry = (
                    (np.isfinite(vs10[sl]) & np.isfinite(vs20[sl]) & (vs10[sl] <= vs20[sl] * 1.05))
                    if vs10 is not None else True
                )
                pat_mask = (
                    np.isfinite(v_cur) & (v_cur <= float(ep.vcp_max_tightness))
                    & vol_dry
                    & np.isfinite(p20_cur) & (c_cur > p20_cur)
                    & np.isfinite(c_prev) & np.isfinite(p20_prev) & (c_prev <= p20_prev)
                )
                sig_mask = elig & pat_mask
            else:
                sig_mask = np.zeros((win_T, N), dtype=bool)

        elif pattern == "supertrend_flip":
            st_d = arr.get("st_10_3_dir")
            if st_d is not None:
                d_cur = st_d[sl]
                d_prev = st_d[s_idx - 1 : e_idx]
                pat_mask = np.isfinite(d_cur) & np.isfinite(d_prev) & (d_prev < 0) & (d_cur > 0)
                sig_mask = elig & pat_mask
            else:
                sig_mask = np.zeros((win_T, N), dtype=bool)

        elif pattern == "bb_squeeze":
            sq_m = arr.get("squeeze_on")
            bbu_m = arr.get("bb_upper")
            if sq_m is not None and bbu_m is not None:
                c_cur = adj_close[sl]
                c_prev = adj_close[s_idx - 1 : e_idx]
                bbu_cur = bbu_m[sl]
                bbu_prev = bbu_m[s_idx - 1 : e_idx]
                pat_mask = (
                    (sq_m[sl] > 0.5)
                    & np.isfinite(bbu_cur) & (c_cur > bbu_cur)
                    & np.isfinite(c_prev) & np.isfinite(bbu_prev) & (c_prev <= bbu_prev)
                )
                sig_mask = elig & pat_mask
            else:
                sig_mask = np.zeros((win_T, N), dtype=bool)

        elif pattern in ("ma_crossover", "rsi_reversal", "macd_cross", "inside_bar_breakout", "volume_breakout"):
            sig_mask = elig & quick_setup_mask(arr, pattern, ep, s_idx, e_idx + 1)
        else:
            sig_mask = np.zeros((win_T, N), dtype=bool)
    else:
        prev = slice(s_idx - 1, e_idx)  # setup day = the bar before each fill day
        elig_setup = _eligibility(arr, prev, flt, skip_volume=True, store=store)
        if flt.min_vol_ratio_20d > 0.0:
            notes.append(
                "Volume filter not applied: a buy-stop fills during the breakout day, "
                "before that day's volume is known."
            )
        c_prev = adj_close[prev]
        if pattern == "52w_high":
            L = ep.lookback_days
            prior_high_mat = arr["prior_high_ath" if L == 0 else f"prior_high_{L}"]
            buf_mult = 1.0 + (ep.breakout_buffer_pct / 100.0)
            # prior_high[t] is the high of the L bars BEFORE t, so the level is known before t opens.
            level_mat = prior_high_mat[sl].astype(np.float64) * buf_mult
            ph_prev = prior_high_mat[prev]
            setup = np.isfinite(c_prev) & np.isfinite(ph_prev) & (c_prev <= ph_prev * buf_mult)
        else:  # hps_alpha: buy when price trades above yesterday's HPS line (63 EMA)
            level_mat = ema_63[prev].astype(np.float64)
            setup = np.isfinite(c_prev) & np.isfinite(level_mat) & (c_prev <= level_mat)
        sig_mask = (
            elig_setup & setup & (valid[sl] == 1)
            & np.isfinite(level_mat) & (adj_high[sl] >= level_mat)
        )

    # 1b. Random-entry baseline: same count of picks per day, drawn from the stocks that passed the filters.
    rand_score: Optional[np.ndarray] = None
    if random_mode:
        rng = np.random.default_rng(random_seed)
        pool = elig if not buy_stop else (elig_setup & (valid[sl] == 1))
        counts = sig_mask.sum(axis=1)
        rand_mask = np.zeros_like(sig_mask)
        for r in np.flatnonzero(counts):
            cand = np.flatnonzero(pool[r])
            k = min(int(counts[r]), len(cand))
            if k > 0:
                rand_mask[r, rng.choice(cand, size=k, replace=False)] = True
        sig_mask = rand_mask
        if buy_stop:
            level_mat = adj_open[sl].astype(np.float64)  # random picks buy at the open
        rand_score = rng.random((T, N))

    # 2. Ranking score (higher = filled first when slots or cash run out). Ties break on column index.
    if flt.rank_by == "rs_63d":
        rank_mat: Optional[np.ndarray] = rs_rank_63
    elif flt.rank_by == "adx_14":
        rank_mat = adx_14
    elif flt.rank_by == "turnover":
        rank_mat = turnover_med_20
    else:
        rank_mat = None  # volume ratio, computed on demand
    if rand_score is not None:
        rank_mat = rand_score

    def _score(t_row: int, si: int) -> float:
        if rank_mat is not None:
            sc = float(rank_mat[t_row, si])
            return sc if np.isfinite(sc) else -1e9
        vs = float(vol_sma_20[t_row, si])
        return (float(adj_volume[t_row, si]) / vs) if (np.isfinite(vs) and vs > 0) else 0.0

    trail_ma_name = ex.trailing_ma
    trail_ma_mat: Optional[np.ndarray] = {
        "ema_10": arr["ema_10"], "ema_21": arr["ema_21"],
        "ema_50": arr["ema_50"], "sma_50": arr["ema_50"],
        "ema_63": ema_63, "hps_alpha": ema_63,
    }.get(trail_ma_name)

    # 3. Event-driven daily simulation (strictly causal)
    cash = float(pf.initial_capital)
    slip = float(pf.slippage_pct) / 100.0
    if futures:
        buy_cost_rate = FUT_BUY_COST_RATE if pf.include_statutory_costs else 0.0
        sell_cost_rate = FUT_SELL_COST_RATE if pf.include_statutory_costs else 0.0
    else:
        buy_cost_rate = NSE_BUY_COST_RATE if pf.include_statutory_costs else 0.0
        sell_cost_rate = NSE_SELL_COST_RATE if pf.include_statutory_costs else 0.0
    leverage = float(pf.leverage) if futures else 1.0
    margin_frac = float(pf.margin_pct) / 100.0
    carry_frac = float(pf.carry_pct) / 100.0 if futures else 0.0
    roll_rate = (buy_cost_rate + sell_cost_rate + FUT_ROLL_SPREAD) if futures else 0.0
    cash_int_frac = float(pf.cash_interest_pct) / 100.0
    interest_earned = 0.0
    margin_used = 0.0       # futures: margin blocked by open positions (at their entry value)
    n_rolls = 0
    n_partial_books = 0
    n_margin_calls = 0
    lot_misfits: List[Tuple[float, float]] = []  # (one lot's value, the position cap) when a lot didn't fit
    date_objs = [datetime.date.fromisoformat(d) for d in store.dates[s_idx:e_idx + 2]]
    max_pos = int(pf.max_positions)
    max_alloc_frac = float(pf.max_alloc_pct) / 100.0
    turnover_cap_frac = float(pf.max_turnover_pct) / 100.0
    sl_frac = float(ex.stop_loss_pct) / 100.0
    tgt_frac = float(ex.target_pct) / 100.0
    trail_pct_frac = float(ex.trailing_stop_pct) / 100.0
    atr_mult = float(getattr(ex, "atr_mult", 3.0) or 3.0)
    atr_14_mat = arr.get("atr_14")
    st_dir_mat = arr.get("st_10_3_dir")
    partial_book_frac = float(getattr(ex, "partial_book_at_pct", 0.0) or 0.0) / 100.0
    partial_book_qty_frac = float(getattr(ex, "partial_book_qty_pct", 50.0) or 50.0) / 100.0
    be_trigger_frac = float(ex.move_sl_to_be_at_pct) / 100.0
    gap_cap_frac = float(ex.skip_gap_up_pct) / 100.0

    positions: Dict[int, Dict[str, Any]] = {}
    pending_exits: Dict[int, str] = {}   # s_idx -> exit_reason queued at t-1 EOD
    pending_entries: List[Tuple[float, int, int, float]] = []  # (score, s_idx, sig_t, sig_close)

    trades: List[Dict[str, Any]] = []
    trade_id = 0
    total_costs_paid = 0.0

    n_signals = 0
    n_taken = 0
    passed: Dict[str, int] = {k: 0 for k in PASS_REASONS}
    size_set_by: Dict[str, int] = {k: 0 for k in SIZE_LIMITS}

    equity_series = np.empty(win_T, dtype=np.float64)
    invested_frac = np.empty(win_T, dtype=np.float64)
    open_pos_counts = np.empty(win_T, dtype=np.int32)
    last_known_close: Dict[int, float] = {}

    def _breakout_level(sig_t: int, s_i: int) -> float:
        if random_mode:  # a random pick has no setup level; anchor on its signal-day close
            return float(adj_close[sig_t, s_i])
        if pattern == "52w_high" and prior_high_mat is not None:
            return float(prior_high_mat[sig_t, s_i])
        if pattern == "trendline_breakout":
            return float(tl_meta_lookup[(sig_t, s_i)]["breakout_level"])
        if pattern == "hps_alpha":
            return float(ema_63[sig_t, s_i])
        if pattern == "ema_pullback":
            ma_key = getattr(ep, "pullback_ma", "ema_21") or "ema_21"
            ma_mat = arr.get(ma_key, arr["ema_21"])
            val = float(ma_mat[sig_t, s_i])
            return val if np.isfinite(val) else float(adj_close[sig_t, s_i])
        if pattern == "vcp_breakout":
            val = float(arr["prior_high_20"][sig_t, s_i])
            return val if np.isfinite(val) else float(adj_close[sig_t, s_i])
        if pattern == "supertrend_flip":
            st_v = arr.get("st_10_3_val")
            if st_v is not None and np.isfinite(st_v[sig_t, s_i]):
                return float(st_v[sig_t, s_i])
            return float(adj_close[sig_t, s_i])
        if pattern == "bb_squeeze":
            bb_u = arr.get("bb_upper")
            if bb_u is not None and np.isfinite(bb_u[sig_t, s_i]):
                return float(bb_u[sig_t, s_i])
            return float(adj_close[sig_t, s_i])
        if pattern == "custom_screen":
            return float(adj_close[sig_t, s_i])
        if pattern in QUICK_LEVELS:
            return quick_setup_level(arr, pattern, ep, sig_t, s_i)
        return float(adj_high[sig_t, s_i])

    def _pos_value(pos: Dict[str, Any], px: float) -> float:
        """What a position adds to equity at price px: shares are worth their price; a futures position
        only its open profit (its margin never left the cash balance)."""
        return pos["qty"] * (px - pos["entry_px"]) if pos["fut"] else pos["qty"] * px

    def _equity_at_open(t: int) -> float:
        eq = cash
        for s_i, pos in positions.items():
            px = float(adj_open[t, s_i]) if valid[t, s_i] else last_known_close.get(s_i, pos["entry_px"])
            eq += _pos_value(pos, px)
        return eq

    def _try_enter(s_i: int, t: int, sig_t: int, level: float, ref_close: float, cur_eq: float) -> Optional[str]:
        """Attempt one fill on day t. Returns None if taken, else the PASS_REASONS key."""
        nonlocal cash, total_costs_paid, margin_used
        if valid[t, s_i] == 0:
            return "no_trade_next_day"
        lot = float(lot_size[t, s_i]) if futures else 0.0
        if futures and not (np.isfinite(lot) and lot > 0.0):
            return "no_futures"
        vol_t = float(adj_volume[t, s_i]) if np.isfinite(adj_volume[t, s_i]) else 0.0
        if vol_t <= 0.0:
            return "no_trade_next_day"
        o_px = float(adj_open[t, s_i])
        h_px = float(adj_high[t, s_i])
        l_px = float(adj_low[t, s_i])
        c_px = float(adj_close[t, s_i])
        if _is_locked_circuit(o_px, h_px, l_px, c_px, ref_close, "upper"):
            return "upper_circuit"
        # next_open: gap measured against the signal close; buy_stop: against the stop level
        gap_ref = level if buy_stop else ref_close
        if gap_cap_frac > 0.0 and gap_ref > 0.0 and o_px > gap_ref * (1.0 + gap_cap_frac):
            return "gap_up"

        raw_fill = max(o_px, level) if buy_stop else o_px
        entry_px = raw_fill * (1.0 + slip)
        if entry_px <= 0.0:
            return "no_trade_next_day"

        if ex.stop_anchor == "breakout_level":
            anchor = level
        elif ex.stop_anchor == "signal_close":
            anchor = float(adj_close[sig_t, s_i])
        else:
            anchor = entry_px
        initial_sl = anchor * (1.0 - sl_frac) if sl_frac > 0.0 else 0.0
        if initial_sl >= entry_px:
            return "stop_above_entry"
        target_px = entry_px * (1.0 + tgt_frac) if tgt_frac > 0.0 else 0.0

        # Every cap is a position VALUE in rupees (for futures: the contract value, not the margin).
        caps: List[Tuple[str, float]] = []
        if pf.sizing_mode == "risk_pct" and initial_sl > 0.0:
            risk_qty = int(cur_eq * (float(pf.risk_per_trade_pct) / 100.0) // (entry_px - initial_sl))
            caps.append(("risk", risk_qty * entry_px))
        if turnover_cap_frac > 0.0:
            tm = float(turnover_med_20[t, s_i])  # median of the 20 bars before t: known pre-open
            caps.append(("turnover", tm * turnover_cap_frac if np.isfinite(tm) and tm > 0.0 else 0.0))
        caps.append(("slot", min(cur_eq * max_alloc_frac, cur_eq / max_pos) * leverage))
        free_margin = (_equity_at_open(t) - margin_used) if futures else cash
        caps.append(("cash", max(free_margin, 0.0) / margin_frac if futures else cash))
        limit_by, alloc_val = min(caps, key=lambda x: x[1])  # first listed wins a tie

        lots = 0
        if futures:
            # A lot is `lot` real shares; in this adjusted-price series that is lot * raw/adjusted units.
            r_c, a_c = float(raw_close[t, s_i]), float(adj_close[t, s_i])
            per_lot = lot * (r_c / a_c) if (np.isfinite(r_c) and a_c > 0.0) else lot
            lots = int(alloc_val // (per_lot * entry_px * (1.0 + buy_cost_rate)))
            if lots <= 0:
                if limit_by == "cash":
                    return "no_cash"
                lot_misfits.append((per_lot * entry_px, alloc_val))
                return "lot_too_big"
            qty = lots * per_lot
        else:
            qty = int(alloc_val // (entry_px * (1.0 + buy_cost_rate)))
            if qty <= 0:
                return "no_cash" if limit_by == "cash" else "too_small"
        gross_buy = qty * entry_px
        buy_cost = gross_buy * buy_cost_rate
        pos_margin = gross_buy * margin_frac if futures else 0.0
        if futures:
            if pos_margin + buy_cost > free_margin:
                return "no_cash"
            cash -= buy_cost
            margin_used += pos_margin
        else:
            if gross_buy + buy_cost > cash:
                return "no_cash"
            cash -= (gross_buy + buy_cost)
        total_costs_paid += buy_cost
        size_set_by[limit_by] += 1

        if pattern == "trendline_breakout" and (sig_t, s_i) in tl_meta_lookup:
            pmeta = dict(tl_meta_lookup[(sig_t, s_i)])
        elif pattern == "52w_high":
            pmeta = {"type": "52w_high", "lookback_days": ep.lookback_days,
                     "breakout_level": round(level, 2)}
        elif pattern == "hps_alpha":
            adx_v = adx_14[sig_t, s_i]
            pmeta = {"type": "hps_alpha", "breakout_level": round(level, 2),
                     "adx_14": round(float(adx_v), 1) if np.isfinite(adx_v) else 0.0}
        elif pattern == "custom_screen":
            pmeta = {"type": "custom_screen", "screen": req.entry.screen.name or "Custom screen",
                     "breakout_level": round(level, 2)}
        else:
            pmeta = {"type": pattern, "breakout_level": round(level, 2)}
        pmeta["initial_sl"] = round(initial_sl, 2)
        pmeta["entry_fill"] = fill_mode
        pmeta["stop_anchor"] = ex.stop_anchor
        pmeta["size_set_by"] = limit_by

        positions[s_i] = {
            "qty": qty,
            "entry_px": entry_px,
            "entry_t": t,
            "sig_t": sig_t,
            "sl": initial_sl,
            "target": target_px,
            "peak_high": entry_px,
            # Trade path for the trade walker: best / worst prices while held, and when the stop moved
            "hi": entry_px, "hi_t": t, "lo": entry_px, "lo_t": t, "be_t": None,
            "buy_cost": buy_cost,
            "pattern_meta": pmeta,
            "fut": futures, "lots": lots, "lot": lot, "margin": pos_margin,
            "carry": 0.0, "roll_cost": 0.0, "rolls": 0,
            # Partial booking: shares sold early, their fill price, sell charges and day (qty above is what's left)
            "pb_qty": 0, "pb_px": 0.0, "pb_cost": 0.0, "pb_t": None,
        }
        return None

    def _trade_record(s_i: int, pos: Dict[str, Any], exit_t: int, exit_px: float, sell_cost: float,
                      reason: str, is_open: bool) -> Dict[str, Any]:
        nonlocal trade_id
        pb_qty = pos.get("pb_qty", 0)
        qty = pos["qty"] + pb_qty          # the whole position, including shares booked early
        total_trade_cost = pos["buy_cost"] + sell_cost + pos["carry"] + pos["roll_cost"] + pos.get("pb_cost", 0.0)
        gross_pnl = (exit_px - pos["entry_px"]) * pos["qty"] + (pos.get("pb_px", 0.0) - pos["entry_px"]) * pb_qty
        net_pnl = gross_pnl - total_trade_cost
        invested = pos["entry_px"] * qty
        # Average exit across both legs, so exit price x qty matches the P&L
        avg_exit = (exit_px * pos["qty"] + pos.get("pb_px", 0.0) * pb_qty) / qty if qty > 0 else exit_px
        trade_id += 1
        # The exit bar may not have been folded into hi/lo yet (intraday stops run before EOD updates).
        hi, hi_t = (pos["hi"], pos["hi_t"]) if pos["hi"] >= exit_px else (exit_px, exit_t)
        lo, lo_t = (pos["lo"], pos["lo_t"]) if pos["lo"] <= exit_px else (exit_px, exit_t)
        sig_c = float(adj_close[pos["sig_t"], s_i])
        path = {
            "signal_close": round(sig_c, 2) if np.isfinite(sig_c) else None,
            "best_pct": round((hi / pos["entry_px"] - 1.0) * 100.0, 2),
            "best_date": store.dates[hi_t],
            "worst_pct": round((lo / pos["entry_px"] - 1.0) * 100.0, 2),
            "worst_date": store.dates[lo_t],
            "breakeven_date": store.dates[pos["be_t"]] if pos["be_t"] is not None else None,
            "final_sl": round(pos["sl"], 2),
        }
        return {
            "id": trade_id,
            "security_key": store.security_keys[s_i],
            "symbol": store.symbols[s_i],
            "is_delisted": store.is_delisted[s_i],
            "signal_date": store.dates[pos["sig_t"]],
            "entry_date": store.dates[pos["entry_t"]],
            "exit_date": store.dates[exit_t],
            "entry_price": round(pos["entry_px"], 2),
            "exit_price": round(avg_exit, 2),
            "qty": round(qty, 2) if pos["fut"] else qty,
            "gross_pnl": round(gross_pnl, 2),
            "costs": round(total_trade_cost, 2),
            "net_pnl": round(net_pnl, 2),
            "net_pct": round((net_pnl / invested * 100.0) if invested > 0 else 0.0, 2),
            "hold_days": exit_t - pos["entry_t"],
            "exit_reason": reason,
            "is_open": is_open,
            "pattern_meta": pos["pattern_meta"],
            "path": path,
            **({"partial": {"qty": pb_qty, "price": round(pos["pb_px"], 2), "date": store.dates[pos["pb_t"]],
                            "rest_qty": pos["qty"], "rest_exit_price": round(exit_px, 2)}}
               if pb_qty > 0 else {}),
            **({"futures": {"lots": pos["lots"], "lot_size": int(round(pos["lot"])),
                            "margin": round(pos["margin"], 2), "carry_cost": round(pos["carry"], 2),
                            "roll_cost": round(pos["roll_cost"], 2), "rolls": pos["rolls"]}}
               if pos["fut"] else {}),
        }

    def _close_position(s_i: int, exit_t: int, raw_exit_px: float, reason: str) -> None:
        nonlocal cash, total_costs_paid, margin_used
        pos = positions.pop(s_i)
        fill_px = raw_exit_px * (1.0 - slip)
        gross_sell = pos["qty"] * fill_px
        sell_cost = gross_sell * sell_cost_rate
        if pos["fut"]:
            cash += pos["qty"] * (fill_px - pos["entry_px"]) - sell_cost
            margin_used -= pos["margin"]
        else:
            cash += (gross_sell - sell_cost)
        total_costs_paid += sell_cost
        trades.append(_trade_record(s_i, pos, exit_t, fill_px, sell_cost, reason, False))

    for rel_t in range(win_T):
        t = s_idx + rel_t

        # --- A1. MORNING OPEN: queued EOD exits from t-1 ---
        if pending_exits:
            still_pending: Dict[int, str] = {}
            for s_i, reason in list(pending_exits.items()):
                if s_i not in positions:
                    continue
                if valid[t, s_i] == 0:
                    still_pending[s_i] = reason
                    continue
                o_px = float(adj_open[t, s_i])
                h_px = float(adj_high[t, s_i])
                l_px = float(adj_low[t, s_i])
                c_px = float(adj_close[t, s_i])
                prev_c = last_known_close.get(s_i, float(adj_close[t - 1, s_i]) if valid[t - 1, s_i] else o_px)
                # Defer the exit while locked at lower circuit (no buyers)
                if _is_locked_circuit(o_px, h_px, l_px, c_px, prev_c, "lower"):
                    still_pending[s_i] = reason
                    continue
                _close_position(s_i, t, o_px, reason)
            pending_exits = still_pending

        # --- A2. MORNING OPEN: next_open entries queued from t-1 EOD, best score first ---
        if pending_entries:
            cur_eq = _equity_at_open(t)
            pending_entries.sort(key=lambda x: (-x[0], x[1]))
            for _score_v, s_i, sig_t, sig_close in pending_entries:
                if s_i in positions:
                    passed["already_held"] += 1
                    continue
                if len(positions) >= max_pos:
                    passed["book_full"] += 1
                    continue
                why = _try_enter(s_i, t, sig_t, _breakout_level(sig_t, s_i), sig_close, cur_eq)
                if why is None:
                    n_taken += 1
                else:
                    passed[why] += 1
            pending_entries = []

        # --- A3. DURING THE DAY: buy-stops resting at the breakout level ---
        if buy_stop:
            cand = np.flatnonzero(sig_mask[rel_t])
            if len(cand) > 0:
                n_signals += len(cand)
                cur_eq = _equity_at_open(t)
                ranked = sorted(((_score(t - 1, int(s)), int(s)) for s in cand), key=lambda x: (-x[0], x[1]))
                for _score_v, s_i in ranked:
                    if s_i in positions:
                        passed["already_held"] += 1
                        continue
                    if len(positions) >= max_pos:
                        passed["book_full"] += 1
                        continue
                    prev_close = float(adj_close[t - 1, s_i])
                    why = _try_enter(s_i, t, t, float(level_mat[rel_t, s_i]), prev_close, cur_eq)
                    if why is None:
                        n_taken += 1
                    else:
                        passed[why] += 1

        # --- B. INTRADAY STOP-LOSS & TARGET CHECKS (stop wins if both inside one bar) ---
        for s_i in list(positions.keys()):
            if valid[t, s_i] == 0:
                continue
            pos = positions[s_i]
            o_px = float(adj_open[t, s_i])
            h_px = float(adj_high[t, s_i])
            l_px = float(adj_low[t, s_i])
            c_px = float(adj_close[t, s_i])
            prev_c = last_known_close.get(s_i, pos["entry_px"])
            is_lc = _is_locked_circuit(o_px, h_px, l_px, c_px, prev_c, "lower")
            sl_px = pos["sl"]
            tgt_px = pos["target"]
            held_overnight = pos["entry_t"] < t

            if ex.stop_loss_mode == "intraday_low" and not is_lc:
                if held_overnight and sl_px > 0.0 and o_px <= sl_px:
                    _close_position(s_i, t, o_px, "STOP_LOSS_GAP")
                    continue
                if held_overnight and tgt_px > 0.0 and o_px >= tgt_px:
                    _close_position(s_i, t, o_px, "TARGET_GAP")
                    continue
                if sl_px > 0.0 and l_px <= sl_px:
                    _close_position(s_i, t, sl_px, "STOP_LOSS")
                    continue
                if tgt_px > 0.0 and h_px >= tgt_px:
                    _close_position(s_i, t, tgt_px, "TARGET")
                    continue

            # Partial Profit Booking (Scale-Out): resting limit sell at +X% above entry (after SL check)
            if (
                not is_lc
                and not pos["fut"]
                and partial_book_frac > 0.0
                and not pos.get("partial_booked")
                and pos["qty"] >= 2
            ):
                pb_target = pos["entry_px"] * (1.0 + partial_book_frac)
                pb_fill_raw = 0.0
                if held_overnight and o_px >= pb_target:
                    pb_fill_raw = o_px
                elif h_px >= pb_target:
                    pb_fill_raw = pb_target
                if pb_fill_raw > 0.0:
                    book_qty = max(1, min(pos["qty"] - 1, int(pos["qty"] * partial_book_qty_frac)))
                    exit_px_pb = pb_fill_raw * (1.0 - slip)
                    gross_pb = book_qty * exit_px_pb
                    sell_cost_pb = gross_pb * sell_cost_rate
                    cash += gross_pb - sell_cost_pb
                    total_costs_paid += sell_cost_pb
                    # One trade, two exits: the booked leg is folded into the trade record when the rest closes
                    pos["qty"] -= book_qty
                    pos["pb_qty"], pos["pb_px"], pos["pb_cost"], pos["pb_t"] = book_qty, exit_px_pb, sell_cost_pb, t
                    pos["partial_booked"] = True
                    n_partial_books += 1
                    if pos["sl"] < pos["entry_px"]:
                        pos["sl"] = pos["entry_px"]
                        pos["be_t"] = t

        # --- C. EOD (15:30): delisting, stop updates, exit rules, mark to market ---
        mtm_val = 0.0
        exposure = 0.0
        for s_i in list(positions.keys()):
            pos = positions[s_i]
            if valid[t, s_i] == 1:
                c_px = float(adj_close[t, s_i])
                h_px = float(adj_high[t, s_i])
                last_known_close[s_i] = c_px
                l_px = float(adj_low[t, s_i])
                if h_px > pos["hi"]:
                    pos["hi"], pos["hi_t"] = h_px, t
                if l_px < pos["lo"]:
                    pos["lo"], pos["lo_t"] = l_px, t
            else:
                c_px = last_known_close.get(s_i, pos["entry_px"])
                h_px = c_px

            # Last valid bar of a delisted / merged stock: settle at that close
            if t >= int(store.last_valid_idx[s_i]) and store.is_delisted[s_i]:
                _close_position(s_i, t, c_px, "DELISTED_OR_MERGED")
                continue

            if h_px > pos["peak_high"]:
                pos["peak_high"] = h_px
            if be_trigger_frac > 0.0 and c_px >= pos["entry_px"] * (1.0 + be_trigger_frac):
                if pos["sl"] < pos["entry_px"]:
                    pos["sl"] = pos["entry_px"]
                    pos["be_t"] = t
            if trail_ma_name == "trailing_pct" and trail_pct_frac > 0.0:
                cand_sl = pos["peak_high"] * (1.0 - trail_pct_frac)
                if cand_sl > pos["sl"]:
                    pos["sl"] = cand_sl
            elif trail_ma_name == "atr_chandelier" and atr_14_mat is not None and valid[t, s_i] == 1:
                atr_v = float(atr_14_mat[t, s_i])
                if np.isfinite(atr_v) and atr_v > 0.0:
                    cand_sl = pos["peak_high"] - atr_mult * atr_v
                    if cand_sl > pos["sl"]:
                        pos["sl"] = cand_sl

            # Each rule is checked independently (first match wins), so a trailing MA that does NOT
            # trigger never masks MAX_HOLD / UNIVERSE_DROP.
            if s_i not in pending_exits:
                exit_reason: Optional[str] = None
                if ex.stop_loss_mode == "close" and pos["sl"] > 0.0 and c_px <= pos["sl"]:
                    exit_reason = "STOP_LOSS_CLOSE"
                elif ex.stop_loss_mode == "close" and pos["target"] > 0.0 and c_px >= pos["target"]:
                    exit_reason = "TARGET_CLOSE"
                if exit_reason is None and trail_ma_name == "supertrend_10_3" and st_dir_mat is not None and valid[t, s_i] == 1:
                    st_v = float(st_dir_mat[t, s_i])
                    if np.isfinite(st_v) and st_v < 0.0:
                        exit_reason = "TRAIL_SUPERTREND_10_3"
                if exit_reason is None and trail_ma_mat is not None and valid[t, s_i] == 1:
                    ma_v = float(trail_ma_mat[t, s_i])
                    if np.isfinite(ma_v) and c_px < ma_v:
                        exit_reason = f"TRAIL_{trail_ma_name.upper()}"
                if exit_reason is None and ex.max_hold_days > 0 and (t - pos["entry_t"]) >= ex.max_hold_days:
                    exit_reason = "MAX_HOLD"
                # membership is 0 on any non-trading bar, so only a valid bar counts as a real universe drop
                if exit_reason is None and ex.exit_on_universe_drop and valid[t, s_i] == 1 and member[t, s_i] == 0:
                    exit_reason = "UNIVERSE_DROP"
                if exit_reason is not None:
                    pending_exits[s_i] = exit_reason

            if pos["fut"] and t < e_idx:
                # Carry for holding overnight to the next session (the futures premium over cash)
                days = (date_objs[rel_t + 1] - date_objs[rel_t]).days
                carry = pos["qty"] * c_px * carry_frac * days / 365.0
                cash -= carry
                pos["carry"] += carry
                total_costs_paid += carry
                if date_objs[rel_t + 1].month != date_objs[rel_t].month and s_i not in pending_exits:
                    nxt_lot = float(lot_size[t + 1, s_i])
                    if not (np.isfinite(nxt_lot) and nxt_lot > 0.0):
                        # No contract next month (dropped from F&O): the position expires with this month's
                        _close_position(s_i, t, c_px, "FUTURES_EXPIRED")
                        continue
                    roll = pos["qty"] * c_px * roll_rate
                    cash -= roll
                    pos["roll_cost"] += roll
                    pos["rolls"] += 1
                    n_rolls += 1
                    total_costs_paid += roll

            mtm_val += _pos_value(pos, c_px)
            exposure += pos["qty"] * c_px

        equity_series[rel_t] = cash + mtm_val
        invested_frac[rel_t] = exposure / equity_series[rel_t] if equity_series[rel_t] > 0 else 0.0
        if cash_int_frac > 0.0 and t < e_idx:
            # Overnight interest on idle money (credited to cash, so it shows from the next session)
            spare = (equity_series[rel_t] - margin_used) if futures else cash
            if spare > 0.0:
                inc = spare * cash_int_frac * (date_objs[rel_t + 1] - date_objs[rel_t]).days / 365.0
                cash += inc
                interest_earned += inc
        open_pos_counts[rel_t] = len(positions)

        # Futures margin call: if equity no longer covers the margin on today's position values, square off
        # the biggest positions at the next open until it does.
        if futures and positions:
            need = 0.0
            vals: List[Tuple[float, int]] = []
            for s_i, pos in positions.items():
                v = pos["qty"] * last_known_close.get(s_i, pos["entry_px"])
                vals.append((v, s_i))
                if s_i not in pending_exits:
                    need += v * margin_frac
            eq_now = float(equity_series[rel_t])
            if eq_now < need:
                for v, s_i in sorted(vals, reverse=True):
                    if need <= max(eq_now, 0.0):
                        break
                    if s_i not in pending_exits:
                        pending_exits[s_i] = "MARGIN_CALL"
                        need -= v * margin_frac
                        n_margin_calls += 1

        # --- D. AFTER CLOSE: next_open signals from bar t, filled at t+1 open ---
        if not buy_stop:
            cand_s = np.flatnonzero(sig_mask[rel_t])
            n_signals += len(cand_s)
            for s_i in cand_s:
                si = int(s_i)
                if si in positions:
                    passed["already_held"] += 1
                    continue
                if t >= e_idx:
                    passed["last_day"] += 1
                    continue
                pending_entries.append((_score(t, si), si, t, float(adj_close[t, si])))

    # Positions still open at the end stay open: marked at the last close, no exit slippage or costs.
    open_trades: List[Dict[str, Any]] = []
    for s_i in sorted(positions.keys(), key=lambda k: (positions[k]["entry_t"], k)):
        pos = positions[s_i]
        mark = float(adj_close[e_idx, s_i]) if valid[e_idx, s_i] else last_known_close.get(s_i, pos["entry_px"])
        open_trades.append(_trade_record(s_i, pos, e_idx, mark, 0.0, "OPEN", True))

    if futures:
        lots_from = store.meta.get("lots_exact_from")
        notes.append(
            f"Futures are priced off the cash market. Carry of {pf.carry_pct:g}% a year is charged on open "
            f"positions, and each month-end roll costs both legs plus {FUT_ROLL_SPREAD * 100:.2f}%. "
            + (f"Lot sizes are NSE's from {datetime.date.fromisoformat(lots_from + '-01').strftime('%B %Y')}; "
               "earlier ones are estimated from traded value."
               if lots_from else "Lot sizes are estimated from traded value.")
        )
    if lot_misfits and len(lot_misfits) >= max(5, 0.1 * n_signals):
        lot_v = float(np.median([a for a, _ in lot_misfits]))
        cap_v = float(np.median([b for _, b in lot_misfits]))
        notes.append(
            f"{len(lot_misfits):,} of {n_signals:,} signals were skipped because one futures lot (typically "
            f"₹{lot_v / 1e5:,.1f} lakh) was worth more than a position could be (typically ₹{cap_v / 1e5:,.1f} lakh). "
            "Raise the capital or leverage, or hold fewer stocks at a time."
        )
    if req.universe == "TOP500_PIT":
        notes.append(
            "Top 500 by trading value: rebuilt each month from the previous ~6 months' median daily traded value, "
            "an approximation of the Nifty 500 (NSE doesn't publish its past member lists in bulk)."
        )

    # 4. Analytics
    init_cap = float(pf.initial_capital)
    final_eq = float(equity_series[-1])
    net_profit = final_eq - init_cap
    total_ret_pct = ((final_eq / init_cap) - 1.0) * 100.0

    bench_slice = store.nifty50_close[sl].astype(np.float64)
    bench_base = float(bench_slice[0]) if bench_slice[0] > 0 else 1.0
    bench_eq = (bench_slice / bench_base) * init_cap

    d0 = store.dates[s_idx]
    d1 = store.dates[e_idx]
    # Calendar time, not 252-day years: NSE trades ~245 days a year, so dividing sessions by 252
    # understated the years and overstated every CAGR (NIFTY 16.3% vs 16.0% for 2020-06 .. 2026-12).
    years = max(
        (datetime.date.fromisoformat(d1) - datetime.date.fromisoformat(d0)).days / 365.25,
        1.0 / 365.25,
    )
    cagr_pct = (((final_eq / init_cap) ** (1.0 / years)) - 1.0) * 100.0 if final_eq > 0 else -100.0
    bench_cagr_pct = (((float(bench_eq[-1]) / init_cap) ** (1.0 / years)) - 1.0) * 100.0 if bench_eq[-1] > 0 else 0.0
    alpha_cagr_pct = cagr_pct - bench_cagr_pct

    run_max = np.maximum.accumulate(equity_series)
    dd_arr = ((equity_series / np.maximum(run_max, 1e-6)) - 1.0) * 100.0
    max_dd_idx = int(np.argmin(dd_arr))
    max_dd_pct = float(dd_arr[max_dd_idx])
    peak_idx = int(np.argmax(equity_series[: max_dd_idx + 1]))
    max_dd_start = store.dates[s_idx + peak_idx]
    max_dd_end = store.dates[s_idx + max_dd_idx]

    daily_rets = np.diff(equity_series) / np.maximum(equity_series[:-1], 1e-6)
    std_r = float(np.std(daily_rets))
    sharpe = (float(np.mean(daily_rets)) / std_r * math.sqrt(252.0)) if std_r > 1e-9 else 0.0
    calmar = (cagr_pct / abs(max_dd_pct)) if abs(max_dd_pct) > 1e-6 else 0.0

    # Trade statistics cover CLOSED trades only; open trades are reported separately.
    n_trades = len(trades)
    winners = [tr for tr in trades if tr["net_pnl"] > 0]
    losers = [tr for tr in trades if tr["net_pnl"] <= 0]
    win_rate = (len(winners) / n_trades * 100.0) if n_trades > 0 else 0.0
    gross_win = sum(tr["net_pnl"] for tr in winners)
    gross_loss = abs(sum(tr["net_pnl"] for tr in losers))
    profit_factor = (gross_win / gross_loss) if gross_loss > 1e-6 else (99.9 if gross_win > 0 else 0.0)
    avg_win_pct = (sum(tr["net_pct"] for tr in winners) / len(winners)) if winners else 0.0
    avg_loss_pct = (sum(tr["net_pct"] for tr in losers) / len(losers)) if losers else 0.0
    expectancy_pct = (win_rate / 100.0) * avg_win_pct + (1.0 - win_rate / 100.0) * avg_loss_pct
    avg_hold = (sum(tr["hold_days"] for tr in trades) / n_trades) if n_trades > 0 else 0.0
    open_pnl = sum(tr["net_pnl"] for tr in open_trades)

    equity_curve = [
        {
            "date": store.dates[s_idx + i],
            "equity": round(float(equity_series[i]), 2),
            "benchmark": round(float(bench_eq[i]), 2),
            "dd_pct": round(float(dd_arr[i]), 2),
            "open_positions": int(open_pos_counts[i]),
        }
        for i in range(win_T)
    ]

    ym_end_eq: Dict[Tuple[int, int], Tuple[float, float]] = {}
    for i in range(win_T):
        ds = store.dates[s_idx + i]
        ym_end_eq[(int(ds[:4]), int(ds[5:7]))] = (float(equity_series[i]), float(bench_eq[i]))

    sorted_yms = sorted(ym_end_eq.keys())
    years_present = sorted({y for y, _ in sorted_yms})
    monthly_returns: List[Dict[str, Any]] = []
    yearly_returns: List[Dict[str, Any]] = []
    prev_m_eq = init_cap
    prev_y_eq = init_cap
    prev_y_bench = init_cap
    for y_i in years_present:
        row_months: List[Optional[float]] = [None] * 12
        y_end_eq = prev_y_eq
        y_end_bench = prev_y_bench
        for m_i in range(1, 13):
            if (y_i, m_i) in ym_end_eq:
                cur_m_eq, cur_m_bench = ym_end_eq[(y_i, m_i)]
                m_ret = ((cur_m_eq / prev_m_eq) - 1.0) * 100.0 if prev_m_eq > 0 else 0.0
                row_months[m_i - 1] = round(m_ret, 2)
                prev_m_eq = cur_m_eq
                y_end_eq = cur_m_eq
                y_end_bench = cur_m_bench
        ytd_strat = ((y_end_eq / prev_y_eq) - 1.0) * 100.0 if prev_y_eq > 0 else 0.0
        ytd_bench = ((y_end_bench / prev_y_bench) - 1.0) * 100.0 if prev_y_bench > 0 else 0.0
        monthly_returns.append({"year": y_i, "months": row_months, "ytd": round(ytd_strat, 2)})
        yearly_returns.append({
            "year": y_i,
            "strategy_pct": round(ytd_strat, 2),
            "benchmark_pct": round(ytd_bench, 2),
            "alpha_pct": round(ytd_strat - ytd_bench, 2),
        })
        prev_y_eq = y_end_eq
        prev_y_bench = y_end_bench

    funnel = {
        "signals": int(n_signals),
        "taken": int(n_taken),
        "passed_up": {k: int(v) for k, v in passed.items()},
        "still_open": len(open_trades),
        "size_set_by": {k: int(v) for k, v in size_set_by.items()},
        "avg_invested_pct": round(float(np.mean(invested_frac)) * 100.0, 1),
        "rolls": int(n_rolls),
        "margin_calls": int(n_margin_calls),
        "partial_books": int(n_partial_books),
        "days_invested_pct": round(float(np.mean(open_pos_counts > 0)) * 100.0, 1),
    }

    compute_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    dataset_version = store.meta.get("dataset_version", "v1")

    return {
        "meta": {
            "compute_ms": compute_ms,
            "universe": req.universe,
            "universe_label": UNIVERSE_LABELS.get(req.universe, req.universe),
            "instrument": pf.instrument,
            "dataset_version": dataset_version,
            "engine_version": ENGINE_VERSION,
            "securities_scanned": N,
            "delisted_included": int(store.meta.get("delisted_or_merged_count", 0)),
            "start_date": d0,
            "end_date": d1,
            "requested_start_date": requested_start,
            "warmup_adjusted": warmup_adjusted,
            "warmup_note": warmup_note,
            "trading_days": win_T,
            "config_hash": compute_config_hash(req, dataset_version),
            "random_seed": random_seed,
        },
        "kpis": {
            "initial_capital": round(init_cap, 2),
            "final_equity": round(final_eq, 2),
            "net_profit": round(net_profit, 2),
            "total_return_pct": round(total_ret_pct, 2),
            "cagr_pct": round(cagr_pct, 2),
            "benchmark_cagr_pct": round(bench_cagr_pct, 2),
            "alpha_cagr_pct": round(alpha_cagr_pct, 2),
            "max_drawdown_pct": round(max_dd_pct, 2),
            "max_dd_start": max_dd_start,
            "max_dd_end": max_dd_end,
            "sharpe": round(sharpe, 2),
            "calmar": round(calmar, 2),
            "total_trades": n_trades,
            "open_trades": len(open_trades),
            "open_pnl": round(open_pnl, 2),
            "win_rate_pct": round(win_rate, 2),
            "winners": len(winners),
            "losers": len(losers),
            "profit_factor": round(profit_factor, 2),
            "expectancy_pct": round(expectancy_pct, 2),
            "avg_win_pct": round(avg_win_pct, 2),
            "avg_loss_pct": round(avg_loss_pct, 2),
            "avg_hold_days": round(avg_hold, 1),
            "total_costs": round(total_costs_paid, 2),
            "interest_earned": round(interest_earned, 2),
        },
        "equity_curve": equity_curve,
        "monthly_returns": monthly_returns,
        "yearly_returns": yearly_returns,
        "trades": trades + open_trades,
        "funnel": funnel,
        "notes": notes,
        "rules": describe_rules(req),
    }


def get_trade_chart(
    security_key: str,
    entry_date: str,
    exit_date: str,
    pad_before: int = 90,
    pad_after: int = 30,
    overlay_ma: str = "ema_21",
) -> Dict[str, Any]:
    """Stateless O(1) column slice from mmapped OHLCV + MA arrays for Trade Replay Modal."""
    store = get_store()
    s_i = store.key_to_idx.get(security_key)
    if s_i is None:
        # Live signal rows only carry the NSE symbol: use the listing with that symbol that traded most recently
        sym = (security_key or "").strip().upper()
        hits = [i for i, x in enumerate(store.symbols) if str(x).upper() == sym]
        if hits:
            s_i = max(hits, key=lambda i: int(store.last_valid_idx[i]))
    if s_i is None:
        raise KeyError(f"Unknown security_key: {security_key}")

    e_start = bisect.bisect_left(store.dates, entry_date)
    e_end = bisect.bisect_right(store.dates, exit_date) - 1
    i0 = max(0, e_start - max(10, min(pad_before, 300)))
    i1 = min(store.T - 1, max(e_end, e_start) + max(5, min(pad_after, 150)))

    arr = store.arrays
    valid_col = arr["valid"][i0 : i1 + 1, s_i]
    o_col = arr["adj_open"][i0 : i1 + 1, s_i]
    h_col = arr["adj_high"][i0 : i1 + 1, s_i]
    l_col = arr["adj_low"][i0 : i1 + 1, s_i]
    c_col = arr["adj_close"][i0 : i1 + 1, s_i]
    v_col = arr["adj_volume"][i0 : i1 + 1, s_i]

    ma_key = overlay_ma if overlay_ma in ("ema_10", "ema_21", "ema_50", "ema_63") else "ema_21"
    ma_col = arr[ma_key][i0 : i1 + 1, s_i]
    sma200_col = arr["sma_200"][i0 : i1 + 1, s_i]

    candles: List[Dict[str, Any]] = []
    ma_series: List[Dict[str, Any]] = []
    sma200_series: List[Dict[str, Any]] = []

    for off in range(i1 - i0 + 1):
        if valid_col[off] == 0:
            continue
        dt_str = store.dates[i0 + off]
        candles.append({
            "time": dt_str,
            "open": round(float(o_col[off]), 2),
            "high": round(float(h_col[off]), 2),
            "low": round(float(l_col[off]), 2),
            "close": round(float(c_col[off]), 2),
            "volume": int(v_col[off]) if np.isfinite(v_col[off]) else 0,
        })
        if np.isfinite(ma_col[off]):
            ma_series.append({"time": dt_str, "value": round(float(ma_col[off]), 2)})
        if np.isfinite(sma200_col[off]):
            sma200_series.append({"time": dt_str, "value": round(float(sma200_col[off]), 2)})

    return {
        "security_key": security_key,
        "symbol": store.symbols[s_i],
        "is_delisted": store.is_delisted[s_i],
        "candles": candles,
        "overlays": {
            ma_key: ma_series,
            "sma_200": sma200_series,
        },
    }
