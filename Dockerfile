# syntax=docker/dockerfile:1
FROM python:3.12-slim AS builder

WORKDIR /build
RUN pip install --no-cache-dir --upgrade pip build wheel

COPY pyproject.toml README.md requirements.lock ./
COPY src ./src

RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.lock \
    && pip wheel --no-cache-dir --no-deps --wheel-dir /wheels .

# ---- Runtime stage ----
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Amsterdam

WORKDIR /app

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels

RUN useradd --create-home --shell /bin/bash venuspilot \
    && mkdir -p /data /app/config \
    && chown -R venuspilot:venuspilot /data /app

USER venuspilot

EXPOSE 8080 8081

CMD ["python", "-m", "venuspilot.main"]
