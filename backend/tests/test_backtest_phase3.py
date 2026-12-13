"""
Phase 3 tests: "Is it luck?" checks, the background job queue, saved strategies and share links.

Database tests use a throwaway SQLite file, never backend/data/alphaquant.db.
Run from backend/:   python3 -m pytest tests/test_backtest_phase3.py -q
"""
import bisect
import datetime
import json
import os
import sys
import time
from datetime import timedelta

import numpy as np
import pytest

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.api import backtest as bt_api  # noqa: E402
from app.api.deps import get_current_user  # noqa: E402
from app.core.database import Base, get_db  # noqa: E402
from app.models.entities import BacktestJob, User  # noqa: E402
from app.schemas.backtest import BacktestRunRequest  # noqa: E402
from app.services import backtest_engine as eng  # noqa: E402
from app.services import backtest_jobs as jobs  # noqa: E402
from app.services import backtest_robustness as rob  # noqa: E402


@pytest.fixture(scope="module")
def presets():
    return {p.id: p.config for p in eng.get_presets()}


@pytest.fixture(scope="module")
def store():
    return eng.get_store()


def _short(cfg: BacktestRunRequest, start="2022-01-03", end="2023-12-29") -> BacktestRunRequest:
    """A two-year window keeps the slower checks quick."""
    return rob._with(cfg, start_date=start, end_date=end)


# ---------------------------------------------------------------- random-entry baseline (engine)

def test_random_entries_keep_the_signal_count(presets, store):
    for pid in ("52w_high_momentum", "trendline_breakout", "hps_alpha_momentum"):
        cfg = _short(presets[pid])
        real = eng.run_backtest(cfg, store)
        rnd = eng.run_backtest(cfg, store, random_seed=7)
        assert rnd["funnel"]["signals"] == real["funnel"]["signals"], pid
        assert rnd["trades"], pid


def test_random_entries_come_from_stocks_passing_the_filters(presets, store):
    cfg = _short(presets["hps_alpha_momentum"])
    res = eng.run_backtest(cfg, store, random_seed=3)
    s_idx = store.dates.index(res["meta"]["start_date"])
    e_idx = store.dates.index(res["meta"]["end_date"])
    arr = {k: np.asarray(v) for k, v in store.arrays.items()}
    elig = eng._eligibility(arr, slice(s_idx, e_idx + 1), cfg.filters)
    col = {k: i for i, k in enumerate(store.security_keys)}
    assert res["trades"], "random run made no trades"
    for t in res["trades"]:
        r = store.dates.index(t["signal_date"]) - s_idx
        assert elig[r, col[t["security_key"]]], t


def test_random_entries_are_seeded(presets, store):
    cfg = _short(presets["52w_high_momentum"])
    a = eng.run_backtest(cfg, store, random_seed=11)
    b = eng.run_backtest(cfg, store, random_seed=11)
    c = eng.run_backtest(cfg, store, random_seed=12)
    assert a["kpis"] == b["kpis"]
    assert [t["security_key"] for t in a["trades"]] != [t["security_key"] for t in c["trades"]]
    assert a["meta"]["random_seed"] == 11


def test_random_entries_with_buy_stop_fill_at_the_open(presets, store):
    cfg = _short(rob._with(presets["52w_high_momentum"], **{"entry.fill": "buy_stop"}))
    res = eng.run_backtest(cfg, store, random_seed=5)
    slip = cfg.portfolio.slippage_pct / 100.0
    col = {k: i for i, k in enumerate(store.security_keys)}
    opn = np.asarray(store.arrays["adj_open"])
    assert res["trades"]
    for t in res["trades"][:50]:
        o = float(opn[store.dates.index(t["entry_date"]), col[t["security_key"]]])
        assert t["entry_price"] == pytest.approx(o * (1 + slip), abs=0.02)


def test_random_mode_does_not_change_a_normal_run(presets, store):
    cfg = presets["52w_high_momentum"]
    before = eng.run_backtest(cfg, store)["kpis"]
    eng.run_backtest(cfg, store, random_seed=1)
    assert eng.run_backtest(cfg, store)["kpis"] == before


# ---------------------------------------------------------------- robustness checks

def test_split_halves_are_contiguous_ordinary_runs(presets, store):
    cfg = presets["hps_alpha_momentum"]
    base = eng.run_backtest(cfg, store)
    split = rob.split_test(cfg, base, store)
    a, b = split["halves"]
    assert a["start_date"] == base["meta"]["start_date"] and b["end_date"] == base["meta"]["end_date"]
    assert store.dates.index(b["start_date"]) == store.dates.index(a["end_date"]) + 1
    direct = eng.run_backtest(rob._with(cfg, start_date=b["start_date"], end_date=b["end_date"]), store)["kpis"]
    assert b["cagr_pct"] == direct["cagr_pct"] and b["total_trades"] == direct["total_trades"]


@pytest.mark.parametrize("c1,a1,c2,a2,level,phrase", [
    (5, 2, 4, 1, "good", "both halves"),
    (5, 2, -1, -3, "bad", "first half and lost"),
    (-2, -9, 3, -1, "bad", "second half and lost"),
    (-2, -9, -1, -3, "bad", "Lost money in both"),
    (5, -2, 4, 1, "warn", "only in the second half"),
    (5, -2, 4, -1, "warn", "trailed NIFTY 50 in both"),
])
def test_split_verdict_follows_the_numbers(c1, a1, c2, a2, level, phrase):
    halves = [{"label": "First half", "cagr_pct": c1, "alpha_cagr_pct": a1},
              {"label": "Second half", "cagr_pct": c2, "alpha_cagr_pct": a2}]
    v = rob.split_verdict(halves)
    assert v["level"] == level and phrase in v["text"]
    assert rob.split_verdict(halves[:1] + [{"label": "Second half", "error": "short"}])["level"] == "warn"


def test_grid_cells_match_direct_runs(presets, store):
    cfg = _short(presets["52w_high_momentum"])
    grid = rob.settings_grid(cfg, store)
    assert len(grid["cells"]) == len(grid["stops"]) * len(grid["trails"])
    cell = next(c for c in grid["cells"] if c["stop_loss_pct"] == 12.0 and c["trailing_ma"] == "ema_50")
    direct = eng.run_backtest(rob._with(cfg, **{"exit.stop_loss_pct": 12.0, "exit.trailing_ma": "ema_50"}), store)
    assert cell["cagr_pct"] == direct["kpis"]["cagr_pct"]
    cur = grid["current"]
    assert any(c["stop_loss_pct"] == cur["stop_loss_pct"] and c["trailing_ma"] == cur["trailing_ma"]
               for c in grid["cells"])


def test_grid_axes_include_off_grid_settings(presets):
    cfg = rob._with(presets["52w_high_momentum"], **{"exit.stop_loss_pct": 7.5, "exit.trailing_ma": "trailing_pct"})
    stops, trails = rob.grid_axes(cfg)
    assert 7.5 in stops and stops == sorted(stops)
    assert "trailing_pct" in trails


def test_random_baseline_summary_is_consistent(presets, store):
    cfg = _short(presets["52w_high_momentum"])
    base = eng.run_backtest(cfg, store)
    r = rob.random_baseline(cfg, base, store, runs=12)
    vals = np.array(r["cagr_pcts"])
    assert len(vals) == 12
    assert r["beat_pct"] == pytest.approx((vals < base["kpis"]["cagr_pct"]).mean() * 100, abs=0.1)
    assert r["p5_cagr_pct"] <= r["median_cagr_pct"] <= r["p95_cagr_pct"]
    assert r["cagr_pcts"] == rob.random_baseline(cfg, base, store, runs=12)["cagr_pcts"]


def test_rolling_alpha_matches_the_equity_curve(presets, store):
    base = eng.run_backtest(presets["52w_high_momentum"], store)
    roll = rob.rolling_alpha(base)
    curve = base["equity_curve"]
    dates = [p["date"] for p in curve]
    for p in roll["points"][::40] + roll["points"][-1:]:
        i = dates.index(p["date"])
        ago = (datetime.date.fromisoformat(p["date"]) - timedelta(days=365)).isoformat()
        j = bisect.bisect_left(dates, ago)
        acct = (curve[i]["equity"] / curve[j]["equity"] - 1) * 100
        nifty = (curve[i]["benchmark"] / curve[j]["benchmark"] - 1) * 100
        assert p["alpha_pct"] == pytest.approx(acct - nifty, abs=0.01)
    assert roll["points"][0]["date"] >= (datetime.date.fromisoformat(dates[0]) + timedelta(days=365)).isoformat()
    assert roll["points"][-1]["date"] == dates[-1]


def test_report_has_four_plain_verdicts(presets, store):
    rep = rob.robustness_report(_short(presets["hps_alpha_momentum"]), store, runs=5)
    assert [v["check"] for v in rep["verdicts"]] == ["Both halves", "Nearby settings", "Random picks", "Rolling 1-year"]
    for v in rep["verdicts"]:
        assert v["level"] in ("good", "warn", "bad")
        assert v["text"] and "_" not in v["text"]
    json.dumps(rep)  # serialisable for the jobs table


# ---------------------------------------------------------------- API: jobs, strategies, shares

@pytest.fixture()
def api(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    db = Session()
    users = {}
    for name in ("asha", "ravi"):
        u = User(username=name, hashed_password="x", role="admin", status="APPROVED", is_active=True)
        db.add(u)
        db.commit()
        db.refresh(u)
        users[name] = u.id
    db.close()

    who = {"name": "asha"}

    def _db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    def _user():
        s = Session()
        try:
            return s.get(User, users[who["name"]])
        finally:
            s.close()

    app = FastAPI()
    app.include_router(bt_api.router, prefix="/api/v1/backtest")
    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    monkeypatch.setattr(jobs, "SessionLocal", Session)
    monkeypatch.setattr(jobs, "RANDOM_RUNS", 3)
    client = TestClient(app)
    client.who = who
    client.Session = Session
    return client


def _cfg_json(cfg: BacktestRunRequest) -> dict:
    return cfg.model_dump(mode="json", by_alias=True)


def test_strategies_save_list_rename_delete(api, presets):
    cfg = _cfg_json(presets["52w_high_momentum"])
    r = api.post("/api/v1/backtest/strategies", json={"name": "Breakouts", "config": cfg})
    assert r.status_code == 201
    sid = r.json()["id"]
    # Saving the same name again overwrites instead of duplicating
    cfg2 = _cfg_json(rob._with(presets["52w_high_momentum"], **{"exit.stop_loss_pct": 6.0}))
    assert api.post("/api/v1/backtest/strategies", json={"name": "Breakouts", "config": cfg2}).json()["id"] == sid
    listed = api.get("/api/v1/backtest/strategies").json()
    assert len(listed) == 1 and listed[0]["config"]["exit"]["stop_loss_pct"] == 6.0
    assert BacktestRunRequest.model_validate(listed[0]["config"])  # loads back into a valid config

    api.post("/api/v1/backtest/strategies", json={"name": "Other", "config": cfg})
    assert api.patch(f"/api/v1/backtest/strategies/{sid}", json={"name": "Other"}).status_code == 409
    assert api.patch(f"/api/v1/backtest/strategies/{sid}", json={"name": "Renamed"}).json()["name"] == "Renamed"

    api.who["name"] = "ravi"  # another user sees none of it and can't touch it
    assert api.get("/api/v1/backtest/strategies").json() == []
    assert api.delete(f"/api/v1/backtest/strategies/{sid}").status_code == 404
    api.who["name"] = "asha"
    assert api.delete(f"/api/v1/backtest/strategies/{sid}").status_code == 204
    assert [s["name"] for s in api.get("/api/v1/backtest/strategies").json()] == ["Other"]


def test_strategy_rejects_invalid_config(api):
    r = api.post("/api/v1/backtest/strategies", json={"name": "Bad", "config": {"exit": {"stop_loss_pct": 99}}})
    assert r.status_code == 422


def test_share_link_freezes_the_result(api, presets, monkeypatch):
    cfg = presets["hps_alpha_momentum"]
    r = api.post("/api/v1/backtest/share", json={"config": _cfg_json(cfg), "title": "HPS test"})
    assert r.status_code == 201
    share = r.json()
    assert share["path"] == f"/?bt_share={share['share_id']}" and len(share["share_id"]) >= 16
    # Same config shared again by the same person: same link
    assert api.post("/api/v1/backtest/share", json={"config": _cfg_json(cfg)}).json()["share_id"] == share["share_id"]

    direct = eng.run_backtest(cfg)
    api.who["name"] = "ravi"  # anyone signed in with the link can open it
    opened = api.get(f"/api/v1/backtest/share/{share['share_id']}").json()
    assert opened["result"]["kpis"] == direct["kpis"]
    assert opened["share"]["is_current"] is True and opened["share"]["is_owner"] is False
    assert api.delete(f"/api/v1/backtest/share/{share['share_id']}").status_code == 404  # not the owner

    # After an engine upgrade the link still shows the numbers it was shared with
    monkeypatch.setattr(bt_api, "ENGINE_VERSION", "9999.01-test")
    again = api.get(f"/api/v1/backtest/share/{share['share_id']}").json()
    assert again["result"]["kpis"] == direct["kpis"]
    assert again["share"]["is_current"] is False and again["share"]["engine_version"] == eng.ENGINE_VERSION

    api.who["name"] = "asha"
    assert [s["share_id"] for s in api.get("/api/v1/backtest/shares").json()] == [share["share_id"]]
    assert api.delete(f"/api/v1/backtest/share/{share['share_id']}").status_code == 204
    assert api.get(f"/api/v1/backtest/share/{share['share_id']}").status_code == 404


def _wait(api, job_id, secs=120):
    t0 = time.time()
    while time.time() - t0 < secs:
        st = api.get(f"/api/v1/backtest/jobs/{job_id}").json()
        if st["status"] in ("done", "failed"):
            return st
        time.sleep(0.3)
    raise AssertionError("job did not finish")


def test_robustness_job_runs_in_background_and_is_reused(api, presets):
    cfg = _cfg_json(_short(presets["52w_high_momentum"], "2023-01-02", "2024-12-31"))
    first = api.post("/api/v1/backtest/robustness", json=cfg).json()
    assert first["status"] in ("queued", "running", "done")
    assert first["total"] == 1 + 2 + 30 + 3
    # The same request while it runs returns the same job instead of starting another
    assert api.post("/api/v1/backtest/robustness", json=cfg).json()["job_id"] == first["job_id"]
    done = _wait(api, first["job_id"])
    assert done["status"] == "done", done
    assert done["progress"] == done["total"]
    assert len(done["result"]["verdicts"]) == 4 and done["result"]["random"]["runs"] == 3

    # A finished check is reused, even by another user, without re-running
    api.who["name"] = "ravi"
    again = api.post("/api/v1/backtest/robustness", json=cfg).json()
    assert again["status"] == "done" and again["job_id"] != first["job_id"]
    assert again["result"] == done["result"]
    assert api.get(f"/api/v1/backtest/jobs/{first['job_id']}").status_code == 404  # not ravi's job


def test_one_running_check_per_user(api, presets):
    s = api.Session()
    from datetime import datetime
    now = datetime.utcnow()
    s.add(BacktestJob(id="busy", user_id=1, kind="robustness", config={}, config_hash="other",
                      status="running", created_at=now, updated_at=now))
    s.commit()
    s.close()
    r = api.post("/api/v1/backtest/robustness", json=_cfg_json(presets["52w_high_momentum"]))
    assert r.status_code == 409


def test_a_job_whose_worker_died_is_marked_failed(api):
    s = api.Session()
    from datetime import datetime
    old = datetime.utcnow() - timedelta(minutes=10)
    s.add(BacktestJob(id="dead", user_id=1, kind="robustness", config={}, config_hash="h",
                      status="running", created_at=old, updated_at=old))
    s.commit()
    s.close()
    st = api.get("/api/v1/backtest/jobs/dead").json()
    assert st["status"] == "failed" and "restarted" in st["error"]
