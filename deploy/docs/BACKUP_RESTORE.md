# Backup e Restauração — ALPHATRIX Retail Edition

## 1. Rotina de Backup

Os dados críticos de cada instalação residem em:
- **PostgreSQL 16 + pgvector (`alphatrix_pgdata`):** catálogo oficial, preços históricos, estoque, usuários, auditoria, jobs de IA e aprovações.
- **Object Storage (`alphatrix_miniodata` / S3 externo):** imagens originais enviadas pelos gestores e imagens geradas pelo Nano Banana.
- **Volume `alphatrix_app_data`:** PDFs de catálogo e índices FAISS auxiliares.

Execute o script de backup (cobre banco PostgreSQL, volume `alphatrix_app_data` e bucket MinIO `alphatrix_miniodata`):

```bash
chmod +x scripts/backup_postgres.sh scripts/restore_postgres.sh
POSTGRES_CONTAINER=alphatrix-postgres POSTGRES_DB=alphatrix POSTGRES_USER=alphatrix ./scripts/backup_postgres.sh
```

Arquivos gerados em `./backups/`:
- `alphatrix_pg_<TIMESTAMP>.dump` (PostgreSQL formato customizado compactado)
- `alphatrix_app_data_<TIMESTAMP>.tar.gz` (PDFs e índices FAISS do volume `alphatrix_app_data`)
- `alphatrix_minio_data_<TIMESTAMP>.tar.gz` (objetos e imagens do volume `alphatrix_miniodata`)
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
  ./backups/alphatrix_app_data_<TIMESTAMP>.tar.gz \
  ./backups/alphatrix_minio_data_<TIMESTAMP>.tar.gz
```

Suba os serviços e confirme o esquema Alembic e o health check:

```bash
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod start app worker
docker compose -f deploy/docker-compose.prod.yml --env-file deploy/.env.prod exec app alembic current
curl -fsS http://127.0.0.1:8000/health
```
