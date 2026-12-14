"""Quick setups (MA crossover, RSI, MACD, inside bar / NR7, volume breakout): rules, data and schema."""
import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError

from app.schemas.backtest import BacktestRunRequest
from app.services import backtest_engine as eng
from app.services.backtest_indicators import macd_1d, quick_live_today, sma_1d


def _ep(**kw):
    return BacktestRunRequest.model_validate({"entry": {"pattern": "ma_crossover", "params": kw}}).entry.params


def _toy(n=320, seed=3):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    h = c * (1 + rng.uniform(0, 0.03, n))
    lo = c * (1 - rng.uniform(0, 0.03, n))
    v = rng.uniform(1e5, 3e5, n)
    v[250] *= 6
    return h, lo, c, v


def test_formulas_match_pandas():
    _, _, c, _ = _toy()
    s = pd.Series(c)
    assert np.allclose(sma_1d(c, 50), s.rolling(50).mean(), equal_nan=True, rtol=1e-5)
    line, sig = macd_1d(c)
    m = s.ewm(span=12, adjust=False).mean() - s.ewm(span=26, adjust=False).mean()
    assert np.isnan(line[34]) and np.isfinite(line[35])
    assert np.allclose(line[35:], m[35:], atol=1e-3)
    assert np.allclose(sig[35:], m.ewm(span=9, adjust=False).mean()[35:], atol=1e-3)


def _arrays(h, lo, c, v):
    s = pd.Series(c)
    A = {"adj_high": h, "adj_low": lo, "adj_close": c, "adj_volume": v,
         "sma_50": sma_1d(c, 50), "sma_200": sma_1d(c, 200), "ema_10": s.ewm(span=10, adjust=False).mean().to_numpy(),
         "ema_21": s.ewm(span=21, adjust=False).mean().to_numpy(),
         "prior_high_20": pd.Series(h).rolling(20).max().shift().to_numpy(),
         "vol_sma_20": pd.Series(v).rolling(20).mean().shift().to_numpy()}
    A["macd_line"], A["macd_signal"] = macd_1d(c)
    return {k: np.asarray(x, dtype=np.float64).reshape(-1, 1) for k, x in A.items()}


def test_rules_match_hand_written_versions():
    h, lo, c, v = _toy()
    A = _arrays(h, lo, c, v)
    n = len(c)

    def mask(pattern, **kw):
        out = np.zeros(n, bool)
        out[10:] = eng.quick_setup_mask(A, pattern, _ep(**kw), 10, n)[:, 0]
        return out

    f, sl = A["ema_10"][:, 0], A["ema_21"][:, 0]
    want = np.zeros(n, bool)
    want[1:] = (f[1:] > sl[1:]) & (f[:-1] <= sl[:-1])
    want[:10] = False
    assert (mask("ma_crossover", fast_ma="ema_10", slow_ma="ema_21") == want).all() and want.sum() > 3

    rng_ = h - lo
    want = np.zeros(n, bool)
    for t in range(10, n):
        want[t] = rng_[t - 1] <= rng_[t - 7:t - 1].min() and c[t] > h[t - 1]
    assert (mask("inside_bar_breakout", range_setup="nr7") == want).all() and want.sum() > 0

    want = np.zeros(n, bool)
    for t in range(10, n):
        want[t] = h[t - 1] <= h[t - 2] and lo[t - 1] >= lo[t - 2] and c[t] > h[t - 1]
    assert (mask("inside_bar_breakout", range_setup="inside_bar") == want).all()

    m = mask("macd_cross", macd_zone="below_zero")
    assert m.sum() > 0 and (A["macd_line"][m, 0] < 0).all()


def test_live_today_values_match_full_history():
    h, lo, c, v = _toy()
    A = _arrays(h, lo, c, v)
    today = quick_live_today(h, lo, c, v)
    for k in ("sma_50", "sma_200", "macd_line", "macd_signal", "prior_high_20", "vol_sma_20"):
        assert today[k] == pytest.approx(float(A[k][-1, 0]), rel=1e-5), k


def test_crossover_needs_fast_shorter_than_slow():
    with pytest.raises(ValidationError):
        _ep(fast_ma="sma_50", slow_ma="ema_21")
    with pytest.raises(ValidationError):
        _ep(fast_ma="ema_50", slow_ma="sma_50")   # same length
    assert _ep(fast_ma="ema_10", slow_ma="sma_200").slow_ma == "sma_200"


def test_vol_breakout_days_snaps_to_stored_highs():
    p = BacktestRunRequest.model_validate({"entry": {"pattern": "volume_breakout", "params": {"vol_breakout_days": 30}}})
    assert p.entry.params.vol_breakout_days == 20


def test_buy_stop_refused_for_quick_setups():
    store = eng.get_store()
    if not store.arrays or "macd_line" not in store.arrays:
        pytest.skip("bundle without the quick-setup arrays")
    req = BacktestRunRequest.model_validate({"entry": {"pattern": "macd_cross", "fill": "buy_stop"}})
    with pytest.raises(ValueError):
        eng.run_backtest(req)
