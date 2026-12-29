# Instalação em VPS do Cliente — ALPHATRIX Retail Edition

Cada cliente possui instalação independente, banco de dados isolado, fotos no próprio servidor e credenciais próprias (sem dependência de nuvem centralizada do desenvolvedor).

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
```

Crie o arquivo de configuração. O script gera todas as senhas e não sobrescreve um arquivo que já existe:

```bash
python3 scripts/create_prod_env.py loja.cliente.com.br
```

Crie a chave de criptografia antes de subir (veja o fim desta página) e complete em `deploy/.env.prod`:
- `PAYMENT_OWNER_EMAIL` e os dados `SMTP_*`, para os alertas ao dono
- `MERCADOPAGO_*`, de uma aplicação exclusiva deste cliente
- `GOOGLE_API_KEY` é opcional aqui: a chave do Gemini também pode ser salva em **Configurações > IA**

## 3. Subir a Stack de Produção

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod up -d --build
```

Se este cliente optar por usar o adaptador opcional **Wuzapi**:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod --profile wuzapi up -d --build
```

> **Execução local / sem Docker (Windows, Linux ou macOS):** se o Docker não subir ou não estiver instalado no ambiente, execute `.venv/bin/python scripts/start_server.py` (ou `.venv/bin/python scripts/run_wuzapi.py --install-only` após `pip install -r requirements.txt`). O bootstrap em Python baixa automaticamente o **Go portátil oficial** (`go.dev`, com validação SHA-256) e compila o binário nativo do `asternic/wuzapi` (`CGO_ENABLED=0`) em `data/wuzapi/`.

O serviço `migrate` executa `alembic upgrade head` antes de o `app` e o `worker` ligarem, e o serviço `caddy` provisiona TLS/HTTPS automático para `APP_DOMAIN`.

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
1. Acesse `https://loja.seudominio.com.br/admin/login`, informe o **código de instalação** (`ADMIN_SETUP_CODE` em `deploy/.env.prod`), crie o administrador e ative o **2FA TOTP** no aplicativo autenticador.
2. No painel `/admin` -> **Website Manager**, personalize nome da loja, limite da vitrine (`1..100`) e aplique um tema inicial (`variedades`, `calcados`, `eletronicos`).
3. Em **Staff & Vínculos**, vincule os números E.164 dos gestores autorizados (`POST /api/v1/admin/staff/whatsapp-binding`) para liberar comandos e aprovações pelo WhatsApp.
4. No painel Meta Developers, configure o Webhook para `https://loja.seudominio.com.br/api/v1/webhooks/meta-whatsapp` usando exatamente `META_WHATSAPP_VERIFY_TOKEN` e `META_WHATSAPP_APP_SECRET`.

## Chave de criptografia dos segredos

Tokens de pagamento e segredos de 2FA ficam cifrados no banco. Guarde a chave em um arquivo próprio, exclusivo deste cliente:

```bash
mkdir -p deploy/secrets && chmod 700 deploy
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod run --rm --no-deps app python -m app.core.encryption_keys generate > deploy/secrets/data_encryption_keys
```

Em `deploy/.env.prod`, defina `DATA_ENCRYPTION_KEYS_FILE="/run/alphatrix-secrets/data_encryption_keys"`, suba a stack e regrave o que já existia:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod exec app python -m app.core.encryption_keys reencrypt
```

Esse comando encerra as sessões abertas e cancela uma troca de conta do Mercado Pago que esteja em carência.

- **Backup:** guarde uma cópia da chave fora do servidor e separada do backup do banco. Sem ela, os segredos não podem ser recuperados. A cópia externa ([BACKUP_RESTORE.md](BACKUP_RESTORE.md)) já leva essa chave, cifrada com a `OFFSITE_BACKUP_KEY`.
- **Rotação:** coloque a chave nova na primeira linha, mantenha a antiga na segunda, reinicie `app` e `worker`, rode `reencrypt` e só então remova a antiga.

## Atualizar a loja

Faça um backup, traga a versão nova e suba. O `migrate` atualiza o banco antes de a loja voltar:

```bash
./scripts/backup_postgres.sh
```

```bash
git pull
```

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod up -d --build
```

Se a loja foi instalada antes de o banco ter um usuário próprio para ela, crie esse usuário uma vez. Em `deploy/.env.prod`, preencha `POSTGRES_APP_USER="alphatrix_app"` e uma senha nova em `POSTGRES_APP_PASSWORD`, e troque o usuário e a senha da `DATABASE_URL` por eles. Suba o banco, rode o comando e depois suba o resto:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod up -d postgres
```

```bash
docker exec alphatrix-postgres sh /docker-entrypoint-initdb.d/10-app-user.sh
```

Confira `/health` e o cartão **Saúde do sistema** em Configurações > Segurança e sistema. Se algo der errado, volte para a versão anterior do Git e restaure o backup ([BACKUP_RESTORE.md](BACKUP_RESTORE.md)).

**Outros guias:** [comandos e recuperação de acesso](../../docs/OPERATIONS.md) · [Mercado Pago](../../docs/MERCADOPAGO_SANDBOX.md) · [backup](BACKUP_RESTORE.md)

## Ordem sugerida para o dia da instalação

1. Antes do dia: domínio apontado, servidor criado, aplicação do Mercado Pago e chave do Gemini em mãos.
2. Firewall com só as portas 22, 80 e 443 abertas, e acesso SSH por chave.
3. Docker, clone, `create_prod_env.py`, chave de criptografia e subida da loja.
4. Primeiro acesso ao Admin, com o código de instalação, e 2FA do dono.
5. Dados da loja em Website, conexão do Mercado Pago e chave do Gemini.
6. Uma compra de teste, do carrinho ao estorno.
7. WhatsApp por último, com o número da loja.
8. Cópia externa do backup ligada e primeiro envio feito ([BACKUP_RESTORE.md](BACKUP_RESTORE.md), seção 0.1), com a `OFFSITE_BACKUP_KEY` guardada fora do servidor.
