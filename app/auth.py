"""Authentication helpers: PBKDF2 customer passwords, default reviewer login, HMAC session cookie."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

from app.config import Settings
from app.models import UserRole, UserSession

COOKIE_NAME = "claimdesk_session"
SESSION_TTL_SECONDS = 60 * 60 * 12  # 12 hours


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 100_000)
    return f"pbkdf2_sha256${salt}${_b64encode(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt, b64_dk = stored.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), 100_000)
        return hmac.compare_digest(_b64encode(dk), b64_dk)
    except Exception:
        return False


def authenticate_reviewer(username: str, password: str, settings: Settings) -> UserSession | None:
    u = username.strip().lower()
    if hmac.compare_digest(u, settings.reviewer_username.lower()) and hmac.compare_digest(
        password, settings.reviewer_password
    ):
        return UserSession(
            username=settings.reviewer_username,
            role="reviewer",
            display_name="Claims Adjuster",
        )
    return None


def create_session_token(session: UserSession, secret: str) -> str:
    payload = {
        "u": session.username,
        "r": session.role,
        "dn": session.display_name,
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64encode(sig)}"


def verify_session_token(token: str | None, secret: str) -> UserSession | None:
    if not token or "." not in token:
        return None
    body, sig_b64 = token.split(".", 1)
    expected_sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(_b64encode(expected_sig), sig_b64):
        return None
    try:
        data = json.loads(_b64decode(body).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        role: UserRole = data["r"]
        if role not in ("customer", "reviewer"):
            return None
        return UserSession(
            username=str(data["u"]),
            role=role,
            display_name=str(data.get("dn") or data["u"]),
        )
    except Exception:
        return None
