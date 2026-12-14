import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_current_user, require_admin
from app.core.database import SessionLocal
from app.models.entities import User
from app.schemas.backtest import AdminOptimizeRequest, BacktestRunRequest, OptimizeGridConfig
from app.services import backtest_jobs
from app.services.backtest_optimizer import (
    MAX_OPTIMIZE_COMBOS,
    expand_combinations,
    run_optimization,
)


def test_expand_combinations_skips_redundant_lookbacks_for_non_breakout():
    req = AdminOptimizeRequest(
        base_config=BacktestRunRequest(),
        grid=OptimizeGridConfig(
            patterns=["52w_high", "trendline_breakout", "hps_alpha"],
            lookback_days=[63, 252, 0],
            stop_loss_pct=[7.0, 10.0],
        ),
    )
    combos, total_space, was_sampled = expand_combinations(req)
    # 52w_high has 3 lookbacks + trendline (1) + hps_alpha (1) = 5 entry pairs * 2 SLs = 10
    assert len(combos) == 10
    assert total_space == 10
    assert was_sampled is False
    non_52w = [p for p, _ in combos if p["pattern"] != "52w_high"]
    assert all(p["lookback_days"] is None for p in non_52w)


def test_expand_combinations_stratified_smart_samples_large_grid():
    req = AdminOptimizeRequest(
        base_config=BacktestRunRequest(),
        grid=OptimizeGridConfig(
            patterns=["52w_high", "trendline_breakout", "hps_alpha"],
            lookback_days=[20, 50, 63, 126, 252, 0],
            above_sma200=[True, False],
            min_vol_ratio_20d=[1.0, 1.2, 1.5, 2.0],
            stop_loss_pct=[5.0, 7.0, 8.0, 10.0, 12.0],
            trailing_ma=["ema_10", "ema_21", "ema_50", "ema_63"],
        ),
        max_samples=250,
    )
    combos, total_space, was_sampled = expand_combinations(req)
    assert total_space == 1280
    assert was_sampled is True
    assert len(combos) == MAX_OPTIMIZE_COMBOS
    # Every selected pattern is represented via stratified sampling
    patterns_seen = {p["pattern"] for p, _ in combos}
    assert patterns_seen == {"52w_high", "trendline_breakout", "hps_alpha"}


def test_run_optimization_ranks_and_validates_split_halves():
    req = AdminOptimizeRequest(
        base_config=BacktestRunRequest(
            universe="NIFTY_FO_PIT",
            start_date="2020-06-01",
            end_date="2026-12-11",
        ),
        grid=OptimizeGridConfig(
            patterns=["52w_high"],
            lookback_days=[252],
            stop_loss_pct=[7.0, 10.0],
            trailing_ma=["ema_21", "ema_63"],
        ),
        rank_by="cagr_pct",
        min_trades=5,
        validate_top_n=2,
    )
    seen_progress = []
    report = run_optimization(req, progress=lambda d, t, s: seen_progress.append((d, t, s)))
    assert report["meta"]["tested_count"] == 4
    assert report["meta"]["validated_top_n"] == 2
    assert len(report["rows"]) == 4
    # Sorted descending by cagr_pct
    cagrs = [r["kpis"]["cagr_pct"] for r in report["rows"]]
    assert cagrs == sorted(cagrs, reverse=True)
    # Top 2 have split-half validation, rows 3-4 do not
    assert report["rows"][0]["split"] is not None
    assert report["rows"][0]["split"]["status"] in {"good", "ok", "warn", "bad"}
    assert report["rows"][1]["split"] is not None
    assert report["rows"][2]["split"] is None
    assert seen_progress


def test_admin_optimize_endpoint_blocks_non_admin():
    from main import app

    viewer = User(id=999991, username="viewer_test", role="viewer", status="APPROVED", backtest_access_status="APPROVED")
    app.dependency_overrides[get_current_user] = lambda: viewer
    try:
        client = TestClient(app)
        res = client.post("/api/v1/backtest/admin/optimize", json={})
        assert res.status_code == 403
        presets_res = client.get("/api/v1/backtest/presets")
        assert presets_res.status_code == 200
        assert presets_res.json()["is_admin"] is False
    finally:
        app.dependency_overrides.clear()


def test_admin_optimize_job_lifecycle():
    db = SessionLocal()
    try:
        req = AdminOptimizeRequest(
            base_config=BacktestRunRequest(start_date="2022-01-01", end_date="2026-12-11"),
            grid=OptimizeGridConfig(
                patterns=["52w_high"],
                lookback_days=[252],
                stop_loss_pct=[8.0, 12.0],
                trailing_ma=["ema_21"],
            ),
            validate_top_n=1,
            min_trades=0,
        )
        job = backtest_jobs.submit_optimize(
            db,
            user_id=999992,
            req=req,
            start=lambda jid: backtest_jobs.run_job(jid, session_factory=SessionLocal),
        )
        db.refresh(job)
        payload = backtest_jobs.job_payload(job)
        assert payload["kind"] == "optimize"
        assert payload["status"] == "done"
        assert payload["result"]["meta"]["tested_count"] == 2
        assert payload["result"]["best"]["split"] is not None
    finally:
        # Clean up synthetic test job row
        from app.models.entities import BacktestJob
        db.query(BacktestJob).filter(BacktestJob.user_id == 999992).delete()
        db.commit()
        db.close()
