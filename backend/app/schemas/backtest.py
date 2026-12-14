from typing import Any, Dict, List, Literal, Optional
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator


MA_SPANS = {"ema_10": 10, "sma_20": 20, "ema_21": 21, "ema_50": 50, "sma_50": 50, "ema_63": 63, "sma_200": 200}
MA_LABELS = {"ema_10": "10-day EMA", "sma_20": "20-day SMA", "ema_21": "21-day EMA", "ema_50": "50-day EMA",
             "sma_50": "50-day SMA", "ema_63": "63-day EMA", "sma_200": "200-day SMA"}


class EntryParams(BaseModel):
    # 52W High / N-day / ATH (0 = ATH)
    lookback_days: int = Field(default=252, description="Discrete lookback: 20, 50, 63, 126, 252, or 0 for ATH")
    breakout_buffer_pct: float = Field(default=0.0, ge=0.0, le=10.0)
    # Trendline Breakout (strictly causal symmetric pivot window k)
    pivot_k: int = Field(default=5, description="Discrete causal pivot window: 3 (Fast), 5 (Standard), 8 (Major)")
    pivot_left: Optional[int] = Field(default=None, description="Optional alias for pivot_k")
    min_touches: int = Field(default=2, ge=2, le=5)
    min_span_bars: int = Field(default=15, ge=10, le=100)
    max_span_bars: int = Field(default=120, ge=20, le=120)
    # HPS Alpha / Defender optional params
    min_range_pct: float = Field(default=2.0, ge=0.5, le=15.0)
    # Phase 1 & 2 pattern params (EMA Pullback, VCP)
    pullback_ma: Literal["ema_10", "ema_21", "ema_50"] = "ema_21"
    vcp_max_tightness: float = Field(default=0.55, ge=0.15, le=0.95)
    # Quick setups
    fast_ma: Literal["ema_10", "sma_20", "ema_21", "ema_50", "sma_50"] = "sma_50"
    slow_ma: Literal["ema_21", "ema_50", "sma_50", "ema_63", "sma_200"] = "sma_200"
    rsi_level: float = Field(default=30.0, ge=10.0, le=50.0)
    macd_zone: Literal["any", "below_zero", "above_zero"] = "any"
    range_setup: Literal["inside_bar", "nr7"] = "inside_bar"
    vol_breakout_days: int = Field(default=20, description="20 or 50: close above the prior N-day high")
    vol_mult: float = Field(default=2.0, ge=1.2, le=5.0)

    @field_validator("lookback_days")
    @classmethod
    def validate_lookback(cls, v: int) -> int:
        allowed = (0, 20, 50, 63, 126, 252)
        if v not in allowed:
            # Snap to nearest allowed discrete value
            return min(allowed, key=lambda x: abs(x - v))
        return v

    @field_validator("vol_breakout_days")
    @classmethod
    def validate_vol_breakout_days(cls, v: int) -> int:
        return 20 if v < 35 else 50

    @field_validator("pivot_k")
    @classmethod
    def validate_pivot_k(cls, v: int) -> int:
        allowed = (3, 5, 8)
        if v not in allowed:
            return min(allowed, key=lambda x: abs(x - v))
        return v


class ScreenConfig(BaseModel):
    """A scanner screen (same fields as the live scanner's rule criteria) used as an entry signal:
    a stock signals on the day it starts passing every set condition. Unset (None) conditions are ignored."""
    name: str = Field(default="", max_length=100)
    min_price: Optional[float] = Field(default=None, ge=0.0, le=1000000.0)
    max_price: Optional[float] = Field(default=None, ge=0.0, le=1000000.0)
    min_change_pct: Optional[float] = Field(default=None, ge=-50.0, le=50.0)
    max_change_pct: Optional[float] = Field(default=None, ge=-50.0, le=50.0)
    min_volume_ratio: Optional[float] = Field(default=None, ge=0.0, le=50.0)
    rsi_min: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    rsi_max: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    moving_average: Optional[Literal["NONE", "ABOVE_SMA20", "ABOVE_EMA50", "GOLDEN_CROSS"]] = None
    breakout: Optional[Literal["NONE", "DAY_HIGH", "52W_HIGH"]] = None

    def active_conditions(self) -> int:
        n = sum(v is not None for v in (self.min_price, self.max_price, self.min_change_pct,
                                        self.max_change_pct, self.min_volume_ratio, self.rsi_min, self.rsi_max))
        n += self.moving_average not in (None, "NONE")
        n += self.breakout not in (None, "NONE")
        return int(n)


class EntryConfig(BaseModel):
    pattern: Literal[
        "52w_high",
        "trendline_breakout",
        "hps_alpha",
        "defender_bullish",
        "custom_screen",
        "ema_pullback",
        "vcp_breakout",
        "supertrend_flip",
        "bb_squeeze",
        "ma_crossover",
        "rsi_reversal",
        "macd_cross",
        "inside_bar_breakout",
        "volume_breakout",
    ] = "52w_high"
    # next_open: signal on the close, buy at the next morning's open.
    # buy_stop:  a stop order rests at the breakout level (known before the open) and fills during the
    #            breakout day at max(open, level). Supported for 52w_high/N-day/ATH and hps_alpha only.
    fill: Literal["next_open", "buy_stop"] = "next_open"
    params: EntryParams = Field(default_factory=EntryParams)
    screen: ScreenConfig = Field(default_factory=ScreenConfig)

    @model_validator(mode="after")
    def check_crossover_order(self) -> "EntryConfig":
        if self.pattern == "ma_crossover" and MA_SPANS[self.params.fast_ma] >= MA_SPANS[self.params.slow_ma]:
            raise ValueError("For a moving-average crossover the fast average must be shorter than the slow one.")
        return self


class FilterConfig(BaseModel):
    min_price: float = Field(default=50.0, ge=0.0, le=100000.0)
    min_avg_turnover_cr: float = Field(default=10.0, ge=0.0, le=10000.0)
    above_sma200: bool = True
    sma50_above_sma200: bool = False
    rs_vs_nifty_positive: bool = False
    min_rs_rank: float = Field(default=0.0, ge=0.0, le=99.0)
    min_vol_ratio_20d: float = Field(default=1.0, ge=0.0, le=20.0)
    min_adx_14: float = Field(default=0.0, ge=0.0, le=80.0)
    rank_by: Literal["rs_63d", "adx_14", "vol_ratio", "turnover"] = "rs_63d"
    nifty_regime: Literal["none", "above_sma200", "above_ema50"] = "none"
    stage2_template: bool = False


class ExitConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    stop_loss_pct: float = Field(default=8.0, ge=0.0, le=50.0)
    stop_loss_mode: Literal["intraday_low", "close"] = "intraday_low"
    # What the stop-loss % is measured from: the fill price, the pattern's breakout level,
    # or the signal-day close (next_open fills only).
    stop_anchor: Literal["entry", "breakout_level", "signal_close"] = "entry"
    target_pct: float = Field(default=0.0, ge=0.0, le=500.0)
    trailing_ma: Literal[
        "none",
        "ema_10",
        "ema_21",
        "ema_50",
        "sma_50",
        "ema_63",
        "hps_alpha",
        "trailing_pct",
        "atr_chandelier",
        "supertrend_10_3",
    ] = "ema_21"
    trailing_stop_pct: float = Field(default=10.0, ge=1.0, le=50.0)
    atr_mult: float = Field(default=3.0, ge=1.0, le=6.0)
    partial_book_at_pct: float = Field(default=0.0, ge=0.0, le=200.0)
    partial_book_qty_pct: float = Field(default=50.0, ge=10.0, le=90.0)
    max_hold_days: int = Field(default=0, ge=0, le=1000)
    move_sl_to_be_at_pct: float = Field(default=0.0, ge=0.0, le=200.0)
    skip_gap_up_pct: float = Field(default=5.0, ge=0.0, le=30.0)
    exit_on_universe_drop: bool = Field(
        default=False,
        validation_alias=AliasChoices("exit_on_universe_drop", "exit_on_index_drop"),
        serialization_alias="exit_on_index_drop",
    )


class PortfolioConfig(BaseModel):
    initial_capital: float = Field(default=1000000.0, ge=10000.0, le=1000000000.0)
    sizing_mode: Literal["equal_weight", "risk_pct"] = "equal_weight"
    risk_per_trade_pct: float = Field(default=1.5, ge=0.1, le=10.0)
    max_positions: int = Field(default=15, ge=1, le=50)
    max_alloc_pct: float = Field(default=15.0, ge=1.0, le=100.0)
    # Cap each position at this % of the stock's median daily turnover over the 20 days before entry (0 = off)
    max_turnover_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    execution_timing: Literal["next_open"] = "next_open"
    include_statutory_costs: bool = True
    slippage_pct: float = Field(default=0.15, ge=0.0, le=2.0)
    # cash: buy shares. futures: hold stock futures in whole lots (F&O universe only), priced off the cash
    # market. leverage = position size relative to an all-cash book; margin_pct of the position's value is
    # blocked; carry_pct a year is charged on open positions (the futures premium you pay over cash).
    instrument: Literal["cash", "futures"] = "cash"
    leverage: float = Field(default=1.0, ge=1.0, le=5.0)
    margin_pct: float = Field(default=20.0, ge=5.0, le=100.0)
    carry_pct: float = Field(default=7.0, ge=0.0, le=20.0)
    # Interest credited daily on cash not in use (shares: uninvested cash; futures: equity above the margin)
    cash_interest_pct: float = Field(default=0.0, ge=0.0, le=15.0)


class BacktestRunRequest(BaseModel):
    universe: Literal["NIFTY_FO_PIT", "TOP500_PIT"] = "NIFTY_FO_PIT"
    start_date: str = Field(default="2020-06-01")
    end_date: str = Field(default="2026-12-11")
    benchmark: Literal["NIFTY50"] = "NIFTY50"
    entry: EntryConfig = Field(default_factory=EntryConfig)
    filters: FilterConfig = Field(default_factory=FilterConfig)
    exit: ExitConfig = Field(default_factory=ExitConfig)
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)


class BacktestPreset(BaseModel):
    id: str
    title: str
    tag: str
    tagline: str
    badge: str
    subtitle: str
    config: BacktestRunRequest


class BacktestPresetsResponse(BaseModel):
    dataset_meta: Dict[str, Any]
    presets: List[BacktestPreset]
    is_admin: bool = False


class BacktestRunResponse(BaseModel):
    meta: Dict[str, Any]
    kpis: Dict[str, Any]
    equity_curve: List[Dict[str, Any]]
    monthly_returns: List[Dict[str, Any]]
    yearly_returns: List[Dict[str, Any]]
    trades: List[Dict[str, Any]]
    funnel: Dict[str, Any] = Field(default_factory=dict)
    notes: List[str] = Field(default_factory=list)
    # Plain-language rules written from the config: [{section, rules: [{title, detail}]}]
    rules: List[Dict[str, Any]] = Field(default_factory=list)


class TradeChartResponse(BaseModel):
    security_key: str
    symbol: str
    is_delisted: bool
    candles: List[Dict[str, Any]]
    overlays: Dict[str, List[Dict[str, Any]]]


# ---------------------------------------------------------------- Phase 3: saved strategies, shares, jobs

class StrategySaveRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    config: BacktestRunRequest
    alert_enabled: bool = False
    alert_telegram: bool = True
    alert_email: bool = True


class StrategyUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    config: Optional[BacktestRunRequest] = None
    alert_enabled: Optional[bool] = None
    alert_telegram: Optional[bool] = None
    alert_email: Optional[bool] = None


class StrategyOut(BaseModel):
    id: int
    name: str
    config: Dict[str, Any]
    alert_enabled: bool = False
    alert_telegram: bool = True
    alert_email: bool = True
    last_alert_date: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class ShareRequest(BaseModel):
    config: BacktestRunRequest
    title: Optional[str] = Field(default=None, max_length=120)


class ShareOut(BaseModel):
    share_id: str
    path: str
    title: Optional[str] = None
    created_at: Optional[str] = None
    dataset_version: str
    engine_version: str


class SharedResultResponse(BaseModel):
    share: Dict[str, Any]
    config: Dict[str, Any]
    result: BacktestRunResponse


class JobStatusResponse(BaseModel):
    job_id: str
    kind: str
    status: str
    stage: Optional[str] = None
    progress: int = 0
    total: int = 0
    error: Optional[str] = None
    created_at: Optional[str] = None
    finished_at: Optional[str] = None
    result: Optional[Dict[str, Any]] = None


# ---------------------------------------------------------------- Admin Strategy Optimizer

class OptimizeGridConfig(BaseModel):
    """Parameter axes to sweep. Empty lists keep the corresponding value from base_config."""
    patterns: List[Literal["52w_high", "trendline_breakout", "hps_alpha", "ema_pullback", "vcp_breakout", "supertrend_flip", "bb_squeeze", "ma_crossover", "rsi_reversal", "macd_cross", "inside_bar_breakout", "volume_breakout"]] = Field(default_factory=list)
    lookback_days: List[int] = Field(default_factory=list)
    above_sma200: List[bool] = Field(default_factory=list)
    min_vol_ratio_20d: List[float] = Field(default_factory=list)
    min_adx_14: List[float] = Field(default_factory=list)
    rank_by: List[Literal["rs_63d", "adx_14", "vol_ratio", "turnover"]] = Field(default_factory=list)
    stop_loss_pct: List[float] = Field(default_factory=list)
    trailing_ma: List[Literal["none", "ema_10", "ema_21", "ema_50", "sma_50", "ema_63", "hps_alpha", "trailing_pct", "atr_chandelier", "supertrend_10_3"]] = Field(default_factory=list)
    target_pct: List[float] = Field(default_factory=list)
    move_sl_to_be_at_pct: List[float] = Field(default_factory=list)
    max_positions: List[int] = Field(default_factory=list)


class AdminOptimizeRequest(BaseModel):
    base_config: BacktestRunRequest = Field(default_factory=BacktestRunRequest)
    grid: OptimizeGridConfig = Field(default_factory=OptimizeGridConfig)
    rank_by: Literal["cagr_pct", "calmar", "sharpe", "profit_factor", "win_rate_pct", "total_return_pct"] = "cagr_pct"
    min_trades: int = Field(default=15, ge=0, le=500)
    max_drawdown_cap_pct: float = Field(default=0.0, ge=0.0, le=95.0)
    validate_top_n: int = Field(default=10, ge=0, le=15)
    max_results: int = Field(default=50, ge=5, le=100)
    max_samples: int = Field(default=250, ge=25, le=500)


# ------------------------------------------------------------------ Momentum Rotation
class RotationScore(BaseModel):
    """Momentum score = weighted sum of the stock's returns over the last 10, 20, 60 and 125 sessions."""
    w10: float = Field(default=0.1, ge=0.0, le=1.0)
    w20: float = Field(default=0.4, ge=0.0, le=1.0)
    w60: float = Field(default=0.4, ge=0.0, le=1.0)
    w125: float = Field(default=0.1, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def some_weight(self) -> "RotationScore":
        if self.w10 + self.w20 + self.w60 + self.w125 <= 0.0:
            raise ValueError("Give at least one return period a weight above 0.")
        return self


class RotationFilters(BaseModel):
    # RSI on the rebalance day's close: new buys need RSI >= rsi_buy; holdings are sold once below rsi_sell
    rsi_period: int = Field(default=7, ge=2, le=50)
    rsi_buy: float = Field(default=0.0, ge=0.0, le=100.0, description="0 = off")
    rsi_sell: float = Field(default=0.0, ge=0.0, le=100.0, description="0 = off")
    max_below_high_pct: float = Field(default=0.0, ge=0.0, le=50.0, description="within this % of the 52-week high; 0 = off")
    min_days_since_high: int = Field(default=0, ge=0, le=250)
    max_days_since_high: int = Field(default=0, ge=0, le=250, description="0 = off")
    above_sma200: bool = False
    min_price: float = Field(default=20.0, ge=0.0, le=100000.0)
    min_avg_turnover_cr: float = Field(default=5.0, ge=0.0, le=10000.0)

    @model_validator(mode="after")
    def check_ranges(self) -> "RotationFilters":
        if self.rsi_buy > 0 and self.rsi_sell > self.rsi_buy:
            raise ValueError("The RSI sell level must be at or below the RSI buy level.")
        if self.max_days_since_high and self.min_days_since_high > self.max_days_since_high:
            raise ValueError("The minimum days since the 52-week high must be at or below the maximum.")
        return self


class RotationSchedule(BaseModel):
    rebalance_months: int = Field(default=1, ge=1, le=12)
    offset_months: int = Field(default=0, ge=0, le=11, description="shift the rebalance months; below rebalance_months")
    top_n: int = Field(default=10, ge=1, le=50)
    # A holding is kept while its rank stays within exit_rank (>= top_n); 0 = same as top_n
    exit_rank: int = Field(default=0, ge=0, le=500)
    stop_loss_pct: float = Field(default=0.0, ge=0.0, le=50.0, description="close below entry by this %, sold next open; 0 = off")

    @model_validator(mode="after")
    def check(self) -> "RotationSchedule":
        if self.offset_months >= self.rebalance_months:
            self.offset_months = self.offset_months % self.rebalance_months
        if self.exit_rank and self.exit_rank < self.top_n:
            raise ValueError("The rank a holding may fall to must be at least the number of stocks held.")
        return self


class RotationRegime(BaseModel):
    """Checked on each rebalance day; when off, everything is sold and nothing is bought until it turns on."""
    mode: Literal["none", "nifty_above_sma200", "nifty_above_ema50", "nifty_rsi", "nifty_near_high"] = "none"
    rsi_level: float = Field(default=50.0, ge=1.0, le=99.0)
    rsi_period: int = Field(default=14, ge=2, le=50)
    max_below_high_pct: float = Field(default=10.0, ge=1.0, le=50.0)


class RotationPortfolio(BaseModel):
    initial_capital: float = Field(default=1000000.0, ge=10000.0, le=1000000000.0)
    max_alloc_pct: float = Field(default=20.0, ge=1.0, le=100.0)
    include_statutory_costs: bool = True
    slippage_pct: float = Field(default=0.15, ge=0.0, le=2.0)
    cash_interest_pct: float = Field(default=0.0, ge=0.0, le=15.0)


class RotationRunRequest(BaseModel):
    universe: Literal["NIFTY_FO_PIT", "TOP500_PIT"] = "TOP500_PIT"
    start_date: str = Field(default="2020-06-01")
    end_date: str = Field(default="2026-12-11")
    benchmark: Literal["NIFTY50"] = "NIFTY50"
    score: RotationScore = Field(default_factory=RotationScore)
    filters: RotationFilters = Field(default_factory=RotationFilters)
    schedule: RotationSchedule = Field(default_factory=RotationSchedule)
    regime: RotationRegime = Field(default_factory=RotationRegime)
    portfolio: RotationPortfolio = Field(default_factory=RotationPortfolio)
