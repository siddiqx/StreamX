# Hugging Face Spaces & Cloud Container Dockerfile for StreamX Backend
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=7860 \
    STREAMX_ENV=production \
    DATABASE_URL=sqlite+aiosqlite:////app/data/streamx.db

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Copy backend source
COPY backend/ ./backend/

# Create unprivileged user (uid 1000 required by Hugging Face Spaces) and writable data dir
RUN useradd -m -u 1000 -s /bin/bash streamx \
    && mkdir -p /app/data \
    && chown -R streamx:streamx /app

USER streamx

WORKDIR /app/backend

EXPOSE 7860

CMD sh -c "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860}"
