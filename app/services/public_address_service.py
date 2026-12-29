"""Endereco da loja na internet, usado nos links das mensagens.

Fica separado do cadastro da loja porque so muda com o 2FA do Website: quem troca o endereco troca
os links que clientes e entregadores recebem.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import User
from app.exceptions import DomainValidationError
from app.services.panel_settings_service import get_panel_setting, set_panel_setting

SETTING_KEY = "public_address"
_DEFAULTS: dict[str, Any] = {"url": ""}
_DOMAIN_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})")
_INVALID = "Domínio inválido. Escreva só o endereço do site, como sualoja.com.br."


def is_local_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def normalize_public_address(raw: str, *, allow_local: bool) -> str:
    """'Loja.com.br/' -> 'https://loja.com.br'. Vazio continua vazio."""
    text = raw.strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"//{text}"
    try:
        parts = urlsplit(text)
        port = parts.port
        host = (parts.hostname or "").encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError) as exc:
        raise DomainValidationError(_INVALID) from exc
    if (
        parts.scheme not in {"", "http", "https"}
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
        or "@" in parts.netloc
        or re.search(r"\s", text)
    ):
        raise DomainValidationError(_INVALID)
    suffix = f":{port}" if port else ""
    if is_local_host(host):
        if not allow_local:
            raise DomainValidationError("Este endereço só abre no computador da loja. Informe o domínio do site.")
        return f"http://{host}{suffix}"
    if not _DOMAIN_RE.fullmatch(host):
        raise DomainValidationError(_INVALID)
    return f"https://{host}{suffix}"


def _installed_address(settings: Settings) -> str:
    """Em producao o servidor so responde no dominio da instalacao; outro daria link quebrado."""
    domain = (settings.app_domain or "").strip().rstrip("/")
    return f"https://{domain}" if settings.app_env == "production" and domain else ""


def public_base_url(db: Session, settings: Settings) -> str | None:
    """Endereco para links enviados por mensagem; None enquanto nao houver um."""
    return (
        _installed_address(settings)
        or get_panel_setting(db, SETTING_KEY, _DEFAULTS)["url"]
        or (settings.public_base_url or "").strip().rstrip("/")
        or None
    )


def describe_public_address(db: Session, settings: Settings) -> dict[str, Any]:
    """O que a tela mostra: o endereco em uso e se ele veio da instalacao do servidor."""
    return {"url": public_base_url(db, settings) or "", "locked": bool(_installed_address(settings))}


def save_public_address(
    db: Session, settings: Settings, *, raw: str, actor: User | None, request_id: str | None = None
) -> None:
    """Grava o endereco e registra a troca. Nao faz commit."""
    current = describe_public_address(db, settings)
    if current["locked"]:
        return
    url = normalize_public_address(raw, allow_local=settings.app_env != "production")
    if url == current["url"]:
        return
    set_panel_setting(db, SETTING_KEY, {"url": url}, actor=actor)
    record_audit_log(
        db,
        action="store.public_address_updated",
        entity_type="app_setting",
        entity_id=SETTING_KEY,
        actor_user=actor,
        before_data={"url": current["url"]},
        after_data={"url": url},
        request_id=request_id,
    )
