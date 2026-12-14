"""
Momentum Rotation backtest: every rebalance, rank the universe by a weighted multi-period return score,
hold the top N in equal amounts, and rotate.

Point in time, like the signal engine: each rebalance uses that day's universe membership (delisted stocks
included) and only data known at that day's close. Orders fill at the next session's open with slippage
and NSE charges. Results come back in the same shape as backtest_engine.run_backtest, plus a `rotation`
block (every rebalance's buys / sells / kept, and the orders for the next rebalance).
"""
from __future__ import annotations

import datetime
import math
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from app.schemas.backtest import RotationRunRequest
from app.services.backtest_engine import (
    ENGINE_VERSION,
    NSE_BUY_COST_RATE,
    NSE_SELL_COST_RATE,
    UNIVERSE_LABELS,
    BacktestStore,
    _is_locked_circuit,
    _resolve_date_range,
    get_store,
    universe_arrays,
)
from app.services.backtest_indicators import rsi_panel, sessions_since_new_high

ROTATION_VERSION = "2026.12-rotation1"
PERIODS = (10, 20, 60, 125)
WARMUP_BARS = 126          # the 125-session return needs 125 bars before the first rebalance
EXIT_LABELS = {
    "RANK_DROP": "Fell out of the top ranks",
    "RSI_EXIT": "RSI fell below the sell level",
    "UNIVERSE_DROP": "Left the universe",
    "REGIME_OFF": "Market filter turned off",
    "STOP_LOSS_CLOSE": "Closed below the stop",
    "DELISTED_OR_MERGED": "Delisted or merged",
}


def rotation_config_hash(req: RotationRunRequest, dataset_version: str) -> str:
    import hashlib
    import json
    raw = json.dumps({"rot": req.model_dump(), "ds": dataset_version, "v": ROTATION_VERSION}, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _ffill_close(close: np.ndarray, valid: np.ndarray) -> np.ndarray:
    """Last known close at each row (NaN before a stock's first valid bar)."""
    c = np.where((valid == 1) & np.isfinite(close), close, np.nan).astype(np.float64)
    idx = np.where(np.isfinite(c), np.arange(c.shape[0])[:, None], 0)
    np.maximum.accumulate(idx, axis=0, out=idx)
    out = c[idx, np.arange(c.shape[1])[None, :]]
    return out


def _scheduled(next_date: str, req: RotationRunRequest) -> bool:
    """Is the month that `next_date` falls in a rebalance month?"""
    sch = req.schedule
    m = int(next_date[:4]) * 12 + int(next_date[5:7]) - 1
    return (m - sch.offset_months) % sch.rebalance_months == 0


class _Ctx:
    """Per-run arrays the selection needs, cut to the universe's columns."""

    def __init__(self, store: BacktestStore, req: RotationRunRequest):
        arr, n = universe_arrays(store, req.universe)
        self.arr, self.N = arr, n
        valid = np.asarray(arr["valid"])
        self.valid = valid
        self.close_ff = _ffill_close(np.asarray(arr["adj_close"], dtype=np.float64), valid)
        self.rsi = rsi_panel(np.asarray(arr["adj_close"], dtype=np.float64), valid, req.filters.rsi_period)
        f = req.filters
        self.days_since_high = None
        if f.max_days_since_high > 0 or f.min_days_since_high > 0:
            self.days_since_high = sessions_since_new_high(
                np.asarray(arr["adj_high"], dtype=np.float64), np.asarray(arr["prior_high_252"], dtype=np.float64), valid)
        w = req.score
        tot = w.w10 + w.w20 + w.w60 + w.w125
        self.weights = [(k, wk / tot) for k, wk in zip(PERIODS, (w.w10, w.w20, w.w60, w.w125)) if wk > 0]


def _regime_on(store: BacktestStore, req: RotationRunRequest, t: int, n50_rsi: Optional[np.ndarray]) -> bool:
    rg = req.regime
    if rg.mode == "none":
        return True
    px = float(store.nifty50_close[t])
    if not np.isfinite(px):
        return True
    if rg.mode == "nifty_above_sma200":
        ref = float(store.nifty50_sma200[t])
        return not np.isfinite(ref) or px > ref
    if rg.mode == "nifty_above_ema50":
        ref = float(store.nifty50_ema50[t])
        return not np.isfinite(ref) or px > ref
    if rg.mode == "nifty_rsi":
        r = float(n50_rsi[t]) if n50_rsi is not None else float("nan")
        return not np.isfinite(r) or r >= rg.rsi_level
    # nifty_near_high: within x% of the highest close of the last 252 sessions (today included)
    lo = max(0, t - 251)
    hi = float(np.nanmax(store.nifty50_close[lo:t + 1]))
    return px >= hi * (1.0 - rg.max_below_high_pct / 100.0)


def _rank(ctx: _Ctx, req: RotationRunRequest, t: int) -> Tuple[np.ndarray, np.ndarray, Dict[str, np.ndarray]]:
    """
    Score every stock on row t's close. Returns (score, buy_ok, parts): score is NaN where it can't be
    computed; buy_ok marks stocks a new buy may come from (universe member, traded, liquid, passes filters).
    """
    a, f = ctx.arr, req.filters
    c = ctx.close_ff[t]
    rets: Dict[str, np.ndarray] = {}
    score = np.zeros(ctx.N)
    with np.errstate(invalid="ignore", divide="ignore"):
        for k in PERIODS:
            past = ctx.close_ff[t - k] if t - k >= 0 else np.full(ctx.N, np.nan)
            rets[f"r{k}"] = c / past - 1.0
        for k, wk in ctx.weights:
            score = score + wk * rets[f"r{k}"]
        ok = (a["member"][t] == 1) & (ctx.valid[t] == 1) & np.isfinite(score)
        if f.min_price > 0:
            ok &= np.isfinite(a["raw_close"][t]) & (a["raw_close"][t] >= f.min_price)
        if f.min_avg_turnover_cr > 0:
            tm = a["turnover_med_20"][t]
            ok &= np.isfinite(tm) & (tm >= f.min_avg_turnover_cr * 1e7)
        if f.above_sma200:
            ok &= np.isfinite(a["sma_200"][t]) & (a["adj_close"][t] > a["sma_200"][t])
        if f.rsi_buy > 0:
            ok &= np.isfinite(ctx.rsi[t]) & (ctx.rsi[t] >= f.rsi_buy)
        if f.max_below_high_pct > 0:
            h52 = np.fmax(a["prior_high_252"][t], a["adj_high"][t])
            ok &= np.isfinite(h52) & (a["adj_close"][t] >= h52 * (1.0 - f.max_below_high_pct / 100.0))
        if ctx.days_since_high is not None:
            ds = ctx.days_since_high[t]
            ok &= np.isfinite(ds) & (ds >= f.min_days_since_high)
            if f.max_days_since_high > 0:
                ok &= ds <= f.max_days_since_high
    rets["rsi"] = ctx.rsi[t]
    return np.where(np.isfinite(score), score, np.nan), ok, rets


def _decide(ctx: _Ctx, req: RotationRunRequest, t: int, held: List[int], regime_on: bool
            ) -> Dict[str, Any]:
    """One rebalance decision on row t's close: which holdings to sell (and why), keep, and buy."""
    sch, f = req.schedule, req.filters
    score, buy_ok, parts = _rank(ctx, req, t)
    order = np.flatnonzero(buy_ok)
    order = order[np.argsort(-score[order], kind="stable")]
    cand_scores = score[order]

    def rank_of(s: int) -> int:
        # Rank among this rebalance's candidates: 1 + how many candidates score higher
        sc = score[s]
        if not np.isfinite(sc):
            return 10 ** 6
        return int(np.sum(cand_scores > sc)) + 1

    keep_rank = sch.exit_rank or sch.top_n
    sells: List[Tuple[int, str]] = []
    kept: List[int] = []
    for s in held:
        if not regime_on:
            sells.append((s, "REGIME_OFF"))
        elif ctx.arr["member"][t, s] != 1:
            sells.append((s, "UNIVERSE_DROP"))
        elif f.rsi_sell > 0 and not (np.isfinite(parts["rsi"][s]) and parts["rsi"][s] >= f.rsi_sell):
            sells.append((s, "RSI_EXIT"))
        elif rank_of(s) > keep_rank:
            sells.append((s, "RANK_DROP"))
        else:
            kept.append(s)
    buys: List[int] = []
    if regime_on:
        slots = sch.top_n - len(kept)
        for s in order:
            if slots <= 0:
                break
            s = int(s)
            if s in kept or s in held:
                continue
            buys.append(s)
            slots -= 1
    return {"score": score, "order": order, "parts": parts, "sells": sells, "kept": kept, "buys": buys,
            "rank_of": rank_of}


def _stock_row(store: BacktestStore, ctx: _Ctx, d: Dict[str, Any], s: int, t: int) -> Dict[str, Any]:
    p = d["parts"]

    def pct(x: float) -> Optional[float]:
        return round(float(x) * 100.0, 2) if np.isfinite(x) else None
    return {
        "symbol": store.symbols[s],
        "rank": d["rank_of"](s) if d["rank_of"](s) < 10 ** 6 else None,
        "score": pct(d["score"][s]),
        "r10": pct(p["r10"][s]), "r20": pct(p["r20"][s]), "r60": pct(p["r60"][s]), "r125": pct(p["r125"][s]),
        "rsi": round(float(p["rsi"][s]), 1) if np.isfinite(p["rsi"][s]) else None,
        "close": round(float(ctx.close_ff[t, s]), 2) if np.isfinite(ctx.close_ff[t, s]) else None,
    }


def run_rotation(req: RotationRunRequest) -> Dict[str, Any]:
    t0 = time.perf_counter()
    store = get_store()
    store.ensure_loaded()
    if store.T == 0:
        raise ValueError("No backtest data is loaded.")
    ctx = _Ctx(store, req)
    a = ctx.arr
    adj_open, adj_high, adj_low, adj_close = a["adj_open"], a["adj_high"], a["adj_low"], a["adj_close"]
    valid = ctx.valid
    sch, pf = req.schedule, req.portfolio

    requested_start = req.start_date
    s_idx, e_idx = _resolve_date_range(store.dates, req.start_date, req.end_date, store.first_tradable_idx)
    warmup_note = None
    if s_idx - 1 < WARMUP_BARS:
        s_idx = WARMUP_BARS + 1
        warmup_note = "Starts later than requested: the 125-day return needs 125 sessions of history first."
    if s_idx >= e_idx:
        raise ValueError("The test period is too short. Pick an end date at least a few months after the start.")
    win_T = e_idx - s_idx + 1

    n50_rsi = None
    if req.regime.mode == "nifty_rsi":
        n50 = store.nifty50_close.astype(np.float64)[:, None]
        n50_rsi = rsi_panel(n50, np.isfinite(n50).astype(np.uint8), req.regime.rsi_period)[:, 0]

    slip = pf.slippage_pct / 100.0
    buy_rate = NSE_BUY_COST_RATE if pf.include_statutory_costs else 0.0
    sell_rate = NSE_SELL_COST_RATE if pf.include_statutory_costs else 0.0
    sl_frac = sch.stop_loss_pct / 100.0
    int_frac = pf.cash_interest_pct / 100.0
    date_objs = [datetime.date.fromisoformat(store.dates[s_idx + i]) for i in range(win_T)]

    cash = float(pf.initial_capital)
    positions: Dict[int, Dict[str, Any]] = {}
    last_close: Dict[int, float] = {}
    pending_sells: Dict[int, str] = {}
    pending_buys: List[Tuple[int, int, float, Dict[str, Any]]] = []   # (s, signal_t, signal_close, meta)
    trades: List[Dict[str, Any]] = []
    rebalances: List[Dict[str, Any]] = []
    equity = np.zeros(win_T)
    invested = np.zeros(win_T)
    n_open = np.zeros(win_T, dtype=np.int32)
    total_costs = 0.0
    interest = 0.0
    trade_id = 0
    passed = {"upper_circuit": 0, "no_trade_next_day": 0, "no_cash": 0}
    n_selected = 0
    n_bought = 0
    deferred_sells = 0

    def trade_record(s: int, pos: Dict[str, Any], exit_t: int, exit_px: float, sell_cost: float,
                     reason: str, is_open: bool) -> Dict[str, Any]:
        nonlocal trade_id
        trade_id += 1
        cost = pos["buy_cost"] + sell_cost
        gross = (exit_px - pos["entry_px"]) * pos["qty"]
        net = gross - cost
        inv = pos["entry_px"] * pos["qty"]
        hi, hi_t = (pos["hi"], pos["hi_t"]) if pos["hi"] >= exit_px else (exit_px, exit_t)
        lo, lo_t = (pos["lo"], pos["lo_t"]) if pos["lo"] <= exit_px else (exit_px, exit_t)
        return {
            "id": trade_id,
            "security_key": store.security_keys[s],
            "symbol": store.symbols[s],
            "is_delisted": store.is_delisted[s],
            "signal_date": store.dates[pos["sig_t"]],
            "entry_date": store.dates[pos["entry_t"]],
            "exit_date": store.dates[exit_t],
            "entry_price": round(pos["entry_px"], 2),
            "exit_price": round(exit_px, 2),
            "qty": pos["qty"],
            "gross_pnl": round(gross, 2),
            "costs": round(cost, 2),
            "net_pnl": round(net, 2),
            "net_pct": round(net / inv * 100.0 if inv > 0 else 0.0, 2),
            "hold_days": exit_t - pos["entry_t"],
            "exit_reason": reason,
            "is_open": is_open,
            "pattern_meta": dict(pos["meta"], type="momentum_rotation", initial_sl=round(pos["sl"], 2),
                                 entry_fill="next_open", stop_anchor="entry", size_set_by="slot"),
            "path": {
                "signal_close": round(pos["sig_close"], 2),
                "best_pct": round((hi / pos["entry_px"] - 1.0) * 100.0, 2),
                "best_date": store.dates[hi_t],
                "worst_pct": round((lo / pos["entry_px"] - 1.0) * 100.0, 2),
                "worst_date": store.dates[lo_t],
                "breakeven_date": None,
                "final_sl": round(pos["sl"], 2),
            },
        }

    def close_pos(s: int, t: int, raw_px: float, reason: str) -> None:
        nonlocal cash, total_costs
        pos = positions.pop(s)
        px = raw_px * (1.0 - slip)
        gross = pos["qty"] * px
        cost = gross * sell_rate
        cash += gross - cost
        total_costs += cost
        trades.append(trade_record(s, pos, t, px, cost, reason, False))

    prev_equity = float(pf.initial_capital)
    signal_rows = set()
    for t in range(s_idx - 1, e_idx):
        nxt = store.dates[t + 1]
        if t == s_idx - 1 or (store.dates[t][5:7] != nxt[5:7] and _scheduled(nxt, req)):
            signal_rows.add(t)

    def rebalance(t: int) -> None:
        """Decide on row t's close; orders fill at row t+1's open."""
        nonlocal pending_buys, n_selected
        on = _regime_on(store, req, t, n50_rsi)
        held = [s for s in positions.keys() if s not in pending_sells]
        d = _decide(ctx, req, t, held, on)
        for s, reason in d["sells"]:
            pending_sells[s] = reason
        pending_buys = []
        for s in d["buys"]:
            pending_buys.append((s, t, float(ctx.close_ff[t, s]),
                                 {"rank": d["rank_of"](s), "score_pct": round(float(d["score"][s]) * 100.0, 2)}))
        n_selected += len(d["buys"])
        top = [int(x) for x in d["order"][: sch.top_n + 5]]
        rebalances.append({
            "signal_date": store.dates[t],
            "trade_date": store.dates[t + 1],
            "regime_on": on,
            "candidates": int(len(d["order"])),
            "buys": [_stock_row(store, ctx, d, s, t) for s in d["buys"]],
            "sells": [dict(_stock_row(store, ctx, d, s, t), reason=r, reason_label=EXIT_LABELS[r]) for s, r in d["sells"]],
            "kept": [_stock_row(store, ctx, d, s, t) for s in d["kept"]],
            "top": [_stock_row(store, ctx, d, s, t) for s in top],
        })

    if s_idx - 1 in signal_rows:
        rebalance(s_idx - 1)

    for rel in range(win_T):
        t = s_idx + rel

        # A. Open: queued sells, then buys (sells free the cash the buys use)
        if pending_sells:
            for s, reason in list(pending_sells.items()):
                if s not in positions:
                    pending_sells.pop(s)
                    continue
                if valid[t, s] != 1:
                    continue
                o, h, lw, c = (float(adj_open[t, s]), float(adj_high[t, s]), float(adj_low[t, s]),
                               float(adj_close[t, s]))
                if _is_locked_circuit(o, h, lw, c, last_close.get(s, o), "lower"):
                    deferred_sells += 1
                    continue
                close_pos(s, t, o, reason)
                pending_sells.pop(s)
        if pending_buys:
            slot_value = prev_equity / sch.top_n
            cap_value = prev_equity * pf.max_alloc_pct / 100.0
            for s, sig_t, sig_close, meta in pending_buys:
                if valid[t, s] != 1:
                    passed["no_trade_next_day"] += 1
                    continue
                o, h, lw, c = (float(adj_open[t, s]), float(adj_high[t, s]), float(adj_low[t, s]),
                               float(adj_close[t, s]))
                if _is_locked_circuit(o, h, lw, c, sig_close, "upper"):
                    passed["upper_circuit"] += 1
                    continue
                px = o * (1.0 + slip)
                budget = min(slot_value, cap_value, cash)
                qty = int(budget // (px * (1.0 + buy_rate))) if px > 0 else 0
                if qty <= 0:
                    passed["no_cash"] += 1
                    continue
                cost = qty * px * buy_rate
                cash -= qty * px + cost
                total_costs += cost
                n_bought += 1
                positions[s] = {"qty": qty, "entry_px": px, "entry_t": t, "sig_t": sig_t, "sig_close": sig_close,
                                "buy_cost": cost, "hi": h, "hi_t": t, "lo": lw, "lo_t": t,
                                "sl": px * (1.0 - sl_frac) if sl_frac > 0 else 0.0, "meta": meta}
            pending_buys = []

        # B. Close: mark to market, delistings, stops
        mtm = 0.0
        for s in list(positions.keys()):
            pos = positions[s]
            if valid[t, s] == 1:
                c = float(adj_close[t, s])
                last_close[s] = c
                if float(adj_high[t, s]) > pos["hi"]:
                    pos["hi"], pos["hi_t"] = float(adj_high[t, s]), t
                if float(adj_low[t, s]) < pos["lo"]:
                    pos["lo"], pos["lo_t"] = float(adj_low[t, s]), t
            else:
                c = last_close.get(s, pos["entry_px"])
            if t >= int(store.last_valid_idx[s]) and store.is_delisted[s]:
                close_pos(s, t, c, "DELISTED_OR_MERGED")
                pending_sells.pop(s, None)
                continue
            if sl_frac > 0 and valid[t, s] == 1 and c < pos["sl"] and s not in pending_sells and t < e_idx:
                pending_sells[s] = "STOP_LOSS_CLOSE"
            mtm += pos["qty"] * c
        equity[rel] = cash + mtm
        invested[rel] = mtm / equity[rel] if equity[rel] > 0 else 0.0
        n_open[rel] = len(positions)
        prev_equity = float(equity[rel])
        if int_frac > 0 and rel < win_T - 1 and cash > 0:
            inc = cash * int_frac * (date_objs[rel + 1] - date_objs[rel]).days / 365.0
            cash += inc
            interest += inc

        # C. Rebalance decision on this close, filled at the next open
        if t in signal_rows and t < e_idx:
            rebalance(t)

    open_trades: List[Dict[str, Any]] = []
    for s in sorted(positions.keys(), key=lambda k: (positions[k]["entry_t"], k)):
        pos = positions[s]
        mark = float(adj_close[e_idx, s]) if valid[e_idx, s] == 1 else last_close.get(s, pos["entry_px"])
        open_trades.append(trade_record(s, pos, e_idx, mark, 0.0, "OPEN", True))

    # Orders for the next rebalance, decided on the latest close in the data (not the test's end date)
    last_t = store.T - 1
    held_now = [s for s in positions.keys()] if e_idx == last_t else []
    on_now = _regime_on(store, req, last_t, n50_rsi)
    d_now = _decide(ctx, req, last_t, held_now, on_now)
    target = [int(x) for x in d_now["order"][: sch.top_n]] if on_now else []
    per_stock = min(pf.initial_capital / sch.top_n, pf.initial_capital * pf.max_alloc_pct / 100.0)
    fresh = []
    for s in target:
        row = _stock_row(store, ctx, d_now, s, last_t)
        raw = float(a["raw_close"][last_t, s])
        row["raw_close"] = round(raw, 2) if np.isfinite(raw) else None
        row["qty"] = int(per_stock // raw) if np.isfinite(raw) and raw > 0 else 0
        row["value"] = round(row["qty"] * raw, 2) if row["qty"] else 0.0
        fresh.append(row)
    nxt_reb = None
    for k in range(1, 13):
        y, m = int(store.dates[last_t][:4]), int(store.dates[last_t][5:7]) + k
        y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
        probe = f"{y:04d}-{m:02d}-01"
        if _scheduled(probe, req):
            nxt_reb = probe[:7]
            break
    current = {
        "as_of": store.dates[last_t],
        "regime_on": on_now,
        "next_rebalance_month": nxt_reb,
        "capital": pf.initial_capital,
        "per_stock": round(per_stock, 2),
        "portfolio": fresh,
        "if_following": {
            "applies": e_idx == last_t,
            "sells": [dict(_stock_row(store, ctx, d_now, s, last_t), reason=r, reason_label=EXIT_LABELS[r])
                      for s, r in d_now["sells"]],
            "kept": [_stock_row(store, ctx, d_now, s, last_t) for s in d_now["kept"]],
            "buys": [_stock_row(store, ctx, d_now, s, last_t) for s in d_now["buys"]],
        },
    }

    notes: List[str] = []
    if warmup_note:
        notes.append(warmup_note)
    if req.universe == "TOP500_PIT":
        notes.append(
            "Top 500 by trading value: rebuilt each month from the previous ~6 months' median daily traded value, "
            "an approximation of the Nifty 500 (NSE doesn't publish its past member lists in bulk)."
        )
    if deferred_sells:
        notes.append(f"{deferred_sells} sell orders waited a day or more because the stock was locked at its lower circuit.")
    if passed["upper_circuit"]:
        notes.append(f"{passed['upper_circuit']} buys were skipped because the stock opened locked at its upper circuit.")

    out = _analytics(store, req, s_idx, e_idx, equity, invested, n_open, trades, open_trades,
                     float(pf.initial_capital), total_costs, interest)
    out["funnel"] = {
        "signals": int(n_selected),
        "taken": int(n_bought),
        "passed_up": {k: int(v) for k, v in passed.items()},
        "still_open": len(open_trades),
        "size_set_by": {"slot": int(n_bought)},
        "avg_invested_pct": round(float(np.mean(invested)) * 100.0, 1),
        "days_invested_pct": round(float(np.mean(n_open > 0)) * 100.0, 1),
        "rebalances": len(rebalances),
        "avg_turnover_per_rebalance": round(
            float(np.mean([len(r["buys"]) for r in rebalances[1:]])) if len(rebalances) > 1 else 0.0, 1),
    }
    out["notes"] = notes
    out["rotation"] = {"rebalances": rebalances, "current": current}
    out["meta"].update({
        "mode": "rotation",
        "requested_start_date": requested_start,
        "warmup_adjusted": warmup_note is not None,
        "warmup_note": warmup_note,
        "securities_scanned": ctx.N,
        "config_hash": rotation_config_hash(req, store.meta.get("dataset_version", "v1")),
        "compute_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    })
    from app.services.backtest_rules import describe_rotation_rules
    out["rules"] = describe_rotation_rules(req)
    return out


def _analytics(store: BacktestStore, req: RotationRunRequest, s_idx: int, e_idx: int, equity: np.ndarray,
               invested: np.ndarray, n_open: np.ndarray, trades: List[Dict[str, Any]],
               open_trades: List[Dict[str, Any]], init_cap: float, total_costs: float,
               interest: float) -> Dict[str, Any]:
    """KPIs, equity curve and monthly / yearly tables: the same definitions as run_backtest."""
    win_T = len(equity)
    final_eq = float(equity[-1])
    bench = store.nifty50_close[s_idx:e_idx + 1].astype(np.float64)
    bench_eq = bench / (bench[0] if bench[0] > 0 else 1.0) * init_cap
    d0, d1 = store.dates[s_idx], store.dates[e_idx]
    years = max((datetime.date.fromisoformat(d1) - datetime.date.fromisoformat(d0)).days / 365.25, 1 / 365.25)
    cagr = ((final_eq / init_cap) ** (1 / years) - 1) * 100 if final_eq > 0 else -100.0
    bench_cagr = ((bench_eq[-1] / init_cap) ** (1 / years) - 1) * 100 if bench_eq[-1] > 0 else 0.0
    run_max = np.maximum.accumulate(equity)
    dd = (equity / np.maximum(run_max, 1e-6) - 1) * 100
    i_dd = int(np.argmin(dd))
    i_pk = int(np.argmax(equity[: i_dd + 1]))
    rets = np.diff(equity) / np.maximum(equity[:-1], 1e-6)
    sd = float(np.std(rets))
    sharpe = float(np.mean(rets)) / sd * math.sqrt(252) if sd > 1e-9 else 0.0
    max_dd = float(dd[i_dd])
    n = len(trades)
    win = [x for x in trades if x["net_pnl"] > 0]
    lose = [x for x in trades if x["net_pnl"] <= 0]
    wr = len(win) / n * 100 if n else 0.0
    gw, gl = sum(x["net_pnl"] for x in win), abs(sum(x["net_pnl"] for x in lose))
    pfac = gw / gl if gl > 1e-6 else (99.9 if gw > 0 else 0.0)
    aw = sum(x["net_pct"] for x in win) / len(win) if win else 0.0
    al = sum(x["net_pct"] for x in lose) / len(lose) if lose else 0.0

    curve = [{"date": store.dates[s_idx + i], "equity": round(float(equity[i]), 2),
              "benchmark": round(float(bench_eq[i]), 2), "dd_pct": round(float(dd[i]), 2),
              "open_positions": int(n_open[i])} for i in range(win_T)]

    ym: Dict[Tuple[int, int], Tuple[float, float]] = {}
    for i in range(win_T):
        ds = store.dates[s_idx + i]
        ym[(int(ds[:4]), int(ds[5:7]))] = (float(equity[i]), float(bench_eq[i]))
    monthly, yearly = [], []
    pm, py, pb = init_cap, init_cap, init_cap
    for y in sorted({k[0] for k in ym}):
        months: List[Optional[float]] = [None] * 12
        ye, yb = py, pb
        for m in range(1, 13):
            if (y, m) in ym:
                ce, cb = ym[(y, m)]
                months[m - 1] = round((ce / pm - 1) * 100, 2) if pm > 0 else 0.0
                pm, ye, yb = ce, ce, cb
        ys = (ye / py - 1) * 100 if py > 0 else 0.0
        yb_ = (yb / pb - 1) * 100 if pb > 0 else 0.0
        monthly.append({"year": y, "months": months, "ytd": round(ys, 2)})
        yearly.append({"year": y, "strategy_pct": round(ys, 2), "benchmark_pct": round(yb_, 2),
                       "alpha_pct": round(ys - yb_, 2)})
        py, pb = ye, yb

    # Drawdown episodes (peak -> recovery), for the drawdown table
    episodes = []
    in_dd, start = False, 0
    for i in range(win_T):
        if dd[i] < 0 and not in_dd:
            in_dd, start = True, max(i - 1, 0)
        elif dd[i] >= 0 and in_dd:
            lo = start + int(np.argmin(dd[start:i]))
            episodes.append((float(dd[lo]), start, lo, i))
            in_dd = False
    if in_dd:
        lo = start + int(np.argmin(dd[start:]))
        episodes.append((float(dd[lo]), start, lo, None))
    depths = [e[0] for e in episodes if e[0] <= -1.0]
    worst = sorted(episodes)[:5]

    return {
        "meta": {
            "universe": req.universe,
            "universe_label": UNIVERSE_LABELS.get(req.universe, req.universe),
            "instrument": "cash",
            "dataset_version": store.meta.get("dataset_version", "v1"),
            "engine_version": f"{ENGINE_VERSION}+{ROTATION_VERSION}",
            "delisted_included": int(store.meta.get("delisted_or_merged_count", 0)),
            "start_date": d0,
            "end_date": d1,
            "trading_days": win_T,
            "random_seed": None,
        },
        "kpis": {
            "initial_capital": round(init_cap, 2),
            "final_equity": round(final_eq, 2),
            "net_profit": round(final_eq - init_cap, 2),
            "total_return_pct": round((final_eq / init_cap - 1) * 100, 2),
            "cagr_pct": round(cagr, 2),
            "benchmark_cagr_pct": round(bench_cagr, 2),
            "alpha_cagr_pct": round(cagr - bench_cagr, 2),
            "max_drawdown_pct": round(max_dd, 2),
            "max_dd_start": store.dates[s_idx + i_pk],
            "max_dd_end": store.dates[s_idx + i_dd],
            "sharpe": round(sharpe, 2),
            "calmar": round(cagr / abs(max_dd), 2) if abs(max_dd) > 1e-6 else 0.0,
            "total_trades": n,
            "open_trades": len(open_trades),
            "open_pnl": round(sum(x["net_pnl"] for x in open_trades), 2),
            "win_rate_pct": round(wr, 2),
            "winners": len(win),
            "losers": len(lose),
            "profit_factor": round(pfac, 2),
            "expectancy_pct": round(wr / 100 * aw + (1 - wr / 100) * al, 2),
            "avg_win_pct": round(aw, 2),
            "avg_loss_pct": round(al, 2),
            "avg_hold_days": round(sum(x["hold_days"] for x in trades) / n, 1) if n else 0.0,
            "total_costs": round(total_costs, 2),
            "interest_earned": round(interest, 2),
            "current_drawdown_pct": round(float(dd[-1]), 2),
            "drawdowns_over_1pct": len(depths),
            "median_drawdown_pct": round(float(np.median(depths)), 2) if depths else 0.0,
        },
        "drawdowns": [{"depth_pct": round(e[0], 2), "peak": store.dates[s_idx + e[1]],
                       "trough": store.dates[s_idx + e[2]],
                       "recovered": store.dates[s_idx + e[3]] if e[3] is not None else None,
                       "sessions": (e[3] if e[3] is not None else win_T - 1) - e[1]} for e in worst],
        "equity_curve": curve,
        "monthly_returns": monthly,
        "yearly_returns": yearly,
        "trades": trades + open_trades,
    }
