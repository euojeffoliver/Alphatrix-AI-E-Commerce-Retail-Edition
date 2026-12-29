# A impressao digital trava a imagem exata; o Dependabot propoe a troca quando sai correcao
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# libgomp1: faiss-cpu | curl: healthcheck | postgresql-client-16: backup diario com o painel.
# A versao do cliente precisa ser a mesma do servidor (16), senao o pg_restore dele recusa o arquivo.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 curl ca-certificates postgresql-common \
    && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && apt-get install -y --no-install-recommends postgresql-client-16 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --require-hashes --only-binary :all: -r requirements.txt

COPY app ./app
COPY alembic.ini .
COPY alembic ./alembic
COPY pytest.ini .

# Usuario sem privilegios de root para execucao em container
RUN addgroup --system alphatrix && adduser --system --ingroup alphatrix alphatrix \
    && mkdir -p /app/data/documents /app/data/vector_store /app/data/uploads /app/data/objects /app/data/backups \
    && chown -R alphatrix:alphatrix /app

USER alphatrix

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
