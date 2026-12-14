"""
FastAPI Router for AlphaQuant Survivorship-Bias-Free Pattern Backtester.

Endpoints:
  - GET  /api/v1/backtest/presets
  - POST /api/v1/backtest/run
  - POST /api/v1/backtest/rotation/run         Momentum Rotation (monthly top-N by weighted momentum)
  - GET  /api/v1/backtest/trade-chart
  - POST /api/v1/backtest/robustness           queue an "Is it luck?" check
  - GET  /api/v1/backtest/jobs/{job_id}        poll it (state lives in SQLite: either worker can answer)
  - GET/POST/PATCH/DELETE /api/v1/backtest/strategies[/{id}]   saved settings, per user
  - POST /api/v1/backtest/share, GET /api/v1/backtest/share/{id}, GET /api/v1/backtest/shares,
    DELETE /api/v1/backtest/share/{id}         frozen results behind a link

EC2 909 MB RAM Protections:
  - asyncio.Semaphore(1) + ThreadPoolExecutor(max_workers=1) so uvicorn event loop never blocks
    and concurrent requests never stack transient NumPy allocations.
  - Gzipped-bytes LRU cache (maxsize=20, ~500 KB max RAM) for sub-5ms preset/repeat responses.
  - Stateless /trade-chart endpoint slices mmapped .npy columns directly (<0.1 MB RAM, <2 ms).
"""

import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import gzip
import json
from typing import Dict, List, Optional

import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_admin, require_backtest_access
from app.core.database import get_db
from app.models.entities import BacktestShare, BacktestStrategy, User
from app.schemas.schemas import BacktestAccessRequestCreate
from app.schemas.backtest import (
    AdminOptimizeRequest,
    BacktestPresetsResponse,
    BacktestRunRequest,
    JobStatusResponse,
    RotationRunRequest,
    ShareOut,
    ShareRequest,
    SharedResultResponse,
    StrategyOut,
    StrategySaveRequest,
    StrategyUpdateRequest,
)
from app.services import backtest_jobs, backtest_signals
from app.services.backtest_rotation import rotation_config_hash, run_rotation
from app.services.backtest_engine import (
    ENGINE_VERSION,
    compute_config_hash,
    get_presets_payload,
    get_store,
    get_trade_chart,
    run_backtest,
)

router = APIRouter()

_RUN_SEMAPHORE = asyncio.Semaphore(1)
_RUN_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bt_engine")
_GZIP_CACHE: "OrderedDict[str, bytes]" = OrderedDict()
_GZIP_CACHE_MAX = 20


def _cache_get(key: str) -> Optional[bytes]:
    val = _GZIP_CACHE.get(key)
    if val is not None:
        _GZIP_CACHE.move_to_end(key)
    return val


def _cache_set(key: str, gz_bytes: bytes) -> None:
    _GZIP_CACHE[key] = gz_bytes
    _GZIP_CACHE.move_to_end(key)
    while len(_GZIP_CACHE) > _GZIP_CACHE_MAX:
        _GZIP_CACHE.popitem(last=False)


@router.get("/access-status")
def get_backtest_access_status(current_user: User = Depends(get_current_user)):
    """Returns whether the current user has Backtesting Tool access or a pending request."""
    is_admin = current_user.role == "admin"
    st = "APPROVED" if is_admin else (getattr(current_user, "backtest_access_status", "NONE") or "NONE").upper()
    req_at = getattr(current_user, "backtest_requested_at", None)
    return {
        "has_access": is_admin or st == "APPROVED",
        "status": st,
        "is_admin": is_admin,
        "requested_at": req_at.isoformat() + "Z" if req_at else None,
        "note": getattr(current_user, "backtest_request_note", None),
    }


@router.post("/access-request")
def submit_backtest_access_request(
    body: BacktestAccessRequestCreate = BacktestAccessRequestCreate(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Submits a user request for Backtesting Tool access (reviewed by Admin)."""
    if current_user.role == "admin":
        return {"has_access": True, "status": "APPROVED", "message": "Admin already has full access."}
    user = db.query(User).filter(User.id == current_user.id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    cur_st = (getattr(user, "backtest_access_status", "NONE") or "NONE").upper()
    if cur_st == "APPROVED":
        return {"has_access": True, "status": "APPROVED", "message": "Backtesting access is already approved."}
    user.backtest_access_status = "PENDING"
    user.backtest_requested_at = datetime.utcnow()
    if body and body.note is not None:
        user.backtest_request_note = body.note.strip()[:400] or None
    db.commit()
    db.refresh(user)
    return {
        "has_access": False,
        "status": "PENDING",
        "requested_at": user.backtest_requested_at.isoformat() + "Z",
        "note": user.backtest_request_note,
        "message": "Your request for Backtesting Tool access has been submitted for admin approval.",
    }


@router.get("/data-status")
def get_data_status(current_user: User = Depends(require_backtest_access)):
    """How current the stored price history is, and whether live signals can use it."""
    try:
        store = get_store()
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
    align = backtest_signals.bundle_alignment(store)
    return {
        "bundle_last_date": store.meta.get("end_date"),
        "refreshed_at_utc": store.meta.get("refreshed_at_utc") or store.meta.get("built_at_utc"),
        "live_session_date": align["live_session_date"],
        "mode": align["mode"],
        "is_stale": align["mode"] == "stale",
    }


@router.get("/presets", response_model=BacktestPresetsResponse)
def list_backtest_presets(current_user: User = Depends(require_backtest_access)):
    """Returns dataset metadata and curated 1-click 'What If' strategy presets."""
    payload = get_presets_payload()
    return {**payload, "is_admin": current_user.role == "admin"}


async def _result_gz(payload, runner=run_backtest, hasher=compute_config_hash) -> bytes:
    """Gzipped result JSON for a config: from the LRU cache, else one run behind the single slot."""
    try:
        store = get_store()
    except FileNotFoundError as e:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))

    cfg_hash = hasher(payload, store.meta.get("dataset_version", "v1"))
    cached_gz = _cache_get(cfg_hash)
    if cached_gz is not None:
        return cached_gz

    try:
        await asyncio.wait_for(_RUN_SEMAPHORE.acquire(), timeout=5.0)
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Backtest engine is busy with another simulation. Please retry in a moment.",
        )

    try:
        # Re-check cache after acquiring semaphore in case identical request just completed
        cached_gz = _cache_get(cfg_hash)
        if cached_gz is not None:
            return cached_gz
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(_RUN_EXECUTOR, runner, payload)
        raw_json = json.dumps(result, separators=(",", ":")).encode("utf-8")
        gz_bytes = gzip.compress(raw_json, compresslevel=5)
        _cache_set(cfg_hash, gz_bytes)
        return gz_bytes
    except ValueError as e:
        # User-correctable config problems (e.g. test period ends before indicators warm up)
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Backtest execution failed: {e}")
    finally:
        _RUN_SEMAPHORE.release()


@router.post("/run")
async def execute_backtest(
    payload: BacktestRunRequest,
    current_user: User = Depends(require_backtest_access),
):
    """
    Runs a survivorship-bias-free Point-in-Time Nifty F&O backtest over 2020-2026.
    Returns gzipped JSON directly from cache or executes in a bounded single-thread executor.
    """
    gz_bytes = await _result_gz(payload)
    return Response(content=gz_bytes, media_type="application/json", headers={"Content-Encoding": "gzip"})


@router.post("/rotation/run")
async def execute_rotation(
    payload: RotationRunRequest,
    current_user: User = Depends(require_backtest_access),
):
    """Momentum Rotation backtest (monthly top-N by weighted momentum), point in time, same queue and cache."""
    gz_bytes = await _result_gz(payload, runner=run_rotation, hasher=lambda p, ds: "rot:" + rotation_config_hash(p, ds))
    return Response(content=gz_bytes, media_type="application/json", headers={"Content-Encoding": "gzip"})


@router.get("/trade-chart")
def fetch_trade_chart(
    security_key: str = Query(..., description="Unique security_key from trade log"),
    entry_date: str = Query(..., description="Trade entry date YYYY-MM-DD"),
    exit_date: str = Query(..., description="Trade exit date YYYY-MM-DD"),
    pad_before: int = Query(90, ge=10, le=300),
    pad_after: int = Query(30, ge=5, le=150),
    overlay_ma: str = Query("ema_21", description="Overlay MA: ema_10, ema_21, ema_50, ema_63"),
    current_user: User = Depends(require_backtest_access),
):
    """Stateless O(1) candlestick + MA slice from mmapped bundle for Trade Replay Modal."""
    try:
        return get_trade_chart(
            security_key=security_key,
            entry_date=entry_date,
            exit_date=exit_date,
            pad_before=pad_before,
            pad_after=pad_after,
            overlay_ma=overlay_ma,
        )
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e))


# ---------------------------------------------------------------- "Is it luck?" robustness jobs

@router.post("/robustness", response_model=JobStatusResponse)
def queue_robustness(
    payload: BacktestRunRequest,
    current_user: User = Depends(require_backtest_access),
    db: Session = Depends(get_db),
):
    """Queues the robustness check (split halves, nearby settings, random picks, rolling alpha)."""
    try:
        job = backtest_jobs.submit_robustness(db, current_user.id, payload)
    except backtest_jobs.JobRejected as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return backtest_jobs.job_payload(job)


@router.post("/admin/optimize", response_model=JobStatusResponse)
def queue_admin_optimize(
    payload: AdminOptimizeRequest,
    admin_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin-only: queue a permutation/combination parameter sweep with Top-N split-half validation."""
    try:
        job = backtest_jobs.submit_optimize(db, admin_user.id, payload)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except backtest_jobs.JobRejected as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return backtest_jobs.job_payload(job)


@router.get("/jobs/{job_id}", response_model=JobStatusResponse)
def get_robustness_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    job = backtest_jobs.get_job(db, job_id, current_user.id)
    if job is None:
        raise HTTPException(status_code=404, detail="No such check.")
    return backtest_jobs.job_payload(job)


# ---------------------------------------------------------------- saved strategies

MAX_STRATEGIES_PER_USER = 50


def _iso(dt):
    return dt.isoformat() + "Z" if dt else None


def _strategy_out(row: BacktestStrategy) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "config": row.config,
        "alert_enabled": bool(getattr(row, "alert_enabled", False)),
        "alert_telegram": bool(getattr(row, "alert_telegram", True)),
        "alert_email": bool(getattr(row, "alert_email", True)),
        "last_alert_date": getattr(row, "last_alert_date", None),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _own_strategy(db: Session, user: User, strategy_id: int) -> BacktestStrategy:
    row = db.query(BacktestStrategy).filter(BacktestStrategy.id == strategy_id,
                                            BacktestStrategy.user_id == user.id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="No such saved strategy.")
    return row


@router.get("/strategies", response_model=List[StrategyOut])
def list_strategies(current_user: User = Depends(require_backtest_access), db: Session = Depends(get_db)):
    backtest_signals.ensure_strategy_alert_columns(db)
    rows = (db.query(BacktestStrategy).filter(BacktestStrategy.user_id == current_user.id)
            .order_by(BacktestStrategy.updated_at.desc()).all())
    return [_strategy_out(r) for r in rows]


@router.post("/strategies", response_model=StrategyOut, status_code=201)
def save_strategy(body: StrategySaveRequest, current_user: User = Depends(require_backtest_access),
                  db: Session = Depends(get_db)):
    """Saves settings under a name. Saving an existing name overwrites it."""
    backtest_signals.ensure_strategy_alert_columns(db)
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Give the strategy a name.")
    cfg = body.config.model_dump(mode="json", by_alias=True)
    row = db.query(BacktestStrategy).filter(BacktestStrategy.user_id == current_user.id,
                                            BacktestStrategy.name == name).first()
    if row is None:
        n = db.query(BacktestStrategy).filter(BacktestStrategy.user_id == current_user.id).count()
        if n >= MAX_STRATEGIES_PER_USER:
            raise HTTPException(status_code=409,
                                detail=f"You can save up to {MAX_STRATEGIES_PER_USER} strategies. Delete one first.")
        row = BacktestStrategy(
            user_id=current_user.id,
            name=name,
            config=cfg,
            alert_enabled=bool(body.alert_enabled),
            alert_telegram=bool(body.alert_telegram),
            alert_email=bool(body.alert_email),
        )
        db.add(row)
    else:
        row.config, row.updated_at = cfg, datetime.utcnow()
    db.commit()
    db.refresh(row)
    return _strategy_out(row)


@router.patch("/strategies/{strategy_id}", response_model=StrategyOut)
def update_strategy(strategy_id: int, body: StrategyUpdateRequest,
                    current_user: User = Depends(require_backtest_access), db: Session = Depends(get_db)):
    backtest_signals.ensure_strategy_alert_columns(db)
    row = _own_strategy(db, current_user, strategy_id)
    if body.name is not None:
        row.name = body.name.strip()
    if body.config is not None:
        row.config = body.config.model_dump(mode="json", by_alias=True)
    if body.alert_enabled is not None:
        row.alert_enabled = bool(body.alert_enabled)
    if body.alert_telegram is not None:
        row.alert_telegram = bool(body.alert_telegram)
    if body.alert_email is not None:
        row.alert_email = bool(body.alert_email)
    row.updated_at = datetime.utcnow()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="You already have a strategy with that name.")
    db.refresh(row)
    return _strategy_out(row)


@router.post("/signals/scan")
def scan_live_strategy_signals(
    payload: BacktestRunRequest,
    current_user: User = Depends(require_backtest_access),
):
    """On-demand live/EOD Nifty F&O signal scan for the current strategy settings."""
    try:
        return backtest_signals.scan_signals_for_config(payload)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Signal scan failed: {e}")


@router.get("/signals/candles")
def fetch_signal_candles(
    symbol: str = Query(..., min_length=1, max_length=32),
    bars: int = Query(35, ge=10, le=120),
    pattern: Optional[str] = Query(None),
    pivot_k: int = Query(8, ge=3, le=8),
    current_user: User = Depends(get_current_user),
):
    """Returns recent daily OHLC bars + optional trendline/EMA63 overlays for a Nifty F&O signal stock."""
    try:
        return backtest_signals.get_fo_recent_candles(symbol, bars=bars, pattern=pattern, pivot_k=pivot_k)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load candles: {e}")


@router.get("/signals/candles-batch")
def fetch_signal_candles_batch(
    symbols: str = Query(..., description="Comma-separated Nifty F&O symbols (max 25)"),
    bars: int = Query(60, ge=10, le=120),
    pattern: Optional[str] = Query(None),
    pivot_k: int = Query(8, ge=3, le=8),
    current_user: User = Depends(get_current_user),
):
    """Single-call batched daily OHLC bars + trendline/EMA63 overlays for the Strategy Alerts Charts Grid view."""
    try:
        syms = [s.strip().upper() for s in symbols.split(",") if s.strip()][:25]
        out = {}
        overlays = {}
        for s in syms:
            res = backtest_signals.get_fo_recent_candles(s, bars=bars, pattern=pattern, pivot_k=pivot_k)
            out[s] = res.get("candles", [])
            overlays[s] = {
                "trendline": res.get("trendline", []),
                "trendline_pivots": res.get("trendline_pivots", []),
                "ema63": res.get("ema63", []),
            }
        return {"candles_by_symbol": out, "overlays_by_symbol": overlays}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load batch candles: {e}")


@router.get("/signals/history")
def fetch_strategy_signal_history(
    strategy_id: int = Query(...),
    days: int = Query(14, ge=1, le=60),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Returns recent daily alert history for a user's saved strategy."""
    _own_strategy(db, current_user, strategy_id)
    return {"items": backtest_signals.get_strategy_signal_history(db, current_user.id, strategy_id, days=days)}


@router.post("/strategies/{strategy_id}/test-alert")
def send_strategy_test_alert(
    strategy_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Evaluates today's live Nifty F&O signals for this saved strategy and sends a Telegram/Email alert now."""
    backtest_signals.ensure_strategy_alert_columns(db)
    row = _own_strategy(db, current_user, strategy_id)
    try:
        cfg = BacktestRunRequest.model_validate(row.config)
        scan = backtest_signals.scan_signals_for_config(cfg)
        delivery = backtest_signals.deliver_strategy_alert(db, row, current_user, scan, force=True)
        return {"strategy": row.name, "scan": scan, "delivery": delivery}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Test alert failed: {e}")


@router.delete("/strategies/{strategy_id}", status_code=204)
def delete_strategy(strategy_id: int, current_user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    db.delete(_own_strategy(db, current_user, strategy_id))
    db.commit()
    return Response(status_code=204)


# ---------------------------------------------------------------- share links (frozen results)

MAX_SHARES_PER_USER = 100


def _share_out(row: BacktestShare) -> dict:
    return {"share_id": row.id, "path": f"/?bt_share={row.id}", "title": row.title,
            "created_at": _iso(row.created_at), "dataset_version": row.dataset_version,
            "engine_version": row.engine_version}


@router.post("/share", response_model=ShareOut, status_code=201)
async def create_share(body: ShareRequest, current_user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """Freezes the result for this config and returns a link to it. The same config shared twice
    by the same person returns the same link."""
    try:
        dataset_version = get_store().meta.get("dataset_version", "v1")
    except FileNotFoundError as e:
        raise HTTPException(status_code=503, detail=str(e))
    cfg_hash = compute_config_hash(body.config, dataset_version)
    title = (body.title or "").strip() or None
    row = db.query(BacktestShare).filter(BacktestShare.user_id == current_user.id,
                                         BacktestShare.config_hash == cfg_hash).first()
    if row is not None:
        if title and title != row.title:
            row.title = title
            db.commit()
        return _share_out(row)
    if db.query(BacktestShare).filter(BacktestShare.user_id == current_user.id).count() >= MAX_SHARES_PER_USER:
        raise HTTPException(status_code=409,
                            detail=f"You can keep up to {MAX_SHARES_PER_USER} share links. Delete one first.")

    gz_bytes = await _result_gz(body.config)
    meta = json.loads(gzip.decompress(gz_bytes))["meta"]
    row = BacktestShare(
        id=secrets.token_urlsafe(12),
        user_id=current_user.id,
        title=title,
        config=body.config.model_dump(mode="json", by_alias=True),
        config_hash=cfg_hash,
        dataset_version=meta["dataset_version"],
        engine_version=meta["engine_version"],
        result_gz=gz_bytes,
    )
    db.add(row)
    db.commit()
    return _share_out(row)


@router.get("/shares", response_model=List[ShareOut])
def list_shares(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = (db.query(BacktestShare).filter(BacktestShare.user_id == current_user.id)
            .order_by(BacktestShare.created_at.desc()).all())
    return [_share_out(r) for r in rows]


@router.get("/share/{share_id}", response_model=SharedResultResponse)
def open_share(share_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Any signed-in user with the link sees the frozen numbers, exactly as they were when shared."""
    row = db.get(BacktestShare, share_id)
    if row is None:
        raise HTTPException(status_code=404, detail="This share link doesn't exist or was deleted.")
    row.views = (row.views or 0) + 1
    db.commit()
    try:
        current = get_store().meta.get("dataset_version", "v1")
    except FileNotFoundError:
        current = None
    return {
        "share": {
            **_share_out(row),
            "views": row.views,
            "is_owner": row.user_id == current_user.id,
            "current_dataset_version": current,
            "current_engine_version": ENGINE_VERSION,
            "is_current": row.dataset_version == current and row.engine_version == ENGINE_VERSION,
        },
        "config": row.config,
        "result": json.loads(gzip.decompress(row.result_gz)),
    }


@router.delete("/share/{share_id}", status_code=204)
def delete_share(share_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = db.query(BacktestShare).filter(BacktestShare.id == share_id,
                                         BacktestShare.user_id == current_user.id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="No such share link.")
    db.delete(row)
    db.commit()
    return Response(status_code=204)
