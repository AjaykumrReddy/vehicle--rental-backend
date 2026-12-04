from datetime import datetime, timedelta, timezone
from typing import Optional
import jwt
import secrets
import time
from fastapi import HTTPException, status, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
import os
from dotenv import load_dotenv
from .logging_config import get_logger

load_dotenv()
logger = get_logger(__name__)

SECRET_KEY = os.getenv("SECRET_KEY", "your-secret-key-change-in-production")
ALGORITHM = "HS256"
OTP_EXPIRE_MINUTES = int(os.getenv("OTP_EXPIRE_MINUTES", "5"))
ACCESS_TOKEN_EXPIRE_DAYS = int(os.getenv("ACCESS_TOKEN_EXPIRE_DAYS", "365"))  # 1 year for mobile apps

def generate_otp() -> str:
    """Generate 6-digit OTP"""
    return str(100000 + secrets.randbelow(900000))

def is_otp_valid(otp_expires_at: datetime) -> bool:
    """Check if OTP is still valid"""
    return datetime.now(timezone.utc) < otp_expires_at

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create long-lived JWT access token"""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(days=ACCESS_TOKEN_EXPIRE_DAYS)
    
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    
    logger.info(f"Access token created", extra={
        "user_id": data.get("sub"),
        "phone": data.get("phone"),
        "expires_at": expire.isoformat(),
        "token_type": "access_token"
    })
    
    return encoded_jwt

security = HTTPBearer()
optional_security = HTTPBearer(auto_error=False)

def verify_token(token: str) -> dict:
    """Verify and decode JWT token"""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        
        logger.debug(f"Token verified successfully", extra={
            "user_id": payload.get("sub"),
            "phone": payload.get("phone"),
            "token_exp": payload.get("exp")
        })
        
        return payload
    except jwt.ExpiredSignatureError:
        logger.warning(f"Expired token verification attempt", extra={
            "token_prefix": token[:20] + "..." if len(token) > 20 else token,
            "error_type": "expired_token"
        })
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired"
        )
    except jwt.InvalidTokenError as e:
        logger.warning(f"Invalid token verification attempt", extra={
            "token_prefix": token[:20] + "..." if len(token) > 20 else token,
            "error_type": "invalid_token",
            "jwt_error": str(e)
        })
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token"
        )

_active_cache = {}  # user_id -> (checked_at, is_active); tokens last a year, so deleted or blocked accounts must stop working
_ACTIVE_TTL = 60


def forget_user(user_id: str) -> None:
    _active_cache.pop(str(user_id), None)


def _user_is_active(user_id: str) -> bool:
    hit = _active_cache.get(user_id)
    if hit and time.monotonic() - hit[0] < _ACTIVE_TTL:
        return hit[1]
    try:
        from sqlalchemy import text
        from .db import SessionLocal
        with SessionLocal() as db:
            row = db.execute(text("SELECT is_active, deleted_at FROM users WHERE id::text = :u"), {"u": user_id}).first()
        active = bool(row and row[0] and row[1] is None)
    except Exception as e:  # never lock everyone out because of a database hiccup
        logger.warning(f"Could not check account status: {e}")
        return True
    _active_cache[user_id] = (time.monotonic(), active)
    return active


def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """Get current authenticated user from JWT token"""
    payload = verify_token(credentials.credentials)
    user_id = payload.get("sub")
    
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload"
        )
    if not _user_is_active(str(user_id)):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account is not active")
    
    return {"user_id": user_id, "phone": payload.get("phone")}

def get_optional_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(optional_security)):
    """Get current user if token provided, otherwise return None"""
    if not credentials:
        return None
    
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
        if user_id:
            return {"user_id": user_id, "phone": payload.get("phone")}
    except jwt.InvalidTokenError:
        pass
    
    return None