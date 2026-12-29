"""2FA: codigo do aplicativo, QR Code, codigos de recuperacao e a espera de quem erra demais."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import logging
import math
import secrets
import struct
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import segno
try:
    from redis.exceptions import RedisError
except ImportError:  # pragma: no cover
    RedisError = OSError  # type: ignore[assignment,misc]

from app.exceptions import ConfigurationError, ExternalServiceError
from app.services.security import hash_password, verify_password

logger = logging.getLogger(__name__)

TWO_FACTOR_INVALID_ERROR_MSG = (
    "Código 2FA inválido ou já utilizado. Informe os 6 dígitos do autenticador "
    "(com ou sem hífen, ex.: 123456 ou 123-456) ou um código de recuperação válido."
)

# Erros por conta: (quantos, bloqueada ate, ultima vez). Usado so no desenvolvimento; em producao vale o Redis
_ATTEMPT_STATE: dict[str, tuple[int, float, float]] = {}
_CHALLENGE_LOCK = threading.Lock()
_ATTEMPT_STATE_TTL_SECONDS = 900
_REDIS_OP_ERRORS = (RedisError, OSError, ValueError, RuntimeError)


def _require_lockout_backend(redis_client: Any | None, *, allow_memory_fallback: bool) -> None:
    """Em producao ha varios processos: contar os erros na memoria de um so deixaria o limite furado."""
    if redis_client is None and not allow_memory_fallback:
        raise ConfigurationError(
            "Redis é obrigatório em produção para controlar bloqueio de tentativas 2FA entre múltiplos workers."
        )


def _decode_redis_text(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="ignore")
    return str(raw)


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


def cooldown_seconds_for_failures(failure_count: int) -> int:
    if failure_count >= 10:
        return 300
    if failure_count == 5:
        return 60
    if failure_count == 3:
        return 30
    return 0


def format_cooldown_pt(seconds: int) -> str:
    """30 -> '30 segundos', 60 -> '1 minuto', 90 -> '1 minuto e 30s'."""
    total = max(1, int(seconds))
    minutes, rest = divmod(total, 60)
    if not minutes:
        return "1 segundo" if total == 1 else f"{total} segundos"
    label = "1 minuto" if minutes == 1 else f"{minutes} minutos"
    return f"{label} e {rest}s" if rest else label


def _on_redis(
    action: str, command: Callable[[], Any], *, client: Any | None, allow_memory_fallback: bool
) -> tuple[bool, Any]:
    """Roda no Redis e devolve (deu certo, resultado). Em producao, Redis fora do ar fecha a porta."""
    _require_lockout_backend(client, allow_memory_fallback=allow_memory_fallback)
    if client is None:
        return False, None
    try:
        return True, command()
    except _REDIS_OP_ERRORS as exc:
        if not allow_memory_fallback:
            logger.error("Falha ao %s no Redis: %s", action, type(exc).__name__)
            raise ExternalServiceError("Serviço de bloqueio 2FA indisponível no Redis em produção.") from exc
        logger.warning(
            "Redis indisponivel ao %s (%s); usando memoria local.", action, type(exc).__name__
        )
        return False, None


def _seconds_until(moment: float, now: float) -> int:
    return max(1, math.ceil(moment - now)) if moment > now else 0


def check_attempt_cooldown(
    scope_key: str,
    *,
    redis_client: Any | None = None,
    now: float | None = None,
    allow_memory_fallback: bool = True,
) -> int:
    """Quantos segundos ainda faltam de espera. Zero quando ja pode tentar."""
    if not scope_key:
        return 0
    ts = time.time() if now is None else float(now)
    answered, until = _on_redis(
        "consultar espera 2FA",
        lambda: float(_decode_redis_text(redis_client.get(f"alphatrix:auth:cooldown:{scope_key}")) or 0),
        client=redis_client,
        allow_memory_fallback=allow_memory_fallback,
    )
    if answered:
        return _seconds_until(until, ts)
    with _CHALLENGE_LOCK:
        _count, blocked_until, updated_at = _ATTEMPT_STATE.get(scope_key, (0, 0.0, ts))
        if ts - updated_at > _ATTEMPT_STATE_TTL_SECONDS and ts >= blocked_until:
            _ATTEMPT_STATE.pop(scope_key, None)
            return 0
        return _seconds_until(blocked_until, ts)


def record_failed_attempt(
    scope_key: str,
    *,
    redis_client: Any | None = None,
    now: float | None = None,
    allow_memory_fallback: bool = True,
) -> tuple[int, int]:
    """Conta mais um erro e devolve (total, segundos de espera): 3 erros 30 s, 5 erros 1 min, 10 ou mais 5 min."""
    if not scope_key:
        return 1, 0
    ts = time.time() if now is None else float(now)
    store = {"client": redis_client, "allow_memory_fallback": allow_memory_fallback}
    count_key, wait_key = f"alphatrix:auth:fails:{scope_key}", f"alphatrix:auth:cooldown:{scope_key}"

    # Tentar durante a espera nao conta de novo nem aumenta o castigo
    waiting = check_attempt_cooldown(
        scope_key, redis_client=redis_client, now=ts, allow_memory_fallback=allow_memory_fallback
    )
    if waiting > 0:
        answered, count = _on_redis(
            "ler contador 2FA", lambda: int(_decode_redis_text(redis_client.get(count_key)) or 0), **store
        )
        if not answered:
            with _CHALLENGE_LOCK:
                count = _ATTEMPT_STATE.get(scope_key, (0, 0.0, ts))[0]
        return count, waiting

    def count_one_more() -> tuple[int, int]:
        total = int(redis_client.incr(count_key))
        if hasattr(redis_client, "expire"):
            redis_client.expire(count_key, _ATTEMPT_STATE_TTL_SECONDS)
        cooldown = cooldown_seconds_for_failures(total)
        if cooldown > 0:
            redis_client.set(wait_key, f"{ts + cooldown:.3f}", ex=cooldown + 5)
        return total, cooldown

    answered, result = _on_redis("gravar tentativa 2FA", count_one_more, **store)
    if answered:
        return result
    with _CHALLENGE_LOCK:
        if len(_ATTEMPT_STATE) > 4000:
            _ATTEMPT_STATE.clear()
        count, blocked_until, updated_at = _ATTEMPT_STATE.get(scope_key, (0, 0.0, ts))
        if ts - updated_at > _ATTEMPT_STATE_TTL_SECONDS and ts >= blocked_until:
            count = 0
        cooldown = cooldown_seconds_for_failures(count + 1)
        _ATTEMPT_STATE[scope_key] = (count + 1, ts + cooldown if cooldown else 0.0, ts)
        return count + 1, cooldown


def clear_failed_attempts(
    scope_key: str,
    *,
    redis_client: Any | None = None,
    allow_memory_fallback: bool = True,
) -> None:
    """Acertou: a contagem volta a zero."""
    if not scope_key:
        return

    def forget() -> None:
        redis_client.delete(f"alphatrix:auth:fails:{scope_key}")
        redis_client.delete(f"alphatrix:auth:cooldown:{scope_key}")

    answered, _ = _on_redis(
        "limpar bloqueio 2FA", forget, client=redis_client, allow_memory_fallback=allow_memory_fallback
    )
    if not answered:
        with _CHALLENGE_LOCK:
            _ATTEMPT_STATE.pop(scope_key, None)


def reset_all_attempt_locks() -> None:
    """Cada loja nova nos testes comeca sem erros contados."""
    with _CHALLENGE_LOCK:
        _ATTEMPT_STATE.clear()
