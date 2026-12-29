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

from cryptography.fernet import Fernet, InvalidToken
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
    return _global_revocation_store


def hash_password(password: str) -> str:
    """Gera hash scrypt com salt aleatorio de 16 bytes."""
    if not password:
        raise ValueError("A senha não pode ficar vazia.")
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


def _derive_fernet(settings: Settings) -> Fernet:
    """Chave que cifra os segredos do banco, tirada do SECRET_KEY."""
    raw = b"alphatrix-fernet-v1:" + settings.secret_key.get_secret_value().encode("utf-8")
    digest = hashlib.sha256(raw).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _data_ciphers(settings: Settings) -> list[Fernet]:
    """Cifras aceitas, a primeira usada para gravar. As derivadas do SECRET_KEY leem dados antigos."""
    return [Fernet(key) for key in settings.data_encryption_key_list] + [_derive_fernet(settings)]


def encrypt_secret(plaintext: str, settings: Settings) -> str:
    """Criptografa segredos armazenados no banco (tokens OAuth, Wuzapi, segredo TOTP)."""
    if not plaintext:
        return ""
    return _data_ciphers(settings)[0].encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str | None, settings: Settings) -> str:
    if not ciphertext:
        return ""
    for cipher in _data_ciphers(settings):
        try:
            return cipher.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError):
            continue
    return ""


def _sign_payload(payload: dict[str, Any], settings: Settings) -> str:
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    secret = settings.secret_key.get_secret_value().encode("utf-8")
    signature = hmac.new(secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = _b64url_encode(signature)
    return f"{payload_b64}.{sig_b64}"


def _verify_signed_payload(
    token: str,
    settings: Settings,
    *,
    revocation_store: TokenRevocationStore | None = None,
    db: Session | None = None,
) -> dict[str, Any] | None:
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
    if not isinstance(exp, int) or exp < int(time.time()):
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


def compute_auth_version(user: Any) -> str:
    """Computa hash curto do estado de senha e segredo 2FA para invalidar sessoes antigas."""
    raw = f"{getattr(user, 'password_hash', '')}|{getattr(user, 'totp_secret_enc', '') or ''}|{int(bool(getattr(user, 'totp_verified', False)))}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def create_session_token(
    *,
    user_id: int,
    role: str,
    settings: Settings,
    mfa_verified: bool = True,
    auth_version: str | None = None,
) -> str:
    """Sessao assinada com HMAC. Leva um `jti` unico para poder ser cancelada sozinha.

    `mfa_verified=False` so serve ao cliente que ainda nao confirmou o WhatsApp (ver `deps.py`).
    """
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": user_id,
        "role": role,
        "token_use": "session",
        "mfa": bool(mfa_verified),
        "jti": secrets.token_urlsafe(16),
        "iat": now,
        "exp": now + settings.session_max_age_seconds,
    }
    if auth_version:
        payload["auth_ver"] = auth_version
    return _sign_payload(payload, settings)


def verify_session_token(
    token: str,
    settings: Settings,
    *,
    revocation_store: TokenRevocationStore | None = None,
    db: Session | None = None,
    allow_unconfirmed: bool = False,
) -> dict[str, Any] | None:
    """Confere assinatura, uso, 2FA, validade e se a sessao foi cancelada.

    `allow_unconfirmed` devolve tambem a sessao sem o segundo fator: quem chama decide se ela vale.
    """
    payload = _verify_signed_payload(token, settings, revocation_store=revocation_store, db=db)
    if payload is None:
        return None
    if (
        not isinstance(payload.get("sub"), int)
        or payload.get("token_use") != "session"
        or not (payload.get("mfa") is True or (allow_unconfirmed and payload.get("mfa") is False))
    ):
        return None
    return payload


def create_challenge_token(
    *,
    user_id: int,
    purpose: str,
    settings: Settings,
    ttl_seconds: int = 300,
    extra: dict[str, Any] | None = None,
) -> str:
    """Cria token temporario de uso unico (desafio 2FA ou estado CSRF do OAuth Google)."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": user_id,
        "token_use": "challenge",
        "purpose": purpose,
        "jti": secrets.token_urlsafe(16),
        "iat": now,
        "exp": now + ttl_seconds,
    }
    if extra:
        payload["extra"] = extra
    return _sign_payload(payload, settings)


def verify_challenge_token(
    token: str,
    *,
    expected_purpose: str,
    settings: Settings,
    db: Session | None = None,
    consume: bool = False,
) -> dict[str, Any] | None:
    """Confere um passe temporario. O do 2FA nao serve para o OAuth, e o contrario tambem nao."""
    payload = _verify_signed_payload(token, settings, db=db)
    if payload is None:
        return None
    if (
        payload.get("token_use") != "challenge"
        or payload.get("purpose") != expected_purpose
        or not isinstance(payload.get("sub"), int)
    ):
        return None
    if consume:
        revoke_session_token(token, settings, db=db, allow_challenge=True)
    return payload


def create_stepup_token(
    *,
    user_id: int,
    purpose: str,
    auth_version: str,
    settings: Settings,
    ttl_seconds: int = 1800,
    session_jti: str | None = None,
) -> str:
    """Emite token curto de confirmacao 2FA para areas sensiveis, opcionalmente preso a uma sessao."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": user_id,
        "token_use": "stepup",
        "purpose": purpose,
        "auth_ver": auth_version,
        "jti": secrets.token_urlsafe(16),
        "iat": now,
        "exp": now + ttl_seconds,
    }
    if session_jti:
        payload["sid"] = session_jti
    return _sign_payload(payload, settings)


def verify_stepup_token(
    token: str,
    *,
    expected_purpose: str,
    settings: Settings,
    db: Session | None = None,
) -> dict[str, Any] | None:
    """Valida token de confirmacao 2FA por escopo e revogacao."""
    payload = _verify_signed_payload(token, settings, db=db)
    if payload is None:
        return None
    if (
        payload.get("token_use") != "stepup"
        or payload.get("purpose") != expected_purpose
        or not isinstance(payload.get("sub"), int)
    ):
        return None
    return payload


def revoke_session_token(
    token: str,
    settings: Settings,
    *,
    revocation_store: TokenRevocationStore | None = None,
    db: Session | None = None,
    allow_challenge: bool = False,
) -> bool:
    """Cancela a sessao na memoria e no banco, para valer em todos os processos."""
    payload = _verify_signed_payload(token, settings, revocation_store=revocation_store, db=db)
    if payload is None:
        return False
    if not allow_challenge and payload.get("token_use") != "session":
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
