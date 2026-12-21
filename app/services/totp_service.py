"""Servico de autenticacao em dois fatores (TOTP RFC 6238 + QR Code SVG + codigos de recuperacao)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import secrets
import struct
import threading
import time
from typing import Any
from urllib.parse import quote

import segno

from app.services.security import hash_password, verify_password

# Protege tokens de desafio 2FA contra tentativa e erro (max 5 erros por challenge jti)
_CHALLENGE_FAILURES: dict[str, int] = {}
_CHALLENGE_LOCK = threading.Lock()
MAX_CHALLENGE_ATTEMPTS = 5


def generate_totp_secret() -> str:
    """Gera segredo Base32 criptografico de 160 bits para TOTP (RFC 6238)."""
    raw = secrets.token_bytes(20)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def _normalize_b32_secret(secret: str) -> bytes:
    cleaned = "".join(secret.strip().upper().split())
    padding = "=" * (-len(cleaned) % 8)
    return base64.b32decode(cleaned + padding, casefold=True)


def compute_totp(
    secret: str,
    *,
    for_time: int | None = None,
    step_seconds: int = 30,
    digits: int = 6,
) -> str:
    """Calcula codigo TOTP de 6 digitos compativel com Google Authenticator e Authy."""
    key = _normalize_b32_secret(secret)
    ts = int(time.time()) if for_time is None else int(for_time)
    counter = ts // step_seconds
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = (
        ((digest[offset] & 0x7F) << 24)
        | ((digest[offset + 1] & 0xFF) << 16)
        | ((digest[offset + 2] & 0xFF) << 8)
        | (digest[offset + 3] & 0xFF)
    )
    otp = binary % (10**digits)
    return str(otp).zfill(digits)


def verify_totp_code(
    secret: str,
    code: str,
    *,
    last_used_step: int | None = None,
    valid_window: int = 1,
    step_seconds: int = 30,
    digits: int = 6,
    for_time: int | None = None,
) -> tuple[bool, int | None]:
    """Valida TOTP em janela configurada impedindo replay do mesmo bloco de 30s."""
    cleaned = "".join(ch for ch in (code or "").strip() if ch.isdigit())
    if len(cleaned) != digits:
        return False, None

    ts = int(time.time()) if for_time is None else int(for_time)
    current_step = ts // step_seconds

    for offset in range(-valid_window, valid_window + 1):
        candidate_step = current_step + offset
        if candidate_step < 0:
            continue
        if last_used_step is not None and candidate_step <= last_used_step:
            continue
        expected = compute_totp(
            secret,
            for_time=candidate_step * step_seconds,
            step_seconds=step_seconds,
            digits=digits,
        )
        if hmac.compare_digest(expected, cleaned):
            return True, candidate_step

    return False, None


def build_otpauth_uri(*, secret: str, account_email: str, issuer: str) -> str:
    """Constroi URI padrao otpauth:// para leitura em apps autenticadores."""
    safe_issuer = issuer.strip() or "ALPHATRIX"
    label = quote(f"{safe_issuer}:{account_email.strip().lower()}", safe=":@")
    return (
        f"otpauth://totp/{label}"
        f"?secret={secret}&issuer={quote(safe_issuer)}&algorithm=SHA1&digits=6&period=30"
    )


def generate_qr_svg_data_uri(data: str, scale: int = 5) -> str:
    """Renderiza QR Code SVG em data URI seguro para exibicao direta em <img>."""
    qr = segno.make(data, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=scale, xmldecl=False, dark="#0b3d91", light="#ffffff")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def generate_recovery_codes(count: int = 8) -> tuple[list[str], list[str]]:
    """Gera codigos unicos de recuperacao (texto exibido 1 vez + hashes scrypt no banco)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    plaintext_codes: list[str] = []
    hashed_codes: list[str] = []
    for _ in range(count):
        part_a = "".join(secrets.choice(alphabet) for _ in range(4))
        part_b = "".join(secrets.choice(alphabet) for _ in range(4))
        code = f"{part_a}-{part_b}"
        plaintext_codes.append(code)
        hashed_codes.append(hash_password(code))
    return plaintext_codes, hashed_codes


def consume_recovery_code(raw_code: str, stored_hashes: list[str]) -> tuple[bool, list[str]]:
    """Valida e invalida um codigo de recuperacao de uso unico."""
    normalized = (raw_code or "").strip().upper()
    if len(normalized) == 8 and "-" not in normalized:
        normalized = f"{normalized[:4]}-{normalized[4:]}"
    if not normalized or not stored_hashes:
        return False, stored_hashes

    for idx, stored_hash in enumerate(stored_hashes):
        if verify_password(normalized, stored_hash):
            remaining = [h for i, h in enumerate(stored_hashes) if i != idx]
            return True, remaining

    return False, stored_hashes


def register_challenge_failure(jti: str, *, redis_client: Any | None = None) -> bool:
    """Incrementa tentativas invalidas de 2FA; retorna True se o limite foi excedido."""
    if not jti:
        return True
    if redis_client is not None:
        key = f"alphatrix:2fa:fail:{jti}"
        try:
            count = int(redis_client.incr(key))
            if hasattr(redis_client, "expire"):
                redis_client.expire(key, 600)
            return count >= MAX_CHALLENGE_ATTEMPTS
        except Exception:
            pass
    with _CHALLENGE_LOCK:
        count = _CHALLENGE_FAILURES.get(jti, 0) + 1
        _CHALLENGE_FAILURES[jti] = count
        if len(_CHALLENGE_FAILURES) > 2000:
            _CHALLENGE_FAILURES.clear()
        return count >= MAX_CHALLENGE_ATTEMPTS


def clear_challenge_failures(jti: str, *, redis_client: Any | None = None) -> None:
    if not jti:
        return
    if redis_client is not None:
        try:
            redis_client.delete(f"alphatrix:2fa:fail:{jti}")
        except Exception:
            pass
    with _CHALLENGE_LOCK:
        _CHALLENGE_FAILURES.pop(jti, None)
