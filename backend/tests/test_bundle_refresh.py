"""Nightly bundle refresh: trading calendar, bundle checks, the swap, and the app picking up a new bundle."""
import datetime as dt
import json
import os
import sys
import types

import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(BACKEND_DIR, "scripts")
for p in (BACKEND_DIR, SCRIPTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import apply_bundle_update as abu  # noqa: E402
import refresh_bundle as rb  # noqa: E402
from app.services import backtest_engine as eng  # noqa: E402
from app.services import nse_calendar as cal  # noqa: E402

D = dt.date


def _ist(y, m, d, hh, mm=0):
    return dt.datetime(y, m, d, hh, mm, tzinfo=cal.IST)


# ----------------------------------------------------------------------------- calendar
def test_sessions_skip_weekends_and_holidays():
    got = cal.sessions_between(D(2026, 12, 23), D(2026, 12, 29))
    assert got == [D(2026, 12, 24), D(2026, 12, 28), D(2026, 12, 29)]   # 25th holiday, 26-27 weekend
    assert cal.sessions_between(D(2026, 12, 23), D(2026, 12, 29), extra={"2026-12-24"})[0] == D(2026, 12, 28)


def test_last_published_session_waits_for_the_evening():
    assert cal.last_published_session(_ist(2026, 12, 14, 17, 0)) == D(2026, 12, 11)   # Monday before 18:30
    assert cal.last_published_session(_ist(2026, 12, 14, 19, 0)) == D(2026, 12, 14)
    assert cal.last_published_session(_ist(2026, 12, 26, 12, 0)) == D(2026, 12, 24)   # Saturday after Christmas


# ----------------------------------------------------------------------------- bundle checks
T0, N0, NFO = 320, 120, 100


def _write_bundle(d, T=T0, N=N0, nifty_last=20000.0, filled=(), valid_last=NFO, skip=(), bad_shape=()):
    os.makedirs(d, exist_ok=True)
    dates = [(D(2025, 1, 1) + dt.timedelta(days=i)).isoformat() for i in range(T)]
    for name in abu.REQUIRED_ARRAYS:
        if name in skip:
            continue
        shape = (T - 1, N) if name in bad_shape else (T, N)
        arr = np.zeros(shape, dtype=np.uint8 if name == "valid" else np.float32)
        if name == "valid":
            arr[:, :NFO] = 1
            arr[-1, :] = 0
            arr[-1, :valid_last] = 1
        np.save(os.path.join(d, f"{name}.npy"), arr)
    for fn in abu.TL_FILES:
        np.save(os.path.join(d, fn), np.zeros(3, dtype=np.int32))
    meta = {"num_dates": T, "num_securities": N, "n_fo_cols": NFO, "dates": dates, "end_date": dates[-1],
            "nifty50_close": [20000.0] * (T - 1) + [nifty_last], "nifty50_filled_dates": list(filled)}
    with open(os.path.join(d, "meta.json"), "w") as f:
        json.dump(meta, f)
    return meta


def test_good_bundle_passes(tmp_path):
    prev = _write_bundle(tmp_path / "old", T=T0 - 1)
    _write_bundle(tmp_path / "new")
    meta = abu.validate_bundle(str(tmp_path / "new"), prev, expect_end=prev["dates"][-1][:8] and None)
    assert meta["num_dates"] == T0


@pytest.mark.parametrize("kw,msg", [
    ({"skip": ("st_10_3_dir",)}, "missing st_10_3_dir"),
    ({"bad_shape": ("ema_21",)}, "ema_21.npy has shape"),
    ({"filled": ("LAST",)}, "NIFTY 50 close for"),
    ({"nifty_last": 10000.0}, "NIFTY 50 moved"),
    ({"valid_last": 40}, "F&O stocks priced"),
])
def test_bad_bundles_are_refused(tmp_path, kw, msg):
    if kw.get("filled") == ("LAST",):
        kw = {"filled": ((D(2025, 1, 1) + dt.timedelta(days=T0 - 1)).isoformat(),)}
    _write_bundle(tmp_path / "b", **kw)
    with pytest.raises(abu.BundleError, match=msg):
        abu.validate_bundle(str(tmp_path / "b"))


def test_bundle_must_extend_the_live_one(tmp_path):
    live = _write_bundle(tmp_path / "live")
    _write_bundle(tmp_path / "new")
    live_shifted = dict(live, dates=["2024-12-31"] + live["dates"][1:])
    with pytest.raises(abu.BundleError, match="earlier dates differ"):
        abu.validate_bundle(str(tmp_path / "new"), live_shifted)
    with pytest.raises(abu.BundleError, match="expected 2099-01-01"):
        abu.validate_bundle(str(tmp_path / "new"), live, expect_end="2099-01-01")


def test_swap_keeps_previous_files_and_refuses_bad_input(tmp_path):
    live, new = str(tmp_path / "live"), str(tmp_path / "new")
    _write_bundle(live, T=T0 - 1)
    _write_bundle(new)
    assert abu.main(["--incoming", new, "--live", live]) == 0
    assert json.load(open(os.path.join(live, "meta.json")))["num_dates"] == T0
    assert json.load(open(live + ".prev/meta.json"))["num_dates"] == T0 - 1
    assert np.load(live + ".prev/adj_close.npy").shape[0] == T0 - 1
    bad = str(tmp_path / "bad")
    _write_bundle(bad, T=T0 + 1, skip=("atr_14",))
    assert abu.main(["--incoming", bad, "--live", live]) == 2
    assert json.load(open(os.path.join(live, "meta.json")))["num_dates"] == T0   # untouched
    # Rollback puts the previous bundle back
    assert abu.main(["--incoming", live + ".prev", "--live", live, "--rollback"]) == 0
    assert json.load(open(os.path.join(live, "meta.json")))["num_dates"] == T0 - 1


# ----------------------------------------------------------------------------- app reload
def test_app_reloads_when_meta_changes(tmp_path, monkeypatch):
    real = eng.get_store()
    d = tmp_path / "bundle"
    d.mkdir()
    for fn in os.listdir(real.bundle_dir):
        if fn.endswith(".npy"):
            os.symlink(os.path.join(real.bundle_dir, fn), d / fn)
    meta = dict(real.meta)
    with open(d / "meta.json", "w") as f:
        json.dump(meta, f)
    st = eng.BacktestStore(str(d))
    st.ensure_loaded()
    monkeypatch.setattr(eng, "_STORE", st)
    monkeypatch.setattr(eng, "_last_reload_check", float("-inf"))
    assert eng.get_store() is st                       # nothing changed

    meta["refreshed_at_utc"] = "new"
    with open(d / ".meta.tmp", "w") as f:
        json.dump(meta, f)
    os.replace(d / ".meta.tmp", d / "meta.json")
    os.utime(d / "meta.json", ns=(st.meta_mtime_ns + 10**9, st.meta_mtime_ns + 10**9))
    assert eng.get_store() is st                       # checked at most every 30 s
    monkeypatch.setattr(eng, "_last_reload_check", float("-inf"))
    fresh = eng.get_store()
    assert fresh is not st and fresh.meta["refreshed_at_utc"] == "new"

    # A broken update keeps the working bundle
    with open(d / "meta.json", "w") as f:
        f.write("{not json")
    monkeypatch.setattr(eng, "_last_reload_check", float("-inf"))
    assert eng.get_store() is fresh


# ----------------------------------------------------------------------------- refresh flow
def _fake_upstream(monkeypatch, available):
    calls = []

    def download_one_day(d, session):
        calls.append(d)
        return d, ("downloaded" if d in available else "holiday")

    mod = types.SimpleNamespace(download_one_day=download_one_day)
    monkeypatch.setitem(sys.modules, "build_nse_survivorship_free", mod)
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(Session=lambda: None))
    return calls


def test_missing_day_is_a_holiday_only_once_a_later_day_exists(monkeypatch):
    known = set()
    _fake_upstream(monkeypatch, {D(2027, 1, 27)})
    got = rb.download_sessions([D(2027, 1, 26), D(2027, 1, 27)], known)
    assert got == [D(2027, 1, 27)] and known == {"2027-01-26"}
    known = set()
    _fake_upstream(monkeypatch, set())
    assert rb.download_sessions([D(2027, 1, 26)], known) == [] and known == set()


def test_refresh_run_paths(tmp_path, monkeypatch):
    live = tmp_path / "live"
    _write_bundle(str(live), T=T0)
    live_meta = json.load(open(live / "meta.json"))
    last = D.fromisoformat(live_meta["end_date"])
    monkeypatch.setattr(rb, "LIVE_DIR", str(live))
    monkeypatch.setattr(rb, "STAGING_DIR", str(tmp_path / "staging"))
    steps = []
    monkeypatch.setattr(rb, "rebuild_parquet", lambda: steps.append("parquet"))
    monkeypatch.setattr(rb, "build_staging", lambda: (steps.append("build"),
                                                       _write_bundle(str(tmp_path / "staging"), T=T0 + 1)))

    # Already current: nothing runs
    now = dt.datetime.combine(last, dt.time(12, 0), tzinfo=cal.IST)
    assert rb.run(now_ist=now) == rb.EXIT_OK and steps == []

    nxt = cal.sessions_between(last, last + dt.timedelta(days=7))[0]
    now = dt.datetime.combine(nxt, dt.time(20, 0), tzinfo=cal.IST)
    # Not published yet
    _fake_upstream(monkeypatch, set())
    assert rb.run(now_ist=now) == rb.EXIT_NOT_YET and steps == []
    # Published: rebuild, check, swap
    _fake_upstream(monkeypatch, {nxt})
    monkeypatch.setattr(rb, "validate_bundle", lambda d, prev, expect: abu.validate_bundle(d, prev, None))
    assert rb.run(now_ist=now) == rb.EXIT_OK
    assert steps == ["parquet", "build"]
    new_meta = json.load(open(live / "meta.json"))
    assert new_meta["num_dates"] == T0 + 1 and "refreshed_at_utc" in new_meta
    assert not (tmp_path / "staging").exists()
