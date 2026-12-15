"""Fixtures isoladas exclusivas de teste (nunca importadas em runtime)."""

from __future__ import annotations

from decimal import Decimal
import logging
import secrets
from typing import Any

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database.models import Category, Customer, Inventory, Product, User
from app.services.security import hash_password

logger = logging.getLogger(__name__)

# Credenciais efemeras geradas em tempo de execucao exclusivamente para os testes
TEST_ADMIN_EMAIL = "admin-test@akitem.local"
TEST_CUSTOMER_EMAIL = "customer-test@akitem.local"
TEST_ADMIN_PASSWORD = f"Adm!{secrets.token_hex(6)}9"
TEST_CUSTOMER_PASSWORD = f"Cli!{secrets.token_hex(6)}9"

ADMIN_LOGIN_PAYLOAD: dict[str, str] = {
    "email": TEST_ADMIN_EMAIL,
    "password": TEST_ADMIN_PASSWORD,
}
CUSTOMER_LOGIN_PAYLOAD: dict[str, str] = {
    "email": TEST_CUSTOMER_EMAIL,
    "password": TEST_CUSTOMER_PASSWORD,
}


def get_configured_or_test_api_key() -> SecretStr:
    """Le GOOGLE_API_KEY do .env quando configurada; senao gera token efemero de teste."""
    env_key = get_settings().google_api_key
    if env_key is not None and env_key.get_secret_value().strip():
        return env_key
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
        "sku": "AKI-001",
        "name": "Cafeteira Italiana 3 Xícaras",
        "slug": "cafeteira-italiana-3-xicaras",
        "category_slug": "cozinha-cafe",
        "price": Decimal("46.50"),
        "description": "Cafeteira italiana tradicional estilo moka em alumínio polido para preparo rápido de café encorpado no fogão.",
        "specifications": {
            "capacidade": "3 xícaras (150ml)",
            "material": "Alumínio polido",
            "cabo": "Ergonômico antitérmico",
            "compatibilidade": "Fogão a gás e elétrico",
        },
        "image_url": "/static/images/products/cafeteira-italiana-3-xicaras.png",
        "is_featured": True,
        "quantity_available": 4,
    },
    {
        "sku": "AKI-002",
        "name": "Filtro para Café Longa Vida",
        "slug": "filtro-para-cafe-longa-vida",
        "category_slug": "cozinha-cafe",
        "price": Decimal("51.00"),
        "description": "Filtro reutilizável de alta durabilidade para café coado, dispensa filtros de papel e preserva o sabor natural da bebida.",
        "specifications": {
            "tipo": "Filtro permanente reutilizável",
            "material": "Malha fina de longa durabilidade",
            "limpeza": "Lavável em água corrente",
            "indicacao": "Uso diário residencial",
        },
        "image_url": "/static/images/products/filtro-para-cafe-longa-vida.png",
        "is_featured": True,
        "quantity_available": 10,
    },
    {
        "sku": "AKI-003",
        "name": "Chaleira Elétrica 2L 127V",
        "slug": "chaleira-eletrica-2l-127v",
        "category_slug": "eletro-cozinha",
        "price": Decimal("77.50"),
        "description": "Chaleira elétrica prática com capacidade para 2 litros, aquecimento rápido e desligamento automático ao ferver.",
        "specifications": {
            "capacidade": "2 Litros",
            "voltagem": "127V",
            "desligamento": "Automático ao atingir fervura",
            "base": "Giratória 360 graus",
        },
        "image_url": "/static/images/products/chaleira-eletrica-2l-127v.png",
        "is_featured": True,
        "quantity_available": 2,
    },
    {
        "sku": "AKI-004",
        "name": "Caçarola de Alumínio 24 Home Polido 4L Erca",
        "slug": "cacarola-aluminio-24-home-polido-4l-erca",
        "category_slug": "eletro-cozinha",
        "price": Decimal("61.00"),
        "description": "Caçarola resistente linha Home Polido da Erca Alumínio com diâmetro de 24cm e 4 litros, ideal para receitas em família.",
        "specifications": {
            "marca": "Erca Alumínio",
            "diametro": "24 cm",
            "capacidade": "4 Litros",
            "acabamento": "Alumínio polido",
        },
        "image_url": "/static/images/products/cacarola-aluminio-24-home-polido-4l-erca.png",
        "is_featured": False,
        "quantity_available": 3,
    },
    {
        "sku": "AKI-005",
        "name": "Garrafa Térmica Roma Preta 1L Unitermi",
        "slug": "garrafa-termica-roma-preta-1l-unitermi",
        "category_slug": "termicos-bebidas",
        "price": Decimal("39.50"),
        "description": "Garrafa térmica Unitermi modelo Roma 84001 de 1 litro na cor preta, leve e eficiente para manter café ou chá quentes por horas.",
        "specifications": {
            "marca": "Unitermi",
            "modelo": "Roma 84001",
            "capacidade": "1 Litro",
            "cor": "Preto",
        },
        "image_url": "/static/images/products/garrafa-termica-roma-preta-1l-unitermi.png",
        "is_featured": True,
        "quantity_available": 6,
    },
    {
        "sku": "AKI-006",
        "name": "Garrafa Térmica Roma Azul 500ml Unitermi",
        "slug": "garrafa-termica-roma-azul-500ml-unitermi",
        "category_slug": "termicos-bebidas",
        "price": Decimal("34.50"),
        "description": "Garrafa térmica compacta Unitermi modelo Roma 88002 de 500ml na cor azul, perfeita para mesa de escritório ou viagens.",
        "specifications": {
            "marca": "Unitermi",
            "modelo": "Roma 88002",
            "capacidade": "500 ml",
            "cor": "Azul",
        },
        "image_url": "/static/images/products/garrafa-termica-roma-azul-500ml-unitermi.png",
        "is_featured": False,
        "quantity_available": 2,
    },
    {
        "sku": "AKI-007",
        "name": "Caixa Organizadora 20L com Trava",
        "slug": "caixa-organizadora-20l-com-trava",
        "category_slug": "organizacao-casa",
        "price": Decimal("45.00"),
        "description": "Caixa organizadora espaçosa de 20 litros com tampa reforçada e travas laterais para guardar roupas, documentos e utilidades.",
        "specifications": {
            "capacidade": "20 Litros",
            "fechamento": "Tampa com travas laterais",
            "material": "Polipropileno resistente",
            "empilhavel": "Sim",
        },
        "image_url": "/static/images/products/caixa-organizadora-20l-com-trava.png",
        "is_featured": True,
        "quantity_available": 12,
    },
    {
        "sku": "AKI-008",
        "name": "Difusor de Ambiente Lualle Premium 250ml Chá Branco",
        "slug": "difusor-ambiente-lualle-premium-250ml-cha-branco",
        "category_slug": "organizacao-casa",
        "price": Decimal("19.50"),
        "description": "Difusor aromático Lualle Premium de 250ml com fragrância suave de Chá Branco para perfumar salas, quartos e escritórios.",
        "specifications": {
            "marca": "Lualle Premium",
            "fragrancia": "Chá Branco",
            "volume": "250 ml",
            "indicacao": "Ambientes internos",
        },
        "image_url": "/static/images/products/difusor-ambiente-lualle-premium-250ml-cha-branco.png",
        "is_featured": True,
        "quantity_available": 12,
    },
    {
        "sku": "AKI-009",
        "name": "Luminária Solar 30 LEDs com Sensor",
        "slug": "luminaria-solar-30-leds-com-sensor",
        "category_slug": "eletronicos-iluminacao",
        "price": Decimal("27.00"),
        "description": "Luminária econômica com painel solar integrado, 30 LEDs de alto brilho e sensor automático de presença para áreas externas e corredores.",
        "specifications": {
            "leds": "30 LEDs",
            "alimentacao": "Energia solar recarregável",
            "sensor": "Sensor automático de presença",
            "instalacao": "Sem fios",
        },
        "image_url": "/static/images/products/luminaria-solar-30-leds-com-sensor.png",
        "is_featured": False,
        "quantity_available": 3,
    },
    {
        "sku": "AKI-010",
        "name": "Fone de Ouvido Sem Fio",
        "slug": "fone-de-ouvido-sem-fio",
        "category_slug": "eletronicos-iluminacao",
        "price": Decimal("57.00"),
        "description": "Fone de ouvido sem fio com conexão Bluetooth estável, design confortável para uso prolongado e áudio nítido no dia a dia.",
        "specifications": {
            "conectividade": "Bluetooth sem fio",
            "microfone": "Integrado para chamadas",
            "design": "Confortável e leve",
            "cor": "Preto",
        },
        "image_url": "/static/images/products/fone-de-ouvido-sem-fio.png",
        "is_featured": False,
        "quantity_available": 0,
    },
]


def seed_database(db: Session) -> dict[str, int]:
    """Popula dados isolados em memoria/SQLite apenas durante a suíte de testes."""
    created_users = 0
    created_categories = 0
    created_products = 0

    for user_data in TEST_USERS:
        existing_user = db.scalar(select(User).where(User.email == user_data["email"]))
        if existing_user is None:
            user = User(
                email=user_data["email"],
                password_hash=hash_password(user_data["password"]),
                full_name=user_data["full_name"],
                role=user_data["role"],
                is_active=True,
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
