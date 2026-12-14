from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.security import decode_access_token
from app.models.entities import User

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")

_USER_BT_COLS_ENSURED = False


def ensure_backtest_access_columns(db: Session) -> None:
    """Safely adds backtest_access_* columns to existing SQLite users tables if missing."""
    global _USER_BT_COLS_ENSURED
    if _USER_BT_COLS_ENSURED:
        return
    try:
        cols = {row[1] for row in db.execute(text("PRAGMA table_info(users)")).fetchall()}
        alters = [
            ("backtest_access_status", "ALTER TABLE users ADD COLUMN backtest_access_status VARCHAR(20) NOT NULL DEFAULT 'NONE'"),
            ("backtest_requested_at", "ALTER TABLE users ADD COLUMN backtest_requested_at DATETIME"),
            ("backtest_request_note", "ALTER TABLE users ADD COLUMN backtest_request_note TEXT"),
        ]
        changed = False
        for col_name, ddl in alters:
            if cols and col_name not in cols:
                db.execute(text(ddl))
                changed = True
        if changed:
            db.commit()
        _USER_BT_COLS_ENSURED = True
    except Exception:
        pass


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    ensure_backtest_access_columns(db)
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    payload = decode_access_token(token)
    if payload is None:
        raise credentials_exception
    username: str = payload.get("sub")
    if username is None:
        raise credentials_exception
    user = db.query(User).filter(User.username == username).first()
    if user is None:
        raise credentials_exception
    
    # Verify account is active and approved
    user_status = getattr(user, "status", "APPROVED") or "APPROVED"
    if not user.is_active or user_status != "APPROVED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Terminal access unauthorized. Account status is {user_status}."
        )
    return user

def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access forbidden: Administrator privileges required"
        )
    return current_user


def require_backtest_access(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role == "admin":
        return current_user
    bt_status = (getattr(current_user, "backtest_access_status", "NONE") or "NONE").upper()
    if bt_status != "APPROVED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Backtesting tool access required. Request access from the Strategy Backtest tab."
        )
    return current_user
