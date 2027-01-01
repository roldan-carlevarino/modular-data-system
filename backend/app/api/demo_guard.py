"""Restrictions for the anonymous demo account.

The demo user is read-only AND limited to non-sensitive modules, so it can't
read personal data (health, careers, intel, calendar, notes...).
Configure with DEMO_ALLOWED_PREFIXES (comma-separated path prefixes).
"""
import os

from fastapi import Request
from fastapi.responses import JSONResponse
from jose import JWTError, jwt
from starlette.middleware.base import BaseHTTPMiddleware

from routers.auth import DEMO_USERNAME, JWT_ALGORITHM, JWT_SECRET

WRITE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}
DEMO_ALLOWED_PREFIXES = tuple(
    p.strip().rstrip("/")
    for p in os.getenv("DEMO_ALLOWED_PREFIXES", "/rss,/math,/library").split(",")
    if p.strip()
)


def demo_path_allowed(path: str, prefixes=DEMO_ALLOWED_PREFIXES) -> bool:
    if path == "/auth" or path.startswith("/auth/"):
        return True
    return any(path == p or path.startswith(p + "/") for p in prefixes)


class DemoRestrictionMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS" or request.url.path == "/auth/login":
            return await call_next(request)
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            try:
                payload = jwt.decode(auth_header[7:], JWT_SECRET, algorithms=[JWT_ALGORITHM])
            except JWTError:
                payload = {}  # let the auth dependency reject invalid tokens
            if payload.get("sub") == DEMO_USERNAME:
                if request.method in WRITE_METHODS:
                    return JSONResponse(status_code=403, content={"detail": "Demo account is read-only"})
                if not demo_path_allowed(request.url.path):
                    return JSONResponse(status_code=403, content={"detail": "Not available in the demo account"})
        return await call_next(request)
