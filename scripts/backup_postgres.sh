#!/usr/bin/env bash
set -euo pipefail

# Backup consistente do PostgreSQL (pg_dump custom format) + volumes Docker (app_data e miniodata/S3) + SHA-256.
# Uso:
#   POSTGRES_CONTAINER=alphatrix-postgres POSTGRES_DB=alphatrix POSTGRES_USER=alphatrix ./scripts/backup_postgres.sh

BACKUP_DIR="${BACKUP_DIR:-./backups}"
TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-alphatrix-postgres}"
POSTGRES_DB="${POSTGRES_DB:-alphatrix}"
POSTGRES_USER="${POSTGRES_USER:-alphatrix}"
DATA_VOLUME_DIR="${DATA_VOLUME_DIR:-./data}"
APP_DATA_VOLUME="${APP_DATA_VOLUME:-alphatrix_app_data}"
MINIO_DATA_VOLUME="${MINIO_DATA_VOLUME:-alphatrix_miniodata}"

mkdir -p "$BACKUP_DIR"
BACKUP_ABS_DIR="$(cd "$BACKUP_DIR" && pwd)"

DUMP_FILE="${BACKUP_ABS_DIR}/alphatrix_pg_${TIMESTAMP}.dump"
DATA_TAR="${BACKUP_ABS_DIR}/alphatrix_data_${TIMESTAMP}.tar.gz"
APP_VOL_TAR="${BACKUP_ABS_DIR}/alphatrix_app_data_${TIMESTAMP}.tar.gz"
MINIO_VOL_TAR="${BACKUP_ABS_DIR}/alphatrix_minio_data_${TIMESTAMP}.tar.gz"
MANIFEST_FILE="${BACKUP_ABS_DIR}/alphatrix_backup_${TIMESTAMP}.sha256"

ARTIFACTS=("${DUMP_FILE}")

echo "[backup] Gerando dump PostgreSQL (${POSTGRES_DB}) -> ${DUMP_FILE}"
if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -qx "${POSTGRES_CONTAINER}"; then
  docker exec -i "${POSTGRES_CONTAINER}" pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -Fc --no-owner > "${DUMP_FILE}"
elif [ -n "${DATABASE_URL:-}" ] && command -v pg_dump >/dev/null 2>&1; then
  pg_dump "${DATABASE_URL}" -Fc --no-owner > "${DUMP_FILE}"
else
  echo "[backup] ERRO: nem container '${POSTGRES_CONTAINER}' rodando nem pg_dump com DATABASE_URL disponíveis." >&2
  exit 1
fi

backup_docker_volume() {
  local vol_name="$1"
  local dest_tar="$2"
  if command -v docker >/dev/null 2>&1 && docker volume inspect "${vol_name}" >/dev/null 2>&1; then
    echo "[backup] Arquivando volume Docker '${vol_name}' -> ${dest_tar}"
    docker run --rm \
      -v "${vol_name}:/source:ro" \
      -v "${BACKUP_ABS_DIR}:/backup" \
      alpine:3.20 tar -czf "/backup/$(basename "${dest_tar}")" -C /source .
    chmod 600 "${dest_tar}"
    ARTIFACTS+=("${dest_tar}")
  fi
}

backup_docker_volume "${APP_DATA_VOLUME}" "${APP_VOL_TAR}"
backup_docker_volume "${MINIO_DATA_VOLUME}" "${MINIO_VOL_TAR}"

if [ -d "${DATA_VOLUME_DIR}" ]; then
  echo "[backup] Arquivando diretorio de dados local (${DATA_VOLUME_DIR}) -> ${DATA_TAR}"
  tar -czf "${DATA_TAR}" -C "$(dirname "${DATA_VOLUME_DIR}")" "$(basename "${DATA_VOLUME_DIR}")"
  chmod 600 "${DATA_TAR}"
  ARTIFACTS+=("${DATA_TAR}")
fi

if command -v sha256sum >/dev/null 2>&1; then
  sha256sum "${ARTIFACTS[@]}" > "${MANIFEST_FILE}"
else
  shasum -a 256 "${ARTIFACTS[@]}" > "${MANIFEST_FILE}"
fi

chmod 600 "${DUMP_FILE}" "${MANIFEST_FILE}"

echo "[backup] Concluído com sucesso:"
cat "${MANIFEST_FILE}"
