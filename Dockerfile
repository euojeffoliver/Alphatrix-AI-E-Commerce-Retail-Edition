FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencias de sistema minimas para faiss-cpu e healthcheck HTTP
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY app ./app
COPY alembic.ini .
COPY alembic ./alembic
COPY pytest.ini .

# Usuario sem privilegios de root para execucao em container
RUN addgroup --system akitem && adduser --system --ingroup akitem akitem \
    && mkdir -p /app/data/documents /app/data/vector_store /app/data/uploads \
    && chown -R akitem:akitem /app

USER akitem

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
