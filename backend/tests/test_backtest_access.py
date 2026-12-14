from fastapi.testclient import TestClient

from app.api.deps import ensure_backtest_access_columns, get_current_user
from app.core.database import SessionLocal
from app.core.security import get_password_hash
from app.models.entities import AuditLog, User


def test_backtest_access_request_and_admin_approval_flow():
    from main import app

    db = SessionLocal()
    ensure_backtest_access_columns(db)
    uname = "bt_access_test_viewer"
    db.query(User).filter(User.username == uname).delete()
    db.commit()

    viewer = User(
        username=uname,
        email="bt_viewer@example.com",
        hashed_password=get_password_hash("test1234"),
        role="viewer",
        status="APPROVED",
        is_active=True,
        backtest_access_status="NONE",
    )
    db.add(viewer)
    db.commit()
    db.refresh(viewer)
    admin = User(id=1, username="admin", role="admin", status="APPROVED", is_active=True)

    def _fresh_viewer():
        db.expire_all()
        return db.query(User).filter(User.id == viewer.id).first()

    client = TestClient(app)
    try:
        # 1. Viewer with NONE gets 403 on /presets and has_access=False on /access-status
        app.dependency_overrides[get_current_user] = _fresh_viewer
        r0 = client.get("/api/v1/backtest/access-status")
        assert r0.status_code == 200
        assert r0.json()["has_access"] is False
        assert r0.json()["status"] == "NONE"

        assert client.get("/api/v1/backtest/presets").status_code == 403

        # 2. Viewer submits access request
        r1 = client.post("/api/v1/backtest/access-request", json={"note": "Want to test F&O breakouts"})
        assert r1.status_code == 200
        assert r1.json()["status"] == "PENDING"
        assert r1.json()["has_access"] is False
        assert client.get("/api/v1/backtest/presets").status_code == 403

        # 3. Admin approves access
        app.dependency_overrides[get_current_user] = lambda: admin
        r2 = client.patch(f"/api/v1/users/{viewer.id}/backtest-access", json={"status": "APPROVED"})
        assert r2.status_code == 200
        assert r2.json()["backtest_access_status"] == "APPROVED"

        # 4. Viewer now has full access to /presets
        app.dependency_overrides[get_current_user] = _fresh_viewer
        r3 = client.get("/api/v1/backtest/access-status")
        assert r3.json()["has_access"] is True
        assert client.get("/api/v1/backtest/presets").status_code == 200

        # 5. Admin revokes access -> viewer gets 403 again
        app.dependency_overrides[get_current_user] = lambda: admin
        r4 = client.patch(f"/api/v1/users/{viewer.id}/backtest-access", json={"status": "NONE"})
        assert r4.status_code == 200
        app.dependency_overrides[get_current_user] = _fresh_viewer
        assert client.get("/api/v1/backtest/presets").status_code == 403
    finally:
        app.dependency_overrides.clear()
        db.query(AuditLog).filter(AuditLog.target_username == uname).delete()
        db.query(User).filter(User.username == uname).delete()
        db.commit()
        db.close()
