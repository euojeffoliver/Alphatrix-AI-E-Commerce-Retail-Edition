"""Helpers de criptografia: hash de senhas (scrypt), tokens HMAC e revogacao no logout."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


class TokenRevocationStore:
    """Guarda tokens (`jti`) invalidados pelo logout ate expirarem naturalmente."""

    def __init__(self) -> None:
        self._revoked: dict[str, int] = {}
        self._lock = threading.Lock()

    def revoke(self, jti: str, exp: int) -> None:
        if not jti:
            return
        now = int(time.time())
        with self._lock:
            self._prune_locked(now)
            self._revoked[jti] = exp

    def is_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        now = int(time.time())
        with self._lock:
            self._prune_locked(now)
            return jti in self._revoked

    def _prune_locked(self, now: int) -> None:
        expired = [k for k, exp_ts in self._revoked.items() if exp_ts < now]
        for k in expired:
            del self._revoked[k]

    def clear(self) -> None:
        with self._lock:
            self._revoked.clear()


_global_revocation_store = TokenRevocationStore()


def get_token_revocation_store() -> TokenRevocationStore:
    """Return the active token revocation store."""
    return _global_revocation_store


def hash_password(password: str) -> str:
    """Gera hash scrypt com salt aleatorio de 16 bytes."""
    if not password:
        raise ValueError("Password cannot be empty")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Compara senha e hash em tempo constante para evitar timing attacks."""
    try:
        algorithm, n_str, r_str, p_str, salt_hex, expected_hex = stored_hash.split("$")
        if algorithm != "scrypt":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(expected_hex)
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_str),
            r=int(r_str),
            p=int(p_str),
            dklen=len(expected),
        )
        return hmac.compare_digest(derived, expected)
    except (ValueError, TypeError):
        return False


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def create_session_token(*, user_id: int, role: str, settings: Settings) -> str:
    """Create an HMAC-SHA256 signed session token with unique `jti` and explicit expiry."""
    now = int(time.time())
    payload = {
        "sub": user_id,
        "role": role,
        "jti": secrets.token_urlsafe(16),
        "iat": now,
        "exp": now + settings.session_max_age_seconds,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    secret = settings.secret_key.get_secret_value().encode("utf-8")
    signature = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = _b64url_encode(signature)
    return f"{payload_b64}.{sig_b64}"


def verify_session_token(
    token: str,
    settings: Settings,
    *,
    revocation_store: TokenRevocationStore | None = None,
    db: Session | None = None,
) -> dict[str, Any] | None:
    """Validate signature, expiry, and server-side revocation (RAM + SQL) of a session token."""
    try:
        payload_b64, sig_b64 = token.split(".", 1)
    except ValueError:
        return None

    secret = settings.secret_key.get_secret_value().encode("utf-8")
    expected_sig = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
    try:
        provided_sig = _b64url_decode(sig_b64)
    except Exception:
        return None

    if not hmac.compare_digest(expected_sig, provided_sig):
        return None

    try:
        payload: dict[str, Any] = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:
        return None

    exp = payload.get("exp")
    sub = payload.get("sub")
    if not isinstance(exp, int) or not isinstance(sub, int):
        return None
    if exp < int(time.time()):
        return None

    store = revocation_store or _global_revocation_store
    jti = payload.get("jti")
    if isinstance(jti, str):
        if store.is_revoked(jti):
            return None
        if db is not None:
            from app.database.models import RevokedToken

            revoked_row = db.scalar(select(RevokedToken.jti).where(RevokedToken.jti == jti))
            if revoked_row is not None:
                store.revoke(jti, exp)
                return None

    return payload


def revoke_session_token(
    token: str,
    settings: Settings,
    *,
    revocation_store: TokenRevocationStore | None = None,
    db: Session | None = None,
) -> bool:
    """Revoke a valid session token in memory and persist in SQL to survive restarts/multi-worker."""
    payload = verify_session_token(token, settings, revocation_store=revocation_store, db=db)
    if payload is None:
        return False
    jti = payload.get("jti")
    exp = payload.get("exp")
    if isinstance(jti, str) and isinstance(exp, int):
        store = revocation_store or _global_revocation_store
        store.revoke(jti, exp)
        if db is not None:
            from app.database.models import RevokedToken

            now = int(time.time())
            db.execute(delete(RevokedToken).where(RevokedToken.expires_at < now))
            if db.get(RevokedToken, jti) is None:
                db.add(RevokedToken(jti=jti, expires_at=exp))
            db.commit()
        return True
    return False
