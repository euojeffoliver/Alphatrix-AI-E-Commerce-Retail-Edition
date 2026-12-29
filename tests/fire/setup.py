"""Configuracao da loja de teste: pasta propria, chaves inventadas e nenhum acesso real."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import Path

import dotenv

# O .env desta maquina tem acessos reais. O bloqueio vem antes de importar `app`
dotenv.load_dotenv = lambda *_args, **_kwargs: False
SECRET = "chave-so-do-teste-de-fogo-com-mais-de-32-caracteres"
for _name in list(os.environ):
    if _name.upper().startswith((
        "WUZAPI_", "WHATSAPP_", "META_", "MERCADOPAGO_", "GOOGLE_", "OPENAI_", "ANTHROPIC_", "GROQ_", "OPENROUTER_", "MISTRAL_",
        "DATABASE_", "REDIS_", "SMTP_", "S3_", "INSTAGRAM_", "EVOLUTION_", "OFFSITE_",
    )):
        del os.environ[_name]
os.environ["SECRET_KEY"] = SECRET

from app.config import Settings, get_settings  # noqa: E402

Settings.model_config["env_file"] = None
get_settings.cache_clear()

from pydantic import SecretStr  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from app.database.base import utc_now  # noqa: E402
from app.database.models import (  # noqa: E402
    Category,
    Inventory,
    MercadoPagoConnection,
    NotificationRecipient,
    Product,
    User,
    WuzapiConfig,
)
from app.database.session import DatabaseManager, create_database_manager  # noqa: E402
from app.services.security import (  # noqa: E402
    compute_auth_version,
    create_session_token,
    encrypt_secret,
    hash_password,
)
from app.services.totp_service import generate_totp_secret  # noqa: E402

STORE_PORT, WORLD_PORT = 8021, 8031
STORE, WORLD = f"http://127.0.0.1:{STORE_PORT}", f"http://127.0.0.1:{WORLD_PORT}"
HOOK_SECRET, WA_SECRET = "assinatura-do-teste-de-fogo", "whatsapp-do-teste-de-fogo"
SELLER = "501"
STAFF_PHONE, COURIER_PHONE = "5511900000001", "5511900000002"
# O gestor de cada setor: troca, recebimento e estoque baixo, e pedido de atendente
SECTOR_PHONES = {"exchange": "5511900000003", "delivery_manager": "5511900000004", "human_handoff": "5511900000005"}
PASSWORD = "Teste-de-fogo!9"
# Todo produto tem este nome, para achar vazamento na mensagem do entregador
PRODUCT_WORD = "Item de Carga"
ORDER_TTL_MINUTES = 30


def fire_settings(folder: Path) -> Settings:
    """`FIRE_DATABASE_URL` troca o SQLite por outro banco, desde que o nome dele diga que e de teste."""
    url = os.environ.get("FIRE_DATABASE_URL") or f"sqlite:///{folder / 'fire.db'}"
    if "fire" not in str(make_url(url).database or ""):
        raise SystemExit("O nome do banco precisa ter 'fire': este teste enche e bagunca o banco.")
    settings = Settings(
        _env_file=None,
        app_env="development",
        debug=False,
        log_level="WARNING",
        database_url=url,
        redis_url=None,
        google_api_key=None,
        data_dir=folder,
        documents_dir=folder / "documents",
        vector_store_dir=folder / "vectors",
        uploads_dir=folder / "uploads",
        trusted_proxy_headers=True,
        mercadopago_webhook_secret=SecretStr(HOOK_SECRET),
        mercadopago_order_ttl_minutes=ORDER_TTL_MINUTES,
        # Um dia de loja cabe em minutos: o intervalo dos avisos encolhe junto
        notice_gap_min_seconds=0.02,
        notice_gap_max_seconds=0.04,
    )
    settings.public_base_url = STORE
    return settings


@dataclass(frozen=True)
class Shopper:
    id: int
    email: str
    phone: str
    totp: str
    token: str
    ip: str


@dataclass(frozen=True)
class Item:
    id: int
    slug: str
    stock: int


@dataclass(frozen=True)
class Seeded:
    settings: Settings
    db: DatabaseManager
    shoppers: list[Shopper]
    admin: Shopper
    items: list[Item]
    last_item: Item


def seed(folder: Path, *, shoppers: int, products: int = 300, stock: int = 200) -> Seeded:
    settings = fire_settings(folder)
    manager = create_database_manager(settings)
    manager.init_db(auto_create=True)
    with manager.session_factory() as db:
        if db.scalar(select(User.id).limit(1)):
            raise SystemExit("O banco do teste ja tem dados. Use um banco vazio.")
        password = hash_password(PASSWORD)

        def person(n: int, role: str) -> tuple[User, str]:
            secret = generate_totp_secret()
            user = User(
                email=f"{role}{n}@fire.local", password_hash=password, full_name=f"Cliente {n}", role=role,
                is_active=True, totp_secret_enc=encrypt_secret(secret, settings), totp_verified=True,
                phone=f"55119{70000000 + n}", phone_verified_at=utc_now(),
            )
            db.add(user)
            return user, secret

        people = [person(0, "admin")] + [person(n, "customer") for n in range(1, shoppers + 1)]
        category = Category(name="Carga", slug="carga", description="Produtos do teste", is_active=True)
        db.add(category)
        db.flush()
        rows = []
        for n in range(products + 1):
            last = n == products
            rows.append(Product(
                sku=f"FIRE-{n:04d}", name=f"{PRODUCT_WORD} {n:04d}", slug=f"item-de-carga-{n:04d}",
                description="Produto criado para o teste de fogo.", specifications_json={},
                price=Decimal("9.90") + n % 90, image_url="/static/images/products/placeholder.svg",
                category_id=category.id, is_active=True, is_featured=n < 12,
            ))
            db.add(rows[-1])
            db.flush()
            db.add(Inventory(
                product_id=rows[-1].id, quantity_available=0 if last else stock, quantity_reserved=0,
                min_stock_level=3, warehouse_location="Teste",
            ))
        db.add(MercadoPagoConnection(
            connection_mode="production_token", mp_user_id=SELLER, sandbox_enabled=False,
            access_token_enc=encrypt_secret("APP_USR-de-mentira", settings),
        ))
        db.add(WuzapiConfig(
            base_url=WORLD, user_token_enc=encrypt_secret("token-de-mentira", settings),
            webhook_secret_enc=encrypt_secret(WA_SECRET, settings), connected=True, logged_in=True,
        ))
        db.add(NotificationRecipient(
            event_type="sales_reservation", recipient_name="Vendas", whatsapp_phone=STAFF_PHONE, is_active=True
        ))
        db.add(NotificationRecipient(
            event_type="courier", recipient_name="Entrega", whatsapp_phone=COURIER_PHONE, is_active=True
        ))
        db.add_all(
            NotificationRecipient(event_type=sector, recipient_name="Gestor", whatsapp_phone=phone, is_active=True)
            for sector, phone in SECTOR_PHONES.items()
        )
        db.commit()
        ready = [
            Shopper(
                id=user.id, email=user.email, phone=str(user.phone), totp=secret,
                token=create_session_token(
                    user_id=user.id, role=user.role, settings=settings, auth_version=compute_auth_version(user)
                ),
                ip=f"10.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}",
            )
            for n, (user, secret) in enumerate(people, start=1)
        ]
        items = [Item(p.id, p.slug, 0 if p is rows[-1] else stock) for p in rows]
    return Seeded(settings, manager, ready[1:], ready[0], items[:-1], items[-1])
