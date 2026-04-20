# ─── AeroCommand Backend ───
# Multi-stage Python build for FastAPI microservices
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# ─── Stage 1: Dependencies ───
FROM base AS deps

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
RUN pip install --no-cache-dir \
    fastapi[standard] \
    uvicorn[standard] \
    sqlalchemy[asyncio] \
    asyncpg \
    alembic \
    pydantic \
    pydantic-settings \
    python-jose[cryptography] \
    passlib[bcrypt] \
    "bcrypt<4.0" \
    motor \
    redis[hiredis] \
    aiomqtt \
    httpx \
    python-multipart \
    orjson

# Install Ultralytics with CPU-only PyTorch wheels to avoid pulling large CUDA/NVIDIA deps.
RUN pip install --no-cache-dir \
    --index-url https://download.pytorch.org/whl/cpu \
    --extra-index-url https://pypi.org/simple \
    ultralytics

# OpenCV is required for continuous live detections (cv2.VideoCapture).
RUN pip install --no-cache-dir opencv-python-headless

# ─── Stage 2: Production ───
FROM base AS production

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 curl \
    libglib2.0-0 libgl1 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user
RUN groupadd -r aerocommand && useradd -r -g aerocommand -d /app aerocommand

COPY --from=deps /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=deps /usr/local/bin /usr/local/bin

COPY . /app/backend
ENV PYTHONPATH=/app
ENV YOLO_CONFIG_DIR=/tmp
ENV VISION_STORAGE_DIR=/data/vision_media

# Writable runtime storage (vision media, model caches).
RUN mkdir -p /data/vision_media \
    && chown -R aerocommand:aerocommand /data

# Default to a writable working directory for runtime downloads/caches.
WORKDIR /tmp

USER aerocommand

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health/live || exit 1

EXPOSE 8000

CMD ["uvicorn", "backend.services.gateway.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4"]

