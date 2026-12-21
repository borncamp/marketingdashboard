"""
HTTP Basic Authentication with database-backed user storage.
"""
import secrets
from typing import Optional
from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from app import db
from app.config import settings

security = HTTPBasic()


def verify_credentials(credentials: HTTPBasicCredentials = Depends(security)) -> str:
    """
    Verify HTTP Basic Auth credentials against database.
    Returns username if valid, raises HTTPException if invalid.
    """
    if not db.verify_password(credentials.username, credentials.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic"},
        )

    return credentials.username


_optional_basic = HTTPBasic(auto_error=False)


def verify_sync_access(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    credentials: Optional[HTTPBasicCredentials] = Depends(_optional_basic),
) -> str:
    """
    Auth for data push endpoints. Accepts either:
      - an X-API-Key header matching SYNC_API_KEY (external scripts), or
      - valid HTTP Basic credentials (the logged-in dashboard UI).
    Fails closed: if SYNC_API_KEY is not configured, only Basic auth works.
    """
    key = settings.sync_api_key
    if key and x_api_key and secrets.compare_digest(x_api_key.encode(), key.encode()):
        return "sync-api-key"

    if credentials and db.verify_password(credentials.username, credentials.password):
        return credentials.username

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API key",
    )
