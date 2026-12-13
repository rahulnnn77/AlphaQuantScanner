"""
Background queue for robustness checks (each is ~230 engine runs, too slow to answer inline).

- One worker thread per API process, so a machine with 2 uvicorn workers runs at most 2 checks at
  once and never stacks more than that on the 1 GB server.
- Job state lives in the backtest_jobs table, so a poll can land on either worker.
- A finished check is reused for the same config (the hash already includes the data and engine
  versions), so running it twice costs nothing.
- A job whose worker died (deploy, crash) stops sending heartbeats and is marked failed on the next poll.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Optional

from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.entities import BacktestJob
from app.schemas.backtest import AdminOptimizeRequest, BacktestRunRequest
from app.services.backtest_engine import ENGINE_VERSION, compute_config_hash, get_store
from app.services.backtest_optimizer import (
    OPTIMIZER_VERSION,
    run_optimization,
    total_optimize_steps,
)
from app.services.backtest_robustness import ROBUSTNESS_VERSION, RANDOM_RUNS, robustness_report, total_steps

KIND = "robustness"
KIND_OPTIMIZE = "optimize"
HEARTBEAT_SECS = 1.0
STALE_RUNNING = timedelta(minutes=3)   # no heartbeat for this long => the worker is gone
STALE_QUEUED = timedelta(minutes=30)
MAX_QUEUED_PER_PROCESS = 4

_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bt_jobs")
_LOCK = threading.Lock()
_IN_FLIGHT = 0


class JobRejected(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def job_hash(req: BacktestRunRequest, runs: int) -> str:
    store = get_store()
    return f"{compute_config_hash(req, store.meta.get('dataset_version', 'v1'))}:r{ROBUSTNESS_VERSION}:n{runs}"


def optimize_job_hash(req: AdminOptimizeRequest) -> str:
    store = get_store()
    payload = {
        "engine_version": ENGINE_VERSION,
        "dataset_version": store.meta.get("dataset_version", "v1"),
        "optimizer_version": OPTIMIZER_VERSION,
        "req": req.model_dump(mode="json", by_alias=True),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"opt:{hashlib.sha256(blob).hexdigest()[:24]}"


def _expire_if_stale(db: Session, job: BacktestJob, now: Optional[datetime] = None) -> None:
    now = now or datetime.utcnow()
    if job.status == "running" and job.updated_at and now - job.updated_at > STALE_RUNNING:
        why = "The check stopped part-way (the server restarted). Run it again."
    elif job.status == "queued" and job.created_at and now - job.created_at > STALE_QUEUED:
        why = "The check waited too long in the queue. Run it again."
    else:
        return
    job.status, job.error, job.finished_at = "failed", why, now
    db.commit()


def job_payload(job: BacktestJob, with_result: bool = True) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "job_id": job.id,
        "kind": job.kind,
        "status": job.status,
        "stage": job.stage,
        "progress": job.progress,
        "total": job.total,
        "error": job.error,
        "created_at": job.created_at.isoformat() + "Z" if job.created_at else None,
        "finished_at": job.finished_at.isoformat() + "Z" if job.finished_at else None,
    }
    if with_result and job.status == "done" and job.result:
        out["result"] = json.loads(job.result)
    return out


def submit_robustness(db: Session, user_id: int, req: BacktestRunRequest,
                      runs: Optional[int] = None, start: Optional[Callable[[str], None]] = None) -> BacktestJob:
    """Create (or reuse) a robustness job. `start` launches it; tests pass a synchronous runner."""
    global _IN_FLIGHT
    runs = runs or RANDOM_RUNS
    h = job_hash(req, runs)

    for job in db.query(BacktestJob).filter(BacktestJob.user_id == user_id,
                                            BacktestJob.status.in_(("queued", "running"))).all():
        _expire_if_stale(db, job)
    active = db.query(BacktestJob).filter(BacktestJob.user_id == user_id,
                                          BacktestJob.status.in_(("queued", "running"))).first()
    if active is not None:
        if active.config_hash == h:
            return active
        raise JobRejected(409, "A robustness check is already running for you. Wait for it to finish.")

    now = datetime.utcnow()
    job = BacktestJob(id=uuid.uuid4().hex, user_id=user_id, kind=KIND,
                      config=req.model_dump(mode="json", by_alias=True), config_hash=h,
                      created_at=now, updated_at=now)

    # Same config already checked (by anyone): the report is deterministic, so copy it.
    done = (db.query(BacktestJob)
            .filter(BacktestJob.config_hash == h, BacktestJob.status == "done")
            .order_by(BacktestJob.finished_at.desc()).first())
    if done is not None:
        job.status, job.stage = "done", "Finished (reused an identical earlier check)"
        job.progress = job.total = done.total
        job.result, job.finished_at = done.result, now
        db.add(job)
        db.commit()
        return job

    with _LOCK:
        if start is None and _IN_FLIGHT >= MAX_QUEUED_PER_PROCESS:
            raise JobRejected(429, "The robustness queue is full. Try again in a minute or two.")
        if start is None:
            _IN_FLIGHT += 1
    job.status, job.stage, job.total = "queued", "Waiting in the queue", total_steps(req, runs)
    db.add(job)
    db.commit()

    if start is not None:
        start(job.id)
    else:
        _EXECUTOR.submit(_run_and_release, job.id, runs)
    return job


def submit_optimize(
    db: Session,
    user_id: int,
    req: AdminOptimizeRequest,
    start: Optional[Callable[[str], None]] = None,
) -> BacktestJob:
    """Create (or reuse) an admin strategy optimization job."""
    global _IN_FLIGHT
    total = total_optimize_steps(req)  # raises ValueError if empty or > MAX_OPTIMIZE_COMBOS
    h = optimize_job_hash(req)

    for job in db.query(BacktestJob).filter(
        BacktestJob.user_id == user_id,
        BacktestJob.status.in_(("queued", "running")),
    ).all():
        _expire_if_stale(db, job)

    active = db.query(BacktestJob).filter(
        BacktestJob.user_id == user_id,
        BacktestJob.status.in_(("queued", "running")),
    ).first()
    if active is not None:
        if active.config_hash == h:
            return active
        raise JobRejected(409, "A background backtest job is already running for you. Wait for it to finish.")

    now = datetime.utcnow()
    job = BacktestJob(
        id=uuid.uuid4().hex,
        user_id=user_id,
        kind=KIND_OPTIMIZE,
        config=req.model_dump(mode="json", by_alias=True),
        config_hash=h,
        created_at=now,
        updated_at=now,
    )

    done = (
        db.query(BacktestJob)
        .filter(BacktestJob.config_hash == h, BacktestJob.status == "done")
        .order_by(BacktestJob.finished_at.desc())
        .first()
    )
    if done is not None:
        job.status, job.stage = "done", "Finished (reused identical earlier sweep)"
        job.progress = job.total = done.total
        job.result, job.finished_at = done.result, now
        db.add(job)
        db.commit()
        return job

    with _LOCK:
        if start is None and _IN_FLIGHT >= MAX_QUEUED_PER_PROCESS:
            raise JobRejected(429, "The backtest job queue is full. Try again in a minute.")
        if start is None:
            _IN_FLIGHT += 1

    job.status, job.stage, job.total = "queued", "Waiting in the queue", total
    db.add(job)
    db.commit()

    if start is not None:
        start(job.id)
    else:
        _EXECUTOR.submit(_run_and_release, job.id, None)
    return job


def _run_and_release(job_id: str, runs: Optional[int]) -> None:
    global _IN_FLIGHT
    try:
        run_job(job_id, runs)
    finally:
        with _LOCK:
            _IN_FLIGHT -= 1


def run_job(job_id: str, runs: Optional[int] = None,
            session_factory: Optional[Callable[[], Session]] = None) -> None:
    runs = runs or RANDOM_RUNS
    db = (session_factory or SessionLocal)()
    try:
        job = db.get(BacktestJob, job_id)
        if job is None or job.status != "queued":
            return
        job.status, job.stage, job.updated_at = "running", "Starting", datetime.utcnow()
        db.commit()
        last = [0.0]

        def progress(done: int, total: int, stage: str) -> None:
            now = time.monotonic()
            if now - last[0] < HEARTBEAT_SECS and done < total:
                return
            last[0] = now
            job.progress, job.total, job.stage, job.updated_at = done, total, stage, datetime.utcnow()
            db.commit()

        try:
            if job.kind == KIND_OPTIMIZE:
                opt_req = AdminOptimizeRequest.model_validate(job.config)
                report = run_optimization(opt_req, progress=progress)
            else:
                req = BacktestRunRequest.model_validate(job.config)
                report = robustness_report(req, runs=runs, progress=progress)
            job.result = json.dumps(report, separators=(",", ":"))
            job.status, job.stage, job.progress = "done", "Finished", job.total
        except Exception as exc:  # report the failure to the poller instead of hanging
            job.status, job.error = "failed", f"The job failed: {exc}"
        job.finished_at = job.updated_at = datetime.utcnow()
        db.commit()
    finally:
        db.close()


def get_job(db: Session, job_id: str, user_id: int) -> Optional[BacktestJob]:
    job = db.query(BacktestJob).filter(BacktestJob.id == job_id, BacktestJob.user_id == user_id).first()
    if job is not None:
        _expire_if_stale(db, job)
    return job
