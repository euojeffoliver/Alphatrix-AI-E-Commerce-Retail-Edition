# Backup e Restauração — ALPHATRIX Retail Edition

## 0. Backup automático

A própria loja faz um backup do banco por dia, depois das 3h, em `/app/data/backups` (volume `alphatrix_app_data`), e guarda os últimos 14 (`BACKUP_KEEP_DAYS`). O último aparece em **Configurações > Segurança e sistema**, no cartão **Saúde do sistema**.

Esse backup fica no mesmo servidor. Ligue também a cópia externa, abaixo: sem ela, perder o disco é perder a loja e o backup juntos.

## 0.1 Cópia fora do servidor

Logo depois do backup diário, a loja envia uma cópia para um armazenamento compatível com S3 (Cloudflare R2, Backblaze B2, AWS S3 e outros).

- **O que vai:** o banco, as imagens, os PDFs e as chaves de criptografia da loja. Imagens e PDFs sobem uma vez só.
- **O que não vai:** o índice de busca dos PDFs (a loja lê os PDFs de novo), os logs, a conexão do WhatsApp por QR Code (é preciso escanear de novo) e o `deploy/.env.prod`.
- **Proteção:** tudo é cifrado no servidor antes de sair (AES-256-GCM). Quem entrar no armazenamento sem a `OFFSITE_BACKUP_KEY` não lê nada, nem os nomes dos arquivos.
- **Conferência:** depois de cada envio, a loja baixa o banco de volta e compara com o original.
- **Se falhar:** tenta de novo a cada hora e mostra o motivo no painel. Depois de 2 dias sem cópia, avisa o dono uma vez por dia.

### Ligar

1. No serviço de armazenamento, crie um **bucket privado, só deste cliente**, e uma chave de acesso que só enxergue esse bucket.
2. Ative a trava contra exclusão do bucket por alguns dias, se o serviço tiver ("bucket lock" ou "object lock"). Ela protege as cópias se alguém invadir o servidor. Use um prazo menor que o número de dias de `OFFSITE_BACKUP_KEEP`.
3. Preencha em `deploy/.env.prod`, direto no servidor:

| Campo | O que colocar |
|---|---|
| `OFFSITE_BACKUP_ENDPOINT_URL` | Endereço S3 mostrado pelo serviço. Na AWS, deixe vazio |
| `OFFSITE_BACKUP_REGION` | `auto` no R2. Nos outros, a região do bucket |
| `OFFSITE_BACKUP_BUCKET` | Nome do bucket |
| `OFFSITE_BACKUP_ACCESS_KEY` e `OFFSITE_BACKUP_SECRET_KEY` | A chave de acesso criada no passo 1 |
| `OFFSITE_BACKUP_KEY` | Já vem preenchida pelo `create_prod_env.py`. Em loja antiga, gere com o comando abaixo |
| `OFFSITE_BACKUP_KEEP` | Quantas cópias manter (padrão 30; 0 nunca apaga) |

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod run --rm --no-deps -T app python -m app.core.offsite_backup generate-key
```

4. **Guarde a `OFFSITE_BACKUP_KEY` fora do servidor**, em um cofre de senhas. Sem ela, nenhuma cópia abre, e não existe outro jeito de recuperar. Não a troque sem necessidade: as cópias antigas só abrem com a chave antiga.
5. Suba de novo e faça o primeiro envio:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod up -d
```

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod exec app python -m app.core.offsite_backup send
```

### Recomeçar em um servidor novo

Faça este ensaio pelo menos uma vez antes de a loja abrir, em um servidor de teste.

1. Instale a loja pelo [INSTALL_VPS.md](INSTALL_VPS.md) até criar o `deploy/.env.prod` e a chave de criptografia, sem subir a loja. Preencha os campos `OFFSITE_BACKUP_*` com os valores antigos, inclusive a `OFFSITE_BACKUP_KEY`.
2. Baixe a cópia mais nova. O comando mostra a pasta criada, usada nos próximos passos como `PASTA`. Para outra data, veja os nomes com `list` e passe o nome depois de `download`.

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod run --rm --no-deps -T app python -m app.core.offsite_backup download
```

3. Coloque de volta a chave de criptografia da loja antiga:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod run --rm --no-deps -T app cat PASTA/data_encryption_keys > deploy/secrets/data_encryption_keys
```

4. Copie o conteúdo de `PASTA/secret_key` para `SECRET_KEY` em `deploy/.env.prod`. Se o arquivo `data_encryption_keys` veio vazio, a loja antiga usava só a `SECRET_KEY`: deixe `DATA_ENCRYPTION_KEYS_FILE` vazio.
5. Restaure o banco:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod up -d postgres
```

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod run --rm --no-deps -T app cat PASTA/banco.dump > banco.dump
```

```bash
./scripts/restore_postgres.sh banco.dump
```

6. Devolva as imagens e os PDFs, e suba a loja:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod run --rm --no-deps -T app python -m app.core.offsite_backup restore-files PASTA
```

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod up -d
```

7. Confira pedidos, imagens e telefones no painel. Leia os PDFs de novo na Base de IA e reconecte o WhatsApp.
8. Apague os arquivos abertos, que têm dados de clientes e chaves:

```bash
rm banco.dump && docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod exec app rm -r PASTA
```

## 1. Rotina de Backup Completo

Os dados críticos de cada instalação residem em:
- **PostgreSQL 16 + pgvector (`alphatrix_pgdata`):** catálogo oficial, preços históricos, estoque, usuários, auditoria, jobs de IA e aprovações.
- **Volume `alphatrix_app_data`:** fotos enviadas e geradas por IA, PDFs de catálogo e índices FAISS. Com `STORAGE_BACKEND="s3"`, as fotos ficam no serviço de fora, e este script não as copia.

Execute o script de backup (cobre o banco PostgreSQL e o volume `alphatrix_app_data`):

```bash
chmod +x scripts/backup_postgres.sh scripts/restore_postgres.sh
POSTGRES_CONTAINER=alphatrix-postgres POSTGRES_DB=alphatrix POSTGRES_USER=alphatrix ./scripts/backup_postgres.sh
```

Arquivos gerados em `./backups/`:
- `alphatrix_pg_<TIMESTAMP>.dump` (PostgreSQL formato customizado compactado)
- `alphatrix_app_data_<TIMESTAMP>.tar.gz` (fotos, PDFs e índices FAISS)
- `alphatrix_backup_<TIMESTAMP>.sha256` (manifesto SHA-256 para validação de integridade)

Agendamento automático diário recomendado na VPS (`crontab -e`, rodando às 03:00 UTC):

```cron
0 3 * * * cd /opt/alphatrix && POSTGRES_DB=alphatrix POSTGRES_USER=alphatrix ./scripts/backup_postgres.sh >> /var/log/alphatrix_backup.log 2>&1
```

## 2. Procedimento de Restauração Verificada

Pare temporariamente os gravadores (`app` e `worker`) antes da restauração:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod stop app worker
```

Execute o script validando o manifesto SHA-256 e ensaiando em banco temporário antes de restaurar (use `--verify-only` para apenas testar):

```bash
./scripts/restore_postgres.sh \
  ./backups/alphatrix_pg_<TIMESTAMP>.dump \
  ./backups/alphatrix_backup_<TIMESTAMP>.sha256 \
  ./backups/alphatrix_app_data_<TIMESTAMP>.tar.gz
```

Suba os serviços e confirme o esquema Alembic e o health check:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod start app worker
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod exec app alembic current
curl -fsS http://127.0.0.1:8000/health
```
