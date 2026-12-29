"""Fixtures isoladas exclusivas de teste (nunca importadas em runtime)."""

from __future__ import annotations

from decimal import Decimal
import logging
import secrets
import time
from typing import Any

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import Category, Customer, Inventory, Order, OrderItem, Product, User
from app.services.security import compute_auth_version, create_session_token, encrypt_secret, hash_password
from app.services.totp_service import (
    compute_totp,
    generate_recovery_codes,
    generate_totp_secret,
)

logger = logging.getLogger(__name__)

# Credenciais e segredos 2FA efemeros gerados em runtime exclusivamente para testes
TEST_ADMIN_EMAIL = "admin-test@alphatrix.local"
TEST_SETUP_CODE = f"TESTE-{secrets.token_hex(8)}"
TEST_CUSTOMER_EMAIL = "customer-test@alphatrix.local"
TEST_ADMIN_PASSWORD = f"Adm!{secrets.token_hex(6)}9"
TEST_CUSTOMER_PASSWORD = f"Cli!{secrets.token_hex(6)}9"
TEST_ADMIN_TOTP_SECRET = generate_totp_secret()
TEST_CUSTOMER_TOTP_SECRET = generate_totp_secret()

ADMIN_LOGIN_PAYLOAD: dict[str, str] = {
    "email": TEST_ADMIN_EMAIL,
    "password": TEST_ADMIN_PASSWORD,
}
CUSTOMER_LOGIN_PAYLOAD: dict[str, str] = {
    "email": TEST_CUSTOMER_EMAIL,
    "password": TEST_CUSTOMER_PASSWORD,
}


def get_totp_secret_for_email(email: str) -> str:
    return TEST_ADMIN_TOTP_SECRET if email == TEST_ADMIN_EMAIL else TEST_CUSTOMER_TOTP_SECRET


def get_admin_totp_code(*, step_offset: int = 0) -> str:
    return compute_totp(TEST_ADMIN_TOTP_SECRET, for_time=int(time.time()) + (step_offset * 30))


def get_customer_totp_code(*, step_offset: int = 0) -> str:
    return compute_totp(TEST_CUSTOMER_TOTP_SECRET, for_time=int(time.time()) + (step_offset * 30))


def login_with_2fa(
    client: Any,
    *,
    email: str,
    password: str,
    totp_secret: str | None = None,
    recovery_code: str | None = None,
    step_offset: int | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    """Executa login em 2 etapas (/login + /2fa/verify) compatível com replay protection TOTP."""
    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers=headers,
    )
    if login_resp.status_code != 200:
        return login_resp
    body = login_resp.json()
    if not body.get("requires_2fa"):
        return login_resp

    if recovery_code is not None:
        code = recovery_code
    else:
        secret = body.get("totp_manual_secret") or totp_secret or get_totp_secret_for_email(email)
        if step_offset is None:
            # Guardado no proprio cliente: o id() de um cliente ja descartado pode ser reaproveitado
            offsets = client.__dict__.setdefault("_login_step_offsets", {})
            offset = offsets.get(email, -1)
            offsets[email] = offset + 1
        else:
            offset = step_offset
        # Na virada dos 30 s o codigo do passo anterior ja chegaria vencido
        if 30 - time.time() % 30 < 2:
            time.sleep(2)
        code = compute_totp(secret, for_time=int(time.time()) + (offset * 30))

    return client.post(
        "/api/v1/auth/2fa/verify",
        json={"challenge_token": body["challenge_token"], "code": code},
        headers=headers,
    )


def login_admin_with_2fa(
    client: Any, *, headers: dict[str, str] | None = None, open_settings: bool = True
) -> Any:
    """Entra no painel e abre Configuracoes, como o gestor faz. `open_settings=False` para na porta."""
    response = login_with_2fa(
        client,
        email=TEST_ADMIN_EMAIL,
        password=TEST_ADMIN_PASSWORD,
        totp_secret=TEST_ADMIN_TOTP_SECRET,
        headers=headers,
    )
    if open_settings and response.status_code == 200:
        unlock_settings(client)
    return response


def unlock_settings(client: Any) -> Any:
    """Abre Configuracoes com um codigo real e devolve o passo TOTP a como estava."""
    with client.app.state.db_manager.session_factory() as db:
        admin = db.scalar(select(User).where(User.email == TEST_ADMIN_EMAIL))
        before, admin.totp_last_step = admin.totp_last_step, None
        db.commit()
        response = client.post(
            "/api/v1/admin/website/branding/unlock-2fa", json={"code": get_admin_totp_code()}
        )
        db.refresh(admin)
        admin.totp_last_step = before
        db.commit()
    assert response.status_code == 200, response.text
    return response


def unlock_with_2fa(client: Any, path: str) -> Any:
    """Libera uma aba do painel com 2FA real, sem gastar o passo TOTP dos proximos logins do teste."""

    def _reset_step() -> None:
        with client.app.state.db_manager.session_factory() as db:
            admin = db.scalar(select(User).where(User.email == TEST_ADMIN_EMAIL))
            admin.totp_last_step = None
            db.commit()

    _reset_step()
    response = client.post(path, json={"code": get_admin_totp_code()})
    _reset_step()
    assert response.status_code == 200, response.text
    return response


def unlock_mercadopago(client: Any) -> Any:
    return unlock_with_2fa(client, "/api/v1/admin/integrations/mercadopago/2fa/unlock")


def unlock_security(client: Any) -> Any:
    return unlock_with_2fa(client, "/api/v1/admin/accounts/unlock")


def login_customer_with_2fa(client: Any, *, headers: dict[str, str] | None = None) -> Any:
    return login_with_2fa(
        client,
        email=TEST_CUSTOMER_EMAIL,
        password=TEST_CUSTOMER_PASSWORD,
        totp_secret=TEST_CUSTOMER_TOTP_SECRET,
        headers=headers,
    )


def register_customer_with_2fa(client: Any, payload: dict[str, Any]) -> tuple[Any, Any]:
    """Cria a conta e devolve (cadastro, conta aberta)."""
    reg_resp = client.post("/api/v1/auth/register", json={"phone": "11977776655", **payload})
    if reg_resp.status_code != 201:
        return reg_resp, reg_resp
    # O codigo do WhatsApp tem testes proprios (test_customer_sign_in_code.py); aqui a conta ja abre completa
    settings = client.app.state.settings
    with client.app.state.db_manager.session_factory() as db:
        user = db.scalar(select(User).where(User.email == payload["email"]))
        token = create_session_token(
            user_id=user.id, role=user.role, settings=settings, auth_version=compute_auth_version(user)
        )
    client.cookies.delete(settings.session_cookie_name)
    client.cookies.set(settings.session_cookie_name, token)
    return reg_resp, client.get("/api/v1/auth/me")


def setup_admin_with_2fa(client: Any, payload: dict[str, Any]) -> tuple[Any, Any]:
    setup_resp = client.post("/api/v1/auth/setup-admin", json={"setup_code": TEST_SETUP_CODE, **payload})
    if setup_resp.status_code != 201:
        return setup_resp, setup_resp
    body = setup_resp.json()
    code = compute_totp(body["totp_manual_secret"])
    verify_resp = client.post(
        "/api/v1/auth/2fa/verify",
        json={"challenge_token": body["challenge_token"], "code": code},
    )
    return setup_resp, verify_resp


def get_configured_or_test_api_key() -> SecretStr:
    """Token efemero: teste nunca usa a chave de verdade."""
    return SecretStr(f"env-test-token-{secrets.token_hex(12)}")


def make_redaction_test_token() -> str:
    """Constroi token sintetico em runtime para testar redacao sem literais no codigo."""
    prefix = bytes.fromhex("41497a615379").decode("ascii")
    return f"{prefix}{secrets.token_hex(16)}"


TEST_USERS: list[dict[str, Any]] = [
    {
        "email": TEST_ADMIN_EMAIL,
        "password": TEST_ADMIN_PASSWORD,
        "full_name": "Administrador Teste",
        "role": "admin",
        "customer_profile": None,
    },
    {
        "email": TEST_CUSTOMER_EMAIL,
        "password": TEST_CUSTOMER_PASSWORD,
        "full_name": "Mariana Silva",
        "role": "customer",
        "customer_profile": {
            "phone": "+55 11 98888-7766",
            "address": "Av. Paulista, 1000, Apto 42",
            "city": "São Paulo",
            "state": "SP",
            "postal_code": "01310-100",
        },
    },
]

TEST_CATEGORIES: list[dict[str, str]] = [
    {
        "name": "Cozinha & Café",
        "slug": "cozinha-cafe",
        "description": "Cafeteiras, filtros reutilizáveis e itens práticos para o preparo do café no dia a dia.",
    },
    {
        "name": "Eletro & Cozinha",
        "slug": "eletro-cozinha",
        "description": "Chaleiras elétricas, caçarolas e utilidades resistentes para equipar sua cozinha.",
    },
    {
        "name": "Térmicos & Bebidas",
        "slug": "termicos-bebidas",
        "description": "Garrafas térmicas de alta conservação para café, chá e água na temperatura ideal.",
    },
    {
        "name": "Organização & Casa",
        "slug": "organizacao-casa",
        "description": "Caixas organizadoras com trava e aromatizadores para deixar sua casa organizada e perfumada.",
    },
    {
        "name": "Eletrônicos & Iluminação",
        "slug": "eletronicos-iluminacao",
        "description": "Luminárias LED com sensor e acessórios de áudio para casa, trabalho e lazer.",
    },
]

TEST_PRODUCTS: list[dict[str, Any]] = [
    {
        "sku": "AX-001",
        "name": "Cafeteira Italiana 3 Xícaras",
        "slug": "cafeteira-italiana-3-xicaras",
        "category_slug": "cozinha-cafe",
        "price": Decimal("48.90"),
        "description": "Cafeteira italiana tradicional estilo moka em alumínio polido para preparo rápido de café encorpado no fogão.",
        "specifications": {
            "capacidade": "3 xícaras (150ml)",
            "material": "Alumínio polido",
            "cabo": "Ergonômico antitérmico",
            "compatibilidade": "Fogão a gás e elétrico",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": True,
        "quantity_available": 4,
    },
    {
        "sku": "AX-002",
        "name": "Filtro Permanente para Café",
        "slug": "filtro-permanente-para-cafe",
        "category_slug": "cozinha-cafe",
        "price": Decimal("54.90"),
        "description": "Filtro reutilizável de alta durabilidade para café coado, dispensa filtros de papel e preserva o sabor natural da bebida.",
        "specifications": {
            "tipo": "Filtro permanente reutilizável",
            "material": "Malha fina de longa durabilidade",
            "limpeza": "Lavável em água corrente",
            "indicacao": "Uso diário residencial",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": True,
        "quantity_available": 10,
    },
    {
        "sku": "AX-003",
        "name": "Chaleira Elétrica 2L 127V",
        "slug": "chaleira-eletrica-2l-127v",
        "category_slug": "eletro-cozinha",
        "price": Decimal("82.90"),
        "description": "Chaleira elétrica prática com capacidade para 2 litros, aquecimento rápido e desligamento automático ao ferver.",
        "specifications": {
            "capacidade": "2 Litros",
            "voltagem": "127V",
            "desligamento": "Automático ao atingir fervura",
            "base": "Giratória 360 graus",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": True,
        "quantity_available": 2,
    },
    {
        "sku": "AX-004",
        "name": "Caçarola de Alumínio Polido 24cm 4L Montelar",
        "slug": "cacarola-aluminio-polido-24cm-4l-montelar",
        "category_slug": "eletro-cozinha",
        "price": Decimal("66.90"),
        "description": "Caçarola resistente linha Polida da Montelar com diâmetro de 24cm e 4 litros, ideal para receitas em família.",
        "specifications": {
            "marca": "Montelar",
            "diametro": "24 cm",
            "capacidade": "4 Litros",
            "acabamento": "Alumínio polido",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": False,
        "quantity_available": 3,
    },
    {
        "sku": "AX-005",
        "name": "Garrafa Térmica Serra Preta 1L Nevoar",
        "slug": "garrafa-termica-serra-preta-1l-nevoar",
        "category_slug": "termicos-bebidas",
        "price": Decimal("42.90"),
        "description": "Garrafa térmica Nevoar modelo Serra S100 de 1 litro na cor preta, leve e eficiente para manter café ou chá quentes por horas.",
        "specifications": {
            "marca": "Nevoar",
            "modelo": "Serra S100",
            "capacidade": "1 Litro",
            "cor": "Preto",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": True,
        "quantity_available": 6,
    },
    {
        "sku": "AX-006",
        "name": "Garrafa Térmica Serra Azul 500ml Nevoar",
        "slug": "garrafa-termica-serra-azul-500ml-nevoar",
        "category_slug": "termicos-bebidas",
        "price": Decimal("36.90"),
        "description": "Garrafa térmica compacta Nevoar modelo Serra S050 de 500ml na cor azul, perfeita para mesa de escritório ou viagens.",
        "specifications": {
            "marca": "Nevoar",
            "modelo": "Serra S050",
            "capacidade": "500 ml",
            "cor": "Azul",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": False,
        "quantity_available": 2,
    },
    {
        "sku": "AX-007",
        "name": "Caixa Organizadora 20L com Trava",
        "slug": "caixa-organizadora-20l-com-trava",
        "category_slug": "organizacao-casa",
        "price": Decimal("47.90"),
        "description": "Caixa organizadora espaçosa de 20 litros com tampa reforçada e travas laterais para guardar roupas, documentos e utilidades.",
        "specifications": {
            "capacidade": "20 Litros",
            "fechamento": "Tampa com travas laterais",
            "material": "Polipropileno resistente",
            "empilhavel": "Sim",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": True,
        "quantity_available": 12,
    },
    {
        "sku": "AX-008",
        "name": "Difusor de Ambiente Brisa Clara 250ml Chá Branco",
        "slug": "difusor-ambiente-brisa-clara-250ml-cha-branco",
        "category_slug": "organizacao-casa",
        "price": Decimal("21.90"),
        "description": "Difusor aromático Brisa Clara de 250ml com fragrância suave de Chá Branco para perfumar salas, quartos e escritórios.",
        "specifications": {
            "marca": "Brisa Clara",
            "fragrancia": "Chá Branco",
            "volume": "250 ml",
            "indicacao": "Ambientes internos",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": True,
        "quantity_available": 12,
    },
    {
        "sku": "AX-009",
        "name": "Luminária Solar 30 LEDs com Sensor",
        "slug": "luminaria-solar-30-leds-com-sensor",
        "category_slug": "eletronicos-iluminacao",
        "price": Decimal("28.90"),
        "description": "Luminária econômica com painel solar integrado, 30 LEDs de alto brilho e sensor automático de presença para áreas externas e corredores.",
        "specifications": {
            "leds": "30 LEDs",
            "alimentacao": "Energia solar recarregável",
            "sensor": "Sensor automático de presença",
            "instalacao": "Sem fios",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": False,
        "quantity_available": 3,
    },
    {
        "sku": "AX-010",
        "name": "Fone de Ouvido Sem Fio",
        "slug": "fone-de-ouvido-sem-fio",
        "category_slug": "eletronicos-iluminacao",
        "price": Decimal("59.90"),
        "description": "Fone de ouvido sem fio com conexão Bluetooth estável, design confortável para uso prolongado e áudio nítido no dia a dia.",
        "specifications": {
            "conectividade": "Bluetooth sem fio",
            "microfone": "Integrado para chamadas",
            "design": "Confortável e leve",
            "cor": "Preto",
        },
        "image_url": "/static/images/products/placeholder.svg",
        "is_featured": False,
        "quantity_available": 0,
    },
]


def seed_database(db: Session, settings: Settings) -> dict[str, int]:
    """Popula dados isolados. `settings` e o da app: outra chave deixaria o 2FA ilegivel."""
    created_users = 0
    created_categories = 0
    created_products = 0

    for user_data in TEST_USERS:
        existing_user = db.scalar(select(User).where(User.email == user_data["email"]))
        if existing_user is None:
            totp_secret = get_totp_secret_for_email(user_data["email"])
            _plain_codes, hashed_codes = generate_recovery_codes(count=8)
            user = User(
                email=user_data["email"],
                password_hash=hash_password(user_data["password"]),
                full_name=user_data["full_name"],
                role=user_data["role"],
                is_active=True,
                totp_secret_enc=encrypt_secret(totp_secret, settings),
                totp_verified=True,
                totp_recovery_hashes_json=hashed_codes,
            )
            db.add(user)
            db.flush()
            created_users += 1

            profile = user_data["customer_profile"]
            if profile is not None:
                db.add(
                    Customer(
                        user_id=user.id,
                        name=user.full_name,
                        email=user.email,
                        phone=profile["phone"],
                        address=profile["address"],
                        city=profile["city"],
                        state=profile["state"],
                        postal_code=profile["postal_code"],
                    )
                )

    categories_by_slug: dict[str, Category] = {}
    for cat_data in TEST_CATEGORIES:
        category = db.scalar(select(Category).where(Category.slug == cat_data["slug"]))
        if category is None:
            category = Category(
                name=cat_data["name"],
                slug=cat_data["slug"],
                description=cat_data["description"],
                is_active=True,
            )
            db.add(category)
            db.flush()
            created_categories += 1
        categories_by_slug[cat_data["slug"]] = category

    for prod_data in TEST_PRODUCTS:
        product = db.scalar(select(Product).where(Product.sku == prod_data["sku"]))
        if product is None:
            category = categories_by_slug[prod_data["category_slug"]]
            product = Product(
                sku=prod_data["sku"],
                name=prod_data["name"],
                slug=prod_data["slug"],
                description=prod_data["description"],
                specifications_json=prod_data["specifications"],
                price=prod_data["price"],
                image_url=prod_data["image_url"],
                category_id=category.id,
                is_active=True,
                is_featured=prod_data["is_featured"],
            )
            db.add(product)
            db.flush()

            db.add(
                Inventory(
                    product_id=product.id,
                    quantity_available=prod_data["quantity_available"],
                    quantity_reserved=0,
                    min_stock_level=3,
                    warehouse_location="Matriz-Principal",
                )
            )
            created_products += 1

    db.commit()
    summary = {
        "created_users": created_users,
        "created_categories": created_categories,
        "created_products": created_products,
    }
    if any(summary.values()):
        logger.info("Test seed fixture applied: %s", summary)
    return summary


def seed_verified_order(
    db: Session,
    *,
    order_number: str,
    customer_name: str,
    customer_phone: str,
    product_sku: str = "AX-001",
    payment_method: str = "PIX",
    payment_status: str = "paid",
    order_status: str = "confirmed",
    quantity: int = 1,
) -> Order:
    """Cria pedido real pago/confirmado vinculado a cliente e item para testes de troca."""
    customer_user = db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL))
    if customer_user is None:
        raise RuntimeError("seed_database deve ser chamado antes de seed_verified_order")

    product = db.scalar(select(Product).where(Product.sku == product_sku.upper()))
    if product is None:
        raise RuntimeError(f"Produto '{product_sku}' não encontrado para seed_verified_order")

    existing = db.scalar(select(Order).where(Order.order_number == order_number.strip().upper()))
    if existing is not None:
        return existing

    buyer_customer = Customer(
        user_id=None,
        name=customer_name,
        email=f"buyer-{secrets.token_hex(4)}@alphatrix.local",
        phone=customer_phone,
        address="Av. Paulista, 1500",
    )
    db.add(buyer_customer)
    db.flush()

    unit_price = Decimal(product.price).quantize(Decimal("0.01"))
    line_total = (unit_price * quantity).quantize(Decimal("0.01"))
    order = Order(
        order_number=order_number.strip().upper(),
        user_id=customer_user.id,
        customer_id=buyer_customer.id,
        status=order_status,
        subtotal=line_total,
        shipping_fee=Decimal("0.00"),
        total_amount=line_total,
        shipping_address="Av. Paulista, 1500",
        payment_method=payment_method,
        payment_status=payment_status,
        notes=f"Cliente: {customer_name} | Telefone: {customer_phone} | Pagamento: {payment_method}",
    )
    db.add(order)
    db.flush()
    db.add(
        OrderItem(
            order_id=order.id,
            product_id=product.id,
            product_name=product.name,
            product_sku=product.sku,
            quantity=quantity,
            unit_price=unit_price,
            line_total=line_total,
        )
    )
    db.commit()
    db.refresh(order)
    return order


class FakeRedisLockoutClient:
    """Stub thread-safe de Redis para testar bloqueio 2FA compartilhado entre multiplos workers."""

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._store: dict[str, tuple[str, float | None]] = {}

    def _evict_if_expired(self, key: str) -> None:
        item = self._store.get(key)
        if item is not None and item[1] is not None and time.time() >= item[1]:
            self._store.pop(key, None)

    def ping(self) -> bool:
        return True

    def get(self, key: str) -> str | None:
        with self._lock:
            self._evict_if_expired(key)
            item = self._store.get(key)
            return item[0] if item is not None else None

    def set(self, key: str, value: Any, ex: int | None = None) -> bool:
        with self._lock:
            exp = (time.time() + float(ex)) if ex is not None else None
            self._store[key] = (str(value), exp)
            return True

    def setex(self, key: str, ttl: int, value: Any) -> bool:
        return self.set(key, value, ex=ttl)

    def incr(self, key: str) -> int:
        with self._lock:
            self._evict_if_expired(key)
            item = self._store.get(key)
            current = int(item[0]) if item is not None else 0
            new_val = current + 1
            exp = item[1] if item is not None else None
            self._store[key] = (str(new_val), exp)
            return new_val

    def expire(self, key: str, ttl: int) -> bool:
        with self._lock:
            self._evict_if_expired(key)
            item = self._store.get(key)
            if item is None:
                return False
            self._store[key] = (item[0], time.time() + float(ttl))
            return True

    def delete(self, *keys: str) -> int:
        with self._lock:
            removed = 0
            for key in keys:
                if key in self._store:
                    self._store.pop(key, None)
                    removed += 1
            return removed

    def ttl(self, key: str) -> int:
        with self._lock:
            self._evict_if_expired(key)
            item = self._store.get(key)
            if item is None:
                return -2
            if item[1] is None:
                return -1
            return max(0, int(item[1] - time.time()))
