import logging
import os
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .db import get_pool

logger = logging.getLogger("harish.auth")

JWT_ALGORITHM = "HS256"
TOKEN_TTL = timedelta(hours=12)


def _load_secret() -> str:
    secret = os.environ.get("JWT_SECRET")
    if secret:
        return secret
    if os.environ.get("APP_ENV") == "production":
        raise RuntimeError("JWT_SECRET must be set in production")
    # Development only: a random per-process secret. Tokens are invalidated on restart.
    logger.warning("JWT_SECRET not set; using an ephemeral development secret")
    return secrets.token_urlsafe(48)


JWT_SECRET = _load_secret()

bearer = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), password_hash.encode())
    except ValueError:
        return False


def create_token(admin_id: int) -> str:
    now = datetime.now(timezone.utc)
    payload = {"sub": str(admin_id), "iat": now, "exp": now + TOKEN_TTL}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


async def current_admin(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> dict:
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if creds is None or creds.scheme.lower() != "bearer":
        raise unauthorized
    try:
        payload = jwt.decode(creds.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        admin_id = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise unauthorized

    row = await get_pool().fetchrow(
        "SELECT id, name, email, role, is_active FROM admins WHERE id = $1", admin_id
    )
    if row is None or not row["is_active"]:
        raise unauthorized
    return {"id": row["id"], "name": row["name"], "email": row["email"], "role": row["role"]}
