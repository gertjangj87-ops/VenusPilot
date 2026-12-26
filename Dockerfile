# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    TZ=Europe/Amsterdam \
    OPENBLAS_NUM_THREADS=1 \
    OMP_NUM_THREADS=1 \
    MALLOC_ARENA_MAX=2

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.lock

COPY src ./src

RUN useradd --create-home --shell /bin/bash venuspilot \
    && mkdir -p /data /app/config \
    && chown -R venuspilot:venuspilot /data /app/config

USER venuspilot

EXPOSE 8080 8081

CMD ["python", "-m", "venuspilot.main"]
