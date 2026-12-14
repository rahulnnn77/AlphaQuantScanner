"""
Admin-only permutation/combination strategy optimizer for AlphaQuant Backtester.

Sweeps a bounded Cartesian grid over entry patterns, filters, exit rules, and
portfolio sizing using the exact same survivorship-bias-free `run_backtest`
engine, ranks combinations by the chosen objective, and automatically runs a
First-Half vs Second-Half split check on the top N winners to flag overfitting.
"""

from __future__ import annotations

import itertools
import random
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.schemas.backtest import AdminOptimizeRequest, BacktestRunRequest
from app.services.backtest_engine import ENGINE_VERSION, BacktestStore, get_store, run_backtest
from app.services.backtest_robustness import split_dates

OPTIMIZER_VERSION = "2"
MAX_OPTIMIZE_COMBOS = 250

Progress = Callable[[int, int, str], None]

PATTERN_SHORT = {
    "52w_high": "Breakout",
    "trendline_breakout": "Trendline",
    "hps_alpha": "HPS Alpha",
    "ema_pullback": "EMA Pullback",
    "vcp_breakout": "VCP",
    "supertrend_flip": "Supertrend",
    "bb_squeeze": "BB Squeeze",
    "ma_crossover": "MA Cross",
    "rsi_reversal": "RSI Bounce",
    "macd_cross": "MACD",
    "inside_bar_breakout": "Inside Bar",
    "volume_breakout": "Vol Breakout",
    "defender_bullish": "Defender",
    "custom_screen": "Custom",
}

LOOKBACK_SHORT = {
    0: "ATH",
    20: "20D",
    50: "50D",
    63: "63D",
    126: "126D",
    252: "52W",
}

TRAIL_SHORT = {
    "none": "No Trail",
    "ema_10": "EMA10",
    "ema_21": "EMA21",
    "ema_50": "EMA50",
    "sma_50": "EMA50",
    "ema_63": "EMA63",
    "hps_alpha": "HPS63",
    "trailing_pct": "Trail%",
    "atr_chandelier": "ATR Trail",
    "supertrend_10_3": "ST(10,3)",
}


def _noop(done: int, total: int, stage: str) -> None:
    return None


def _dedup(seq: List[Any]) -> List[Any]:
    out: List[Any] = []
    for item in seq:
        if item not in out:
            out.append(item)
    return out


def _with_overrides(base: BacktestRunRequest, overrides: Dict[str, Any]) -> BacktestRunRequest:
    data = base.model_dump(by_alias=True)
    for path, val in overrides.items():
        node = data
        parts = path.split(".")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = val
    return BacktestRunRequest.model_validate(data)


def _build_combo(
    base: BacktestRunRequest,
    pat: str,
    lb: int,
    sma200: bool,
    vol: float,
    adx: float,
    rnk: str,
    sl: float,
    trail: str,
    tgt: float,
    be: float,
    pos: int,
) -> Tuple[Dict[str, Any], BacktestRunRequest]:
    overrides = {
        "entry.pattern": pat,
        "entry.params.lookback_days": lb,
        "filters.above_sma200": sma200,
        "filters.min_vol_ratio_20d": vol,
        "filters.min_adx_14": adx,
        "filters.rank_by": rnk,
        "exit.stop_loss_pct": sl,
        "exit.trailing_ma": trail,
        "exit.target_pct": tgt,
        "exit.move_sl_to_be_at_pct": be,
        "portfolio.max_positions": pos,
    }
    cfg = _with_overrides(base, overrides)
    params_summary = {
        "pattern": pat,
        "lookback_days": lb if pat == "52w_high" else None,
        "above_sma200": sma200,
        "min_vol_ratio_20d": vol,
        "min_adx_14": adx,
        "rank_by": rnk,
        "stop_loss_pct": sl,
        "trailing_ma": trail,
        "target_pct": tgt,
        "move_sl_to_be_at_pct": be,
        "max_positions": pos,
    }
    return params_summary, cfg


def expand_combinations(
    req: AdminOptimizeRequest,
) -> Tuple[List[Tuple[Dict[str, Any], BacktestRunRequest]], int, bool]:
    """
    Expand the requested grid into (combos, total_space, was_sampled).
    - `lookback_days` only expands for `52w_high` patterns to avoid redundant runs.
    - When `total_space <= req.max_samples`, runs every combination exhaustively.
    - When `total_space > req.max_samples`, draws a deterministic stratified random
      sample of `req.max_samples` unique combinations spread evenly across all
      selected (pattern, lookback) buckets without materializing the full grid.
    """
    base = req.base_config
    g = req.grid

    patterns = _dedup(g.patterns) if g.patterns else [base.entry.pattern]
    lookbacks_raw = _dedup(g.lookback_days) if g.lookback_days else [base.entry.params.lookback_days]
    sma200_vals = _dedup(g.above_sma200) if g.above_sma200 else [base.filters.above_sma200]
    vol_vals = _dedup([float(v) for v in g.min_vol_ratio_20d]) if g.min_vol_ratio_20d else [float(base.filters.min_vol_ratio_20d)]
    adx_vals = _dedup([float(v) for v in g.min_adx_14]) if g.min_adx_14 else [float(base.filters.min_adx_14)]
    rank_vals = _dedup(g.rank_by) if g.rank_by else [base.filters.rank_by]
    sl_vals = _dedup([float(v) for v in g.stop_loss_pct]) if g.stop_loss_pct else [float(base.exit.stop_loss_pct)]
    trail_vals = _dedup(g.trailing_ma) if g.trailing_ma else [base.exit.trailing_ma]
    target_vals = _dedup([float(v) for v in g.target_pct]) if g.target_pct else [float(base.exit.target_pct)]
    be_vals = _dedup([float(v) for v in g.move_sl_to_be_at_pct]) if g.move_sl_to_be_at_pct else [float(base.exit.move_sl_to_be_at_pct)]
    pos_vals = _dedup([int(v) for v in g.max_positions]) if g.max_positions else [int(base.portfolio.max_positions)]

    entry_pairs: List[Tuple[str, int]] = []
    for pat in patterns:
        if pat == "52w_high":
            for lb in lookbacks_raw:
                entry_pairs.append((pat, int(lb)))
        else:
            entry_pairs.append((pat, int(base.entry.params.lookback_days)))

    other_axes = [
        sma200_vals,
        vol_vals,
        adx_vals,
        rank_vals,
        sl_vals,
        trail_vals,
        target_vals,
        be_vals,
        pos_vals,
    ]
    per_entry_space = 1
    for ax in other_axes:
        per_entry_space *= len(ax)
    total_space = len(entry_pairs) * per_entry_space

    if total_space == 0:
        raise ValueError("No parameter combinations to test.")

    cap = max(1, min(int(req.max_samples), 500))
    if total_space <= cap:
        combos = [
            _build_combo(base, pat, lb, sma200, vol, adx, rnk, sl, trail, tgt, be, pos)
            for (pat, lb), sma200, vol, adx, rnk, sl, trail, tgt, be, pos in itertools.product(
                entry_pairs,
                sma200_vals,
                vol_vals,
                adx_vals,
                rank_vals,
                sl_vals,
                trail_vals,
                target_vals,
                be_vals,
                pos_vals,
            )
        ]
        return combos, total_space, False

    # Stratified sampling: allocate quota evenly across every (pattern, lookback) bucket
    rng = random.Random(42)
    n_buckets = len(entry_pairs)
    base_quota, rem = divmod(cap, n_buckets)

    def _index_to_other_vals(idx: int) -> Tuple[Any, ...]:
        vals = []
        for ax in reversed(other_axes):
            idx, pos_i = divmod(idx, len(ax))
            vals.append(ax[pos_i])
        return tuple(reversed(vals))

    combos: List[Tuple[Dict[str, Any], BacktestRunRequest]] = []
    for b_idx, (pat, lb) in enumerate(entry_pairs):
        quota = min(per_entry_space, base_quota + (1 if b_idx < rem else 0))
        if quota <= 0:
            continue
        chosen_indices = rng.sample(range(per_entry_space), quota)
        for ci in chosen_indices:
            sma200, vol, adx, rnk, sl, trail, tgt, be, pos = _index_to_other_vals(ci)
            combos.append(_build_combo(base, pat, lb, sma200, vol, adx, rnk, sl, trail, tgt, be, pos))
    return combos, total_space, True


def _combo_label(p: Dict[str, Any]) -> str:
    pat = PATTERN_SHORT.get(p["pattern"], p["pattern"])
    if p["pattern"] == "52w_high" and p.get("lookback_days") is not None:
        pat = f"{LOOKBACK_SHORT.get(p['lookback_days'], str(p['lookback_days']) + 'D')} {pat}"
    parts = [pat]
    if p["stop_loss_pct"] > 0:
        parts.append(f"SL {p['stop_loss_pct']:g}%")
    else:
        parts.append("No SL")
    parts.append(TRAIL_SHORT.get(p["trailing_ma"], p["trailing_ma"]))
    if p["target_pct"] > 0:
        parts.append(f"Tgt {p['target_pct']:g}%")
    if p["move_sl_to_be_at_pct"] > 0:
        parts.append(f"BE@{p['move_sl_to_be_at_pct']:g}%")
    parts.append(f"{p['max_positions']}pos")
    return " · ".join(parts)


def total_optimize_steps(req: AdminOptimizeRequest) -> int:
    combos, _, _ = expand_combinations(req)
    top_n = min(req.validate_top_n, len(combos))
    return len(combos) + (top_n * 2)


def _metric_value(kpis: Dict[str, Any], rank_by: str) -> float:
    raw = kpis.get(rank_by, 0.0)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return -1e9
    if val != val:  # NaN
        return -1e9
    return val


def _validate_split_halves(
    cfg: BacktestRunRequest,
    start: str,
    first_end: str,
    cut: str,
    end: str,
    store: BacktestStore,
) -> Dict[str, Any]:
    halves = []
    for label, s, e in (("h1", start, first_end), ("h2", cut, end)):
        try:
            res = run_backtest(_with_overrides(cfg, {"start_date": s, "end_date": e}), store)
            k = res["kpis"]
            halves.append({
                "key": label,
                "cagr_pct": k["cagr_pct"],
                "alpha_cagr_pct": k["alpha_cagr_pct"],
                "max_drawdown_pct": k["max_drawdown_pct"],
                "total_trades": k["total_trades"],
            })
        except ValueError as exc:
            halves.append({"key": label, "error": str(exc)})

    h1, h2 = halves[0], halves[1]
    if "error" in h1 or "error" in h2:
        return {
            "h1_cagr_pct": h1.get("cagr_pct"),
            "h2_cagr_pct": h2.get("cagr_pct"),
            "h1_alpha_pct": h1.get("alpha_cagr_pct"),
            "h2_alpha_pct": h2.get("alpha_cagr_pct"),
            "status": "warn",
            "label": "Period too short",
        }

    h1_pos = h1["cagr_pct"] > 0.0
    h2_pos = h2["cagr_pct"] > 0.0
    h1_beat = h1["alpha_cagr_pct"] > 0.0
    h2_beat = h2["alpha_cagr_pct"] > 0.0

    if h1_pos and h2_pos and h1_beat and h2_beat:
        st, lbl = "good", "Held up (beat NIFTY both halves)"
    elif h1_pos and h2_pos:
        st, lbl = "ok", "Positive both halves"
    elif h1_pos != h2_pos:
        st, lbl = "warn", "One-half only (overfit risk)"
    else:
        st, lbl = "bad", "Lost in both halves"

    return {
        "h1_cagr_pct": h1["cagr_pct"],
        "h2_cagr_pct": h2["cagr_pct"],
        "h1_alpha_pct": h1["alpha_cagr_pct"],
        "h2_alpha_pct": h2["alpha_cagr_pct"],
        "status": st,
        "label": lbl,
    }


def run_optimization(
    req: AdminOptimizeRequest,
    store: Optional[BacktestStore] = None,
    progress: Progress = _noop,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    store = store or get_store()
    combos, total_space, was_sampled = expand_combinations(req)
    n_combos = len(combos)
    top_n_planned = min(req.validate_top_n, n_combos)
    total_steps = n_combos + (top_n_planned * 2)

    all_rows: List[Dict[str, Any]] = []
    failed_count = 0
    resolved_start = req.base_config.start_date
    resolved_end = req.base_config.end_date

    for idx, (params_summary, cfg) in enumerate(combos, start=1):
        try:
            res = run_backtest(cfg, store)
            k = res["kpis"]
            if idx == 1:
                resolved_start = res["meta"]["start_date"]
                resolved_end = res["meta"]["end_date"]
            total_t = int(k["total_trades"]) + int(k.get("open_trades", 0))
            dd_abs = abs(float(k["max_drawdown_pct"]))
            passes_trades = total_t >= req.min_trades
            passes_dd = (req.max_drawdown_cap_pct <= 0.0) or (dd_abs <= req.max_drawdown_cap_pct)
            all_rows.append({
                "params": params_summary,
                "label": _combo_label(params_summary),
                "qualified": bool(passes_trades and passes_dd),
                "kpis": {
                    "cagr_pct": k["cagr_pct"],
                    "benchmark_cagr_pct": k["benchmark_cagr_pct"],
                    "alpha_cagr_pct": k["alpha_cagr_pct"],
                    "total_return_pct": k["total_return_pct"],
                    "final_equity": k["final_equity"],
                    "initial_capital": k["initial_capital"],
                    "max_drawdown_pct": k["max_drawdown_pct"],
                    "sharpe": k["sharpe"],
                    "calmar": k["calmar"],
                    "total_trades": k["total_trades"],
                    "open_trades": k.get("open_trades", 0),
                    "win_rate_pct": k["win_rate_pct"],
                    "profit_factor": k["profit_factor"],
                    "expectancy_pct": k["expectancy_pct"],
                    "total_costs": k["total_costs"],
                },
                "config": cfg.model_dump(mode="json", by_alias=True),
                "split": None,
            })
        except ValueError:
            failed_count += 1
        progress(idx, total_steps, f"Testing combinations ({idx}/{n_combos})")

    def sort_key(row: Dict[str, Any]) -> Tuple[float, float, float]:
        k = row["kpis"]
        return (
            _metric_value(k, req.rank_by),
            float(k.get("cagr_pct", -1e9)),
            -abs(float(k.get("max_drawdown_pct", 100.0))),
        )

    qualified = [r for r in all_rows if r["qualified"]]
    used_fallback = False
    if qualified:
        ranked = sorted(qualified, key=sort_key, reverse=True)
    else:
        used_fallback = len(all_rows) > 0
        ranked = sorted(all_rows, key=sort_key, reverse=True)

    trimmed = ranked[: req.max_results]
    for rank_i, row in enumerate(trimmed, start=1):
        row["rank"] = rank_i

    # Anti-overfitting split-half validation on Top N
    split_date = None
    val_count = min(req.validate_top_n, len(trimmed))
    if val_count > 0 and resolved_start and resolved_end:
        split_date = split_dates(resolved_start, resolved_end, store.dates)
        i_cut = store.dates.index(split_date)
        first_end = store.dates[max(0, i_cut - 1)]
        done_steps = n_combos
        for vi in range(val_count):
            row = trimmed[vi]
            cfg = BacktestRunRequest.model_validate(row["config"])
            row["split"] = _validate_split_halves(cfg, resolved_start, first_end, split_date, resolved_end, store)
            done_steps += 2
            progress(done_steps, total_steps, f"Checking Top {val_count} for overfitting ({vi + 1}/{val_count})")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {
        "optimizer_version": OPTIMIZER_VERSION,
        "engine_version": ENGINE_VERSION,
        "dataset_version": store.meta.get("dataset_version", "v1"),
        "meta": {
            "tested_count": n_combos,
            "total_space": total_space,
            "sampled": was_sampled,
            "succeeded_count": len(all_rows),
            "qualified_count": len(qualified),
            "filtered_out_count": len(all_rows) - len(qualified),
            "failed_count": failed_count,
            "used_unfiltered_fallback": used_fallback,
            "rank_by": req.rank_by,
            "min_trades": req.min_trades,
            "max_drawdown_cap_pct": req.max_drawdown_cap_pct,
            "validated_top_n": val_count,
            "split_date": split_date,
            "start_date": resolved_start,
            "end_date": resolved_end,
            "universe": req.base_config.universe,
            "elapsed_ms": elapsed_ms,
        },
        "best": trimmed[0] if trimmed else None,
        "rows": trimmed,
    }
