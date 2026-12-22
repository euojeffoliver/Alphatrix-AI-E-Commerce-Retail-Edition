# Instalação em VPS do Cliente — ALPHATRIX Retail Edition

Cada cliente possui instalação independente, banco de dados isolado, armazenamento de objetos próprio e credenciais próprias (sem dependência de nuvem centralizada do desenvolvedor).

## 1. Requisitos Mínimos de VPS
- **Sistema:** Ubuntu 22.04+ ou Debian 12+ (2 vCPUs, 4 GB RAM, 30 GB SSD).
- **Software:** Docker Engine + Docker Compose v2.
- **Rede / DNS:** Domínio apontado (`Registro A`) para o IP público da VPS com portas `80` e `443` liberadas no firewall (UFW).
- **Credenciais do cliente:**
  - Chave da API Google Gemini (`GOOGLE_API_KEY`).
  - Conta Meta WhatsApp Cloud API (`META_WHATSAPP_*`) ou instância Wuzapi opcional.

## 2. Preparação do Ambiente

```bash
git clone https://github.com/euojeffoliver/Alphatrix-AI-E-Commerce-Retail-Edition.git
cd Alphatrix-AI-E-Commerce-Retail-Edition
cp deploy/.env.prod.example deploy/.env.prod
```

Gere segredos fortes e preencha `deploy/.env.prod`:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Configure obrigatoriamente em `deploy/.env.prod`:
- `APP_DOMAIN` (ex.: `loja.cliente.com.br`)
- `SECRET_KEY` (mínimo 32 caracteres aleatórios)
- `POSTGRES_PASSWORD` e `DATABASE_URL` correspondentes
- `REDIS_PASSWORD` e `REDIS_URL` correspondentes
- `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_BUCKET`
- `GOOGLE_API_KEY` (Gemini + Nano Banana)
- Credenciais Meta WhatsApp (`WHATSAPP_PROVIDER="meta_cloud"`, `META_WHATSAPP_TOKEN`, `META_WHATSAPP_PHONE_NUMBER_ID`, `META_WHATSAPP_APP_SECRET`, `META_WHATSAPP_VERIFY_TOKEN`)

## 3. Subir a Stack de Produção

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod up -d --build
```

Se este cliente optar por usar o adaptador opcional **Wuzapi**:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod --profile wuzapi up -d --build
```

> **Execução local / sem Docker (Windows, Linux ou macOS):** se o Docker não subir ou não estiver instalado no ambiente, execute `.venv/bin/python scripts/start_server.py` (ou `.venv/bin/python scripts/run_wuzapi.py --install-only` após `pip install -r requirements.txt`). O bootstrap em Python baixa automaticamente o **Go portátil oficial** (`go.dev`, com validação SHA-256) e compila o binário nativo do `asternic/wuzapi` (`CGO_ENABLED=0`) em `data/wuzapi/`.

O contêiner `app` executa automaticamente `alembic upgrade head` antes de iniciar o `uvicorn`, e o serviço `caddy` provisiona TLS/HTTPS automático para `APP_DOMAIN`.

## 4. Verificação Inicial

```bash
curl -fsS https://loja.seudominio.com.br/health
```

Verifique no JSON retornado:
- `"status": "healthy"`
- `components.database.status == "healthy"` (`postgresql`)
- `components.redis.status == "healthy"`
- `components.object_storage.status == "healthy"`
- `components.worker.status == "healthy"` (`alive: true`)

## 5. Configuração Pós-Instalação
1. Acesse `https://loja.seudominio.com.br/admin/login`, conclua a configuração do administrador inicial e ative o **2FA TOTP** no aplicativo autenticador.
2. No painel `/admin` -> **Website Manager**, personalize nome da loja, limite da vitrine (`1..100`) e aplique um tema inicial (`variedades`, `calcados`, `eletronicos`).
3. Em **Staff & Vínculos**, vincule os números E.164 dos gestores autorizados (`POST /api/v1/admin/staff/whatsapp-binding`) para liberar comandos e aprovações pelo WhatsApp.
4. No painel Meta Developers, configure o Webhook para `https://loja.seudominio.com.br/api/v1/webhooks/meta-whatsapp` usando exatamente `META_WHATSAPP_VERIFY_TOKEN` e `META_WHATSAPP_APP_SECRET`.
