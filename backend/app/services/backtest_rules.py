"""
Plain-language rules, written from the run config.

The results page shows these next to the numbers, so a reader can see exactly what was tested.
Each sentence describes what the engine actually does (backtest_engine.py), not what a setting's
name suggests: e.g. the "SMA 50" settings use the 50-day EMA, and the text says so.

tests/test_backtest_results.py walks every field of the schema and fails if changing one does not
change this text, so a new setting can't ship without being described here.
"""
from typing import Any, Dict, List

from app.schemas.backtest import MA_LABELS, BacktestRunRequest

BUY_COST_PCT = 0.1188   # keep in step with NSE_BUY_COST_RATE in backtest_engine.py
SELL_COST_PCT = 0.1038  # keep in step with NSE_SELL_COST_RATE
FUT_BUY_COST_PCT = 0.0041   # FUT_BUY_COST_RATE
FUT_SELL_COST_PCT = 0.0221  # FUT_SELL_COST_RATE
FUT_ROLL_SPREAD_PCT = 0.05  # FUT_ROLL_SPREAD

_UNIVERSE = {
    "NIFTY_FO_PIT": ("F&O", "that day's F&O stocks"),
    "TOP500_PIT": ("the Top 500", "that day's Top 500"),
}
_MA_TEXT = {
    "ABOVE_SMA20": "closes above its 20-day SMA",
    "ABOVE_EMA50": "closes above its 50-day EMA",
    "GOLDEN_CROSS": "its 20-day SMA is above its 50-day EMA",
}
_BREAKOUT_TEXT = {
    "DAY_HIGH": "closes within 0.5% of the day's high",
    "52W_HIGH": "closes above its 1-year high",
}


def _range(lo, hi, unit: str, pre: str = "") -> str:
    if lo is not None and hi is not None:
        return f"between {pre}{_num(lo)}{unit} and {pre}{_num(hi)}{unit}"
    if lo is not None:
        return f"at least {pre}{_num(lo)}{unit}"
    return f"at most {pre}{_num(hi)}{unit}"


def screen_conditions(scr) -> List[str]:
    """The screen's set conditions as plain phrases, in the scanner's order."""
    out: List[str] = []
    if scr.min_price is not None or scr.max_price is not None:
        out.append("price " + _range(scr.min_price, scr.max_price, "", "₹"))
    if scr.min_change_pct is not None or scr.max_change_pct is not None:
        out.append("the day's change " + _range(scr.min_change_pct, scr.max_change_pct, "%"))
    if scr.min_volume_ratio is not None:
        out.append(f"volume at least {_num(scr.min_volume_ratio)}× its 10-day average")
    if scr.rsi_min is not None or scr.rsi_max is not None:
        out.append("RSI(14) " + _range(scr.rsi_min, scr.rsi_max, ""))
    if scr.moving_average in _MA_TEXT:
        out.append(_MA_TEXT[scr.moving_average])
    if scr.breakout in _BREAKOUT_TEXT:
        out.append(_BREAKOUT_TEXT[scr.breakout])
    return out


def _num(v: float) -> str:
    """12 -> '12', 1.5 -> '1.5', 0.005 -> '0.005'."""
    return f"{v:.4f}".rstrip("0").rstrip(".")


def _rupees_short(v: float) -> str:
    if v >= 1e7:
        return f"₹{_num(round(v / 1e7, 2))} Cr"
    if v >= 1e5:
        return f"₹{_num(round(v / 1e5, 2))} L"
    return f"₹{int(round(v)):,}"


def _lookback_name(days: int) -> str:
    return {0: "all-time high", 252: "1-year high", 126: "6-month high", 63: "3-month high"}.get(days, f"{days}-day high")


_RANK_TEXT = {
    "rs_63d": ("Strongest 3-month performers first", "Ranked by 63-day return against NIFTY 50."),
    "adx_14": ("Strongest trends first", "Ranked by ADX(14), Wilder's trend-strength measure."),
    "vol_ratio": ("Biggest volume surges first", "Ranked by signal-day volume over its 20-day average."),
    "turnover": ("Most liquid stocks first", "Ranked by median daily turnover over the prior 20 sessions."),
}

_TRAIL_TEXT = {
    "ema_10": ("Closes under its 10-day EMA", ""),
    "ema_21": ("Closes under its 21-day EMA", ""),
    "ema_50": ("Closes under its 50-day EMA", ""),
    "sma_50": ("Closes under its 50-day average", " The engine uses the 50-day EMA for this setting."),
    "ema_63": ("Closes under its 63-day EMA", ""),
    "hps_alpha": ("Closes under its HPS Alpha line", " The HPS Alpha line is the 63-day EMA."),
    "supertrend_10_3": ("Supertrend (10,3) flips bearish", " Checked on the daily close; sold at the next morning's open."),
}


def _rule(title: str, detail: str) -> Dict[str, str]:
    return {"title": title, "detail": detail}


def describe_rules(req: BacktestRunRequest) -> List[Dict[str, Any]]:
    """Sections of {title, detail} rules for the given config, in reading order."""
    en, ep, flt, ex, pf = req.entry, req.entry.params, req.filters, req.exit, req.portfolio
    buy_stop = en.fill == "buy_stop"
    slip = _num(pf.slippage_pct)

    # ---------------------------------------------------------------- when to buy
    buy: List[Dict[str, str]] = []
    buf = f" by at least {_num(ep.breakout_buffer_pct)}%" if ep.breakout_buffer_pct > 0 else ""
    if en.pattern == "52w_high":
        name = _lookback_name(ep.lookback_days)
        span = ("the highest high in its whole history before that day, including pre-2020 highs"
                if ep.lookback_days == 0 else f"the highest high of the previous {ep.lookback_days} trading days")
        if buy_stop:
            buy.append(_rule(f"Trades above its {name}{buf}",
                             f"The level is {span}{buf}, so it is known before the market opens. "
                             "The day before, the stock closed at or below that level."))
        else:
            buy.append(_rule(f"Closes above its {name}{buf}",
                             f"The day's close beats {span}{buf}. The day before, it had not, "
                             "so only fresh breakouts count."))
    elif en.pattern == "trendline_breakout":
        k = ep.pivot_left if ep.pivot_left in (3, 5, 8) else ep.pivot_k
        buy.append(_rule(
            f"Closes above a falling trendline{buf}",
            f"The line joins falling swing highs, each confirmed {k} bars after it formed, so there is no hindsight. "
            f"It spans {ep.min_span_bars}–{ep.max_span_bars} bars, touches the highs at least {ep.min_touches} times, "
            "and no earlier close went more than 0.5% above it. The breakout day is a green candle that closes above the line "
            "after closing at or below it the day before."))
    elif en.pattern == "hps_alpha":
        if buy_stop:
            buy.append(_rule("Trades above its HPS Alpha line",
                             "The level is yesterday's 63-day EMA, so it is known before the open. "
                             "The day before, the stock closed at or below it."))
        else:
            buy.append(_rule("Closes above its HPS Alpha line",
                             "Closes above its 63-day EMA after closing at or below it the day before."))
    elif en.pattern == "ema_pullback":
        ma_label = {"ema_10": "10-day EMA", "ema_21": "21-day EMA", "ema_50": "50-day EMA"}.get(ep.pullback_ma, "21-day EMA")
        buy.append(_rule(f"Pullback bounce off {ma_label}",
                         f"In an uptrend (50-day EMA above 200-day SMA), the day's low touches within 1% of the {ma_label} "
                         f"and the stock prints a green candle closing back above the {ma_label} and the prior close."))
    elif en.pattern == "vcp_breakout":
        buy.append(_rule("VCP volatility contraction breakout",
                         f"Prior 10-day price range tightened to at most {_num(ep.vcp_max_tightness * 100.0)}% of its 50-day range "
                         "with drying volume (10-day avg <= 1.05x 20-day avg), and the stock closes above its prior 20-day high "
                         "after closing at or below it the day before."))
    elif en.pattern == "supertrend_flip":
        buy.append(_rule("Supertrend (10,3) flips bullish",
                         "Daily Supertrend (ATR 10, multiplier 3.0) flips from bearish (-1) to bullish (+1) on the close."))
    elif en.pattern == "bb_squeeze":
        buy.append(_rule("Bollinger-Keltner squeeze breakout",
                         "Bollinger Bands (20, 2.0) were compressed inside Keltner Channels (20, 1.5) in at least one of the prior 3 sessions, "
                         "and the stock breaks out with a fresh close above the upper Bollinger Band."))
    elif en.pattern == "ma_crossover":
        fast, slow = MA_LABELS[ep.fast_ma], MA_LABELS[ep.slow_ma]
        title = "Golden cross" if (ep.fast_ma, ep.slow_ma) == ("sma_50", "sma_200") else "Moving-average crossover"
        buy.append(_rule(f"{title}: {fast} crosses above {slow}",
                         f"On the close, the {fast} is above the {slow} after being at or below it the day before."))
    elif en.pattern == "rsi_reversal":
        buy.append(_rule(f"RSI(14) climbs back above {_num(ep.rsi_level)}",
                         f"Wilder's 14-day RSI closes at or above {_num(ep.rsi_level)} after closing below it the day before "
                         "(a bounce out of oversold)."))
    elif en.pattern == "macd_cross":
        zone = {"any": "", "below_zero": " while the MACD line is still below zero (early turn)",
                "above_zero": " while the MACD line is above zero (trend continuation)"}[ep.macd_zone]
        buy.append(_rule("MACD (12, 26, 9) bullish crossover",
                         f"On the close, the MACD line crosses above its 9-day signal line{zone}."))
    elif en.pattern == "inside_bar_breakout":
        if ep.range_setup == "inside_bar":
            buy.append(_rule("Inside-bar breakout",
                             "Yesterday's high and low stayed inside the day before's range, and today the stock "
                             "closes above yesterday's high."))
        else:
            buy.append(_rule("NR7 breakout",
                             "Yesterday's high-low range was the narrowest of the last 7 sessions, and today the stock "
                             "closes above yesterday's high."))
    elif en.pattern == "volume_breakout":
        buy.append(_rule(f"{ep.vol_breakout_days}-day high on {_num(ep.vol_mult)}× volume",
                         f"Closes above its prior {ep.vol_breakout_days}-day high (after closing at or below it the day "
                         f"before) on volume at least {_num(ep.vol_mult)}× its 20-day average."))
    elif en.pattern == "custom_screen":
        conds = screen_conditions(en.screen)
        name = en.screen.name.strip()
        buy.append(_rule(
            f"Passes your screen “{name}”" if name else "Passes your screen",
            ("On the close: " + "; ".join(conds) + ". " if conds else "No conditions set. ")
            + "It signals on the first day all of these hold, after at least one failed the day before."))
    else:  # defender_bullish
        buy.append(_rule("Wide-range indecision candle",
                         f"The day's high is at least {_num(ep.min_range_pct)}% above its low, the body is under "
                         "30% of the range, both wicks are under half of it, and it closes at or above the open."))

    gap = (f" Skipped if it opens more than {_num(ex.skip_gap_up_pct)}% above "
           + ("the level." if buy_stop else "the signal-day close.")) if ex.skip_gap_up_pct > 0 else " No limit on gap-up opens."
    if buy_stop:
        buy.append(_rule("Buys with a stop order at that level",
                         "The order fills when the day's high reaches the level: at the level, or at the open "
                         f"if it opens above it, plus {slip}% slippage." + gap))
    else:
        buy.append(_rule("Buys at the next morning's open",
                         "The signal is only known after the 3:30 pm close, so the earliest real fill is the "
                         f"next open, plus {slip}% slippage." + gap))

    # ---------------------------------------------------------------- only if
    when = "on the day before the breakout" if buy_stop else "on the signal day"
    uni_name, uni_peers = _UNIVERSE[req.universe]
    if req.universe == "TOP500_PIT":
        only: List[Dict[str, str]] = [_rule(
            "It was in the Top 500 that day",
            "Each month, listed companies are ranked by median daily traded value over the previous ~6 months "
            "(126 sessions), using only data from before that month. It approximates the Nifty 500; stocks that "
            "later dropped out or delisted are still in the test.")]
    else:
        only = [_rule(
            "It was in F&O that day",
            "Membership comes from NSE's F&O bhavcopy for that month, so stocks that later left F&O, "
            "merged or delisted are still in the test.")]
    if flt.min_price > 0:
        only.append(_rule(f"Price at least ₹{_num(flt.min_price)}",
                          f"Uses the actual traded close {when}, not the split-adjusted price."))
    if flt.min_avg_turnover_cr > 0:
        only.append(_rule(f"At least ₹{_num(flt.min_avg_turnover_cr)} Cr traded a day",
                          "Median daily turnover over the 20 sessions before the signal."))
    if flt.above_sma200:
        only.append(_rule("Above its 200-day average", f"Close above the 200-day simple moving average {when}."))
    if flt.sma50_above_sma200:
        only.append(_rule("50-day average above the 200-day",
                          "The engine compares the 50-day EMA with the 200-day SMA."))
    if flt.stage2_template:
        only.append(_rule("Minervini Stage-2 Trend Template",
                          "Close above 50-day EMA and 200-day SMA, 50-day EMA above 200-day SMA, "
                          "200-day SMA higher than 20 sessions earlier, price within 25% of its 52-week high, "
                          "and a 3-month RS rank of at least 70."))
    if flt.nifty_regime == "above_sma200":
        only.append(_rule("NIFTY 50 above 200-day SMA",
                          "New entries are paused whenever the NIFTY 50 index is below its 200-day simple moving average."))
    elif flt.nifty_regime == "above_ema50":
        only.append(_rule("NIFTY 50 above 50-day EMA",
                          "New entries are paused whenever the NIFTY 50 index is below its 50-day exponential moving average."))
    min_rs = max(flt.min_rs_rank, 50.0 if flt.rs_vs_nifty_positive else 0.0)
    if min_rs > 0:
        top = _num(100 - min_rs)
        only.append(_rule(f"Top {top}% for 3-month strength",
                          f"63-day return against NIFTY 50, ranked among {uni_peers} "
                          f"(percentile {_num(min_rs)} or better)."))
    if flt.min_vol_ratio_20d > 0:
        if buy_stop:
            only.append(_rule("Volume filter not applied",
                              f"Set to {_num(flt.min_vol_ratio_20d)}× normal, but a buy-stop fills during the "
                              "breakout day, before that day's volume is known."))
        else:
            vol_title = ("Volume at least its 20-day average" if flt.min_vol_ratio_20d == 1.0
                         else f"Volume at least {_num(flt.min_vol_ratio_20d)}× normal")
            only.append(_rule(vol_title,
                              "Signal-day volume against the average of the 20 sessions before it."))
    if flt.min_adx_14 > 0:
        only.append(_rule(f"ADX(14) at least {_num(flt.min_adx_14)}",
                          f"Wilder's trend-strength measure {when}."))

    # ---------------------------------------------------------------- when to sell
    sell: List[Dict[str, str]] = []
    anchor = {"entry": "the buy price", "breakout_level": "the breakout level",
              "signal_close": "the signal-day close"}[ex.stop_anchor]
    by_close = ex.stop_loss_mode == "close"
    check = ("Checked on the daily close; sold at the next morning's open."
             if by_close else
             "Checked against the day's low and sold at the stop price. If it opens below the stop, "
             "the fill is the open.")
    if ex.stop_loss_pct > 0:
        sell.append(_rule(f"{_num(ex.stop_loss_pct)}% below {anchor}", check))
    else:
        sell.append(_rule("No stop-loss", "Losing trades are only closed by the other rules below."))
    if ex.target_pct > 0:
        sell.append(_rule(f"Takes profit at +{_num(ex.target_pct)}%",
                          "Checked on the daily close; sold at the next morning's open." if by_close else
                          "Sold when the day's high reaches it. If both the stop and the target fall inside "
                          "one day's range, the stop is assumed to hit first."))
    if ex.trailing_ma == "trailing_pct":
        sell.append(_rule(f"Falls {_num(ex.trailing_stop_pct)}% from its peak",
                          f"The stop ratchets up to {_num(ex.trailing_stop_pct)}% below the highest high since "
                          "the buy, and is checked like the stop-loss."))
    elif ex.trailing_ma == "atr_chandelier":
        sell.append(_rule(f"ATR Chandelier trail ({_num(ex.atr_mult)}× ATR)",
                          f"The stop ratchets up to {_num(ex.atr_mult)}× ATR(14) below the highest high since "
                          "the buy, and is checked like the stop-loss."))
    elif ex.trailing_ma in _TRAIL_TEXT:
        title, extra = _TRAIL_TEXT[ex.trailing_ma]
        sell.append(_rule(title, "Checked on the close; sold at the next morning's open." + extra))
    if ex.partial_book_at_pct > 0:
        sell.append(_rule(f"Books {_num(ex.partial_book_qty_pct)}% profit at +{_num(ex.partial_book_at_pct)}%",
                          f"A resting limit order sells {_num(ex.partial_book_qty_pct)}% of the shares when the day's high reaches "
                          f"+{_num(ex.partial_book_at_pct)}% above the buy price, moves the stop on the remaining shares to "
                          "the buy price, and lets the rest trail. Counted as one trade with two exits. "
                          "Positions of a single share are not split."))
    if ex.move_sl_to_be_at_pct > 0:
        sell.append(_rule(f"Stop to breakeven at +{_num(ex.move_sl_to_be_at_pct)}%",
                          f"Once a close is {_num(ex.move_sl_to_be_at_pct)}% above the buy price, "
                          "the stop moves up to the buy price."))
    if ex.max_hold_days > 0:
        sell.append(_rule(f"Sold after {ex.max_hold_days} trading days",
                          "Counted from the buy; sold at the next morning's open."))
    if ex.exit_on_universe_drop:
        sell.append(_rule(f"Sold if it leaves {uni_name}", "Checked on each trading day; sold at the next morning's open."))
    sell.append(_rule("Delisted or merged: sold at its last close",
                      "Exits wait while a stock is locked at lower circuit. Trades still open at the end are "
                      "valued at the last close, with no exit charges."))

    # ---------------------------------------------------------------- your account
    acct: List[Dict[str, str]] = []
    slot_pct = _num(round(100.0 / pf.max_positions, 2))
    cap_txt = f"at most {_num(pf.max_alloc_pct)}% of the account in one stock"
    if pf.sizing_mode == "risk_pct":
        acct.append(_rule(f"{_rupees_short(pf.initial_capital)} · {pf.max_positions} stocks at a time",
                          f"Each trade risks {_num(pf.risk_per_trade_pct)}% of the account between the buy price "
                          f"and the stop, capped at {slot_pct}% of the account per stock and {cap_txt}."))
    else:
        acct.append(_rule(f"{_rupees_short(pf.initial_capital)} · {pf.max_positions} stocks at a time",
                          f"Equal money per stock: {slot_pct}% of the account (1/{pf.max_positions}), "
                          f"with {cap_txt}."))
    if pf.max_turnover_pct > 0:
        acct.append(_rule(f"At most {_num(pf.max_turnover_pct)}% of a day's turnover",
                          "Each position is capped at this share of the stock's median daily turnover over "
                          "the 20 sessions before the buy."))
    if pf.instrument == "futures":
        lev = _num(pf.leverage)
        acct.append(_rule(
            "Stock futures, in whole lots" + (f" · {lev}× exposure" if pf.leverage > 1 else ""),
            (f"Each position is worth {lev}× the money above. " if pf.leverage > 1 else
             "Each position is worth the money above, rounded down to whole lots. ")
            + f"{_num(pf.margin_pct)}% of its value is held as margin, and a stock whose lot is worth more "
            "than its share is skipped. Prices follow the cash market."))
        acct.append(_rule(
            f"Carry of {_num(pf.carry_pct)}% a year, rolled monthly",
            "Carry is charged daily on open positions, for the premium futures trade at over cash. At each month "
            f"end, positions roll to the next contract for both legs' charges plus {_num(FUT_ROLL_SPREAD_PCT)}%. "
            "A stock with no contract next month is sold at that month's last close. If the account no longer "
            "covers the margin, the biggest positions are sold at the next open."))
    if pf.cash_interest_pct > 0:
        acct.append(_rule(
            f"Idle cash earns {_num(pf.cash_interest_pct)}% a year",
            "Credited daily, as if parked in a liquid fund: "
            + ("the account's value above the margin held." if pf.instrument == "futures"
               else "the cash not invested in shares.")))
    rank_title, rank_detail = _RANK_TEXT[flt.rank_by]
    acct.append(_rule(rank_title, "When more signals arrive than free slots or cash. " + rank_detail))
    if pf.include_statutory_costs and pf.instrument == "futures":
        acct.append(_rule("STT, stamp duty, exchange fees, GST",
                          f"Futures charges of {_num(FUT_BUY_COST_PCT)}% on buys and {_num(FUT_SELL_COST_PCT)}% "
                          f"on sells (STT at 0.02%), plus {slip}% slippage each side."))
    elif pf.include_statutory_costs:
        acct.append(_rule("STT, stamp duty, exchange fees, GST",
                          f"Delivery charges of {_num(BUY_COST_PCT)}% on buys and {_num(SELL_COST_PCT)}% on sells, "
                          f"plus {slip}% slippage each side."))
    else:
        acct.append(_rule("No taxes or charges",
                          f"Statutory charges are left out; {slip}% slippage each side is still applied."))

    return [
        {"section": "When to buy", "rules": buy},
        {"section": "Only if", "rules": only},
        {"section": "When to sell", "rules": sell},
        {"section": "Your account", "rules": acct},
    ]


_REGIME_TEXT = {
    "nifty_above_sma200": "the Nifty 50 closes above its 200-day average",
    "nifty_above_ema50": "the Nifty 50 closes above its 50-day EMA",
}


def describe_rotation_rules(req: Any) -> List[Dict[str, Any]]:
    """Rules text for a Momentum Rotation config (RotationRunRequest), in the same sections as describe_rules."""
    sc, f, sch, rg, pf = req.score, req.filters, req.schedule, req.regime, req.portfolio
    uni = "Top 500 stocks by trading value" if req.universe == "TOP500_PIT" else "Nifty F&O stocks"
    tot = sc.w10 + sc.w20 + sc.w60 + sc.w125
    parts = [f"{_num(round(w / tot * 100, 1))}% × {k}-day return"
             for k, w in ((10, sc.w10), (20, sc.w20), (60, sc.w60), (125, sc.w125)) if w > 0]
    every = "every month" if sch.rebalance_months == 1 else f"every {sch.rebalance_months} months"

    buy = [
        _rule(f"Hold the {sch.top_n} strongest {uni}",
              f"On the last trading day of the month ({every}), every stock gets a momentum score: "
              + " + ".join(parts) + ". The highest scores are bought at the next morning's open."),
    ]
    if sch.rebalance_months > 1 and sch.offset_months:
        buy.append(_rule(f"Rebalance months shifted by {sch.offset_months}",
                         "Moves which months the rebalance falls in. The first rebalance is always at the start."))

    only: List[Dict[str, str]] = [
        _rule(f"Member of the {uni} on the rebalance day",
              "Membership as it stood on that day, including stocks later delisted or merged."),
    ]
    if f.min_price > 0 or f.min_avg_turnover_cr > 0:
        bits = []
        if f.min_price > 0:
            bits.append(f"price at least ₹{_num(f.min_price)}")
        if f.min_avg_turnover_cr > 0:
            bits.append(f"median daily trading value at least ₹{_num(f.min_avg_turnover_cr)} crore over 20 sessions")
        only.append(_rule("Liquid enough to trade", "; ".join(bits).capitalize() + "."))
    if f.rsi_buy > 0:
        only.append(_rule(f"RSI({f.rsi_period}) at least {_num(f.rsi_buy)} for new buys",
                          "Measured on the rebalance day's close."))
    if f.max_below_high_pct > 0:
        only.append(_rule(f"Within {_num(f.max_below_high_pct)}% of its 52-week high",
                          "The close is no more than this far below the highest high of the last 252 sessions."))
    if f.max_days_since_high > 0 or f.min_days_since_high > 0:
        rng = (f"between {f.min_days_since_high} and {f.max_days_since_high}" if f.max_days_since_high
               else f"at least {f.min_days_since_high}")
        only.append(_rule(f"{rng.capitalize()} sessions since its last 52-week high",
                          "Counts trading sessions since the stock last made a new 52-week high."))
    if f.above_sma200:
        only.append(_rule("Above its 200-day average", "The close is above the 200-day simple moving average."))
    if rg.mode != "none":
        if rg.mode == "nifty_rsi":
            cond = f"the Nifty 50's RSI({rg.rsi_period}) is at least {_num(rg.rsi_level)}"
        elif rg.mode == "nifty_near_high":
            cond = f"the Nifty 50 is within {_num(rg.max_below_high_pct)}% of its 52-week closing high"
        else:
            cond = _REGIME_TEXT[rg.mode]
        only.append(_rule("Market filter on", f"Stocks are held only while {cond}, checked on each rebalance day. "
                          "When it is off, everything is sold and the money waits in cash."))

    keep = sch.exit_rank or sch.top_n
    sell = [
        _rule(f"Sold when it falls below rank {keep}" if keep > sch.top_n else "Sold when it drops out of the top ranks",
              f"On each rebalance day a holding is kept while it still ranks in the top {keep}; "
              "otherwise it is sold at the next open and replaced by the best-ranked stock not held. "
              "A holding doesn't have to pass the new-buy filters again: only its rank, the RSI sell level and "
              "universe membership decide."),
    ]
    if f.rsi_sell > 0:
        sell.append(_rule(f"Sold if RSI({f.rsi_period}) is below {_num(f.rsi_sell)}", "Checked on each rebalance day."))
    if sch.stop_loss_pct > 0:
        sell.append(_rule(f"Stop loss {_num(sch.stop_loss_pct)}% below the buy price",
                          "Checked on every close; sold at the next open. The slot stays in cash until the next rebalance."))
    sell.append(_rule("Sold if it leaves the universe, or is delisted or merged",
                      "Delisted stocks settle at their last close. Sells wait while a stock is locked at lower circuit. "
                      "Holdings still open at the end are valued at the last close, with no exit charges."))

    slot = _num(round(100.0 / sch.top_n, 2))
    acct = [
        _rule(f"{_rupees_short(pf.initial_capital)} · {sch.top_n} stocks",
              f"Each new buy gets {slot}% of the account's value (1/{sch.top_n}), at most {_num(pf.max_alloc_pct)}% "
              "and never more than the cash available. Holdings are not resized when kept."),
    ]
    if pf.cash_interest_pct > 0:
        acct.append(_rule(f"Idle cash earns {_num(pf.cash_interest_pct)}% a year", "Credited daily on uninvested cash."))
    slip = _num(pf.slippage_pct)
    if pf.include_statutory_costs:
        acct.append(_rule("STT, stamp duty, exchange fees, GST",
                          f"Delivery charges of {_num(BUY_COST_PCT)}% on buys and {_num(SELL_COST_PCT)}% on sells, "
                          f"plus {slip}% slippage each side."))
    else:
        acct.append(_rule("No taxes or charges", f"Statutory charges are left out; {slip}% slippage each side is still applied."))
    return [
        {"section": "When to buy", "rules": buy},
        {"section": "Only if", "rules": only},
        {"section": "When to sell", "rules": sell},
        {"section": "Your account", "rules": acct},
    ]
