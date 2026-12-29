#!/usr/bin/env bash
set -euo pipefail

# Restauracao verificada de dump PostgreSQL (.dump) e do volume Docker app_data do ALPHATRIX.
# Executa ensaio obrigatorio em banco temporario antes de tocar o banco ativo.
# Uso:
#   ./scripts/restore_postgres.sh [--verify-only] <caminho_arquivo.dump> [manifesto.sha256] [app_data.tar.gz]

VERIFY_ONLY=false
if [ "${1:-}" = "--verify-only" ]; then
  VERIFY_ONLY=true
  shift
fi

if [ $# -lt 1 ]; then
  echo "Uso: $0 [--verify-only] <caminho_arquivo.dump> [manifesto.sha256] [app_data.tar.gz]" >&2
  exit 1
fi

DUMP_FILE="$1"
MANIFEST_FILE="${2:-}"
APP_VOL_TAR="${3:-}"
POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-alphatrix-postgres}"
POSTGRES_DB="${POSTGRES_DB:-alphatrix}"
POSTGRES_USER="${POSTGRES_USER:-alphatrix}"
APP_DATA_VOLUME="${APP_DATA_VOLUME:-alphatrix_app_data}"

if [ ! -f "${DUMP_FILE}" ]; then
  echo "[restore] Arquivo não encontrado: ${DUMP_FILE}" >&2
  exit 1
fi

if [ -n "${MANIFEST_FILE}" ]; then
  if [ ! -f "${MANIFEST_FILE}" ]; then
    echo "[restore] Manifesto não encontrado: ${MANIFEST_FILE}" >&2
    exit 1
  fi
  echo "[restore] Validando integridade SHA-256..."
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c "${MANIFEST_FILE}"
  else
    shasum -a 256 -c "${MANIFEST_FILE}"
  fi
fi

verify_dump_in_temp_db() {
  local temp_db="${POSTGRES_DB}_restore_verify_$$"
  if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -qx "${POSTGRES_CONTAINER}"; then
    echo "[restore] Ensaiando dump em banco temporário '${temp_db}'..."
    docker exec -i "${POSTGRES_CONTAINER}" createdb -U "${POSTGRES_USER}" "${temp_db}"
    trap "docker exec -i '${POSTGRES_CONTAINER}' dropdb --if-exists -U '${POSTGRES_USER}' '${temp_db}' >/dev/null 2>&1 || true" RETURN
    docker exec -i "${POSTGRES_CONTAINER}" pg_restore -U "${POSTGRES_USER}" -d "${temp_db}" --no-owner < "${DUMP_FILE}"
    local tbl_count
    tbl_count="$(docker exec -i "${POSTGRES_CONTAINER}" psql -U "${POSTGRES_USER}" -d "${temp_db}" -tAc "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public';")"
    echo "[restore] Ensaio OK: ${tbl_count} tabela(s) restauradas no banco temporário."
    if [ "${tbl_count}" -lt 1 ]; then
      echo "[restore] ERRO: dump restaurado não contém tabelas." >&2
      exit 1
    fi
  elif [ -n "${DATABASE_URL:-}" ] && command -v pg_restore >/dev/null 2>&1; then
    pg_restore --list "${DUMP_FILE}" >/dev/null
    echo "[restore] Validação estrutural via pg_restore --list concluída."
  else
    echo "[restore] ERRO: container '${POSTGRES_CONTAINER}' ou pg_restore+DATABASE_URL não disponíveis." >&2
    exit 1
  fi
}

verify_dump_in_temp_db

if [ "${VERIFY_ONLY}" = "true" ]; then
  echo "[restore] --verify-only concluído sem alterar banco ativo."
  exit 0
fi

echo "[restore] Restaurando '${DUMP_FILE}' no banco ativo '${POSTGRES_DB}'..."
if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -qx "${POSTGRES_CONTAINER}"; then
  docker exec -i "${POSTGRES_CONTAINER}" pg_restore \
    -U "${POSTGRES_USER}" \
    -d "${POSTGRES_DB}" \
    --clean \
    --if-exists \
    --no-owner < "${DUMP_FILE}"
  # As tabelas voltam em nome do administrador do banco; devolve para o usuario da loja
  docker exec "${POSTGRES_CONTAINER}" sh -c \
    'f=/docker-entrypoint-initdb.d/10-app-user.sh; [ ! -f "$f" ] || sh "$f"'
elif [ -n "${DATABASE_URL:-}" ] && command -v pg_restore >/dev/null 2>&1; then
  pg_restore -d "${DATABASE_URL}" --clean --if-exists --no-owner "${DUMP_FILE}"
fi

restore_docker_volume() {
  local tar_path="$1"
  local vol_name="$2"
  if [ -n "${tar_path}" ]; then
    [ -f "${tar_path}" ] || { echo "[restore] Arquivo de volume não encontrado: ${tar_path}" >&2; exit 1; }
    local tar_dir tar_base
    tar_dir="$(cd "$(dirname "${tar_path}")" && pwd)"
    tar_base="$(basename "${tar_path}")"
    echo "[restore] Restaurando volume Docker '${vol_name}' <- ${tar_path}"
    docker run --rm \
      -v "${vol_name}:/target" \
      -v "${tar_dir}:/backup:ro" \
      alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2 sh -c "rm -rf /target/* && tar -xzf /backup/${tar_base} -C /target"
  fi
}

restore_docker_volume "${APP_VOL_TAR}" "${APP_DATA_VOLUME}"

echo "[restore] Restauração finalizada. Execute 'alembic upgrade head' para garantir migrations atuais."
