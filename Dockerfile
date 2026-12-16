# syntax=docker/dockerfile:1.7
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8190

WORKDIR /app

RUN adduser --disabled-password --gecos "" appuser && \
    chown -R appuser:appuser /app

COPY requirements.txt README.md provider-catalog.yaml /app/
COPY apps /app/apps

RUN pip install --upgrade pip && \
    pip install -r requirements.txt

USER appuser

EXPOSE 8190

CMD ["uvicorn", "apps.backend.gateway.main:app", "--host", "0.0.0.0", "--port", "8190"]
