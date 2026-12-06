# Stage 1: Build static React 19 + TypeScript + Vite SPA (base: './')
FROM --platform=$BUILDPLATFORM node:22-alpine AS frontend-builder

WORKDIR /build/frontend
COPY frontend/package*.json ./
RUN if [ -f package-lock.json ]; then npm ci --no-audit --no-fund; else npm install --no-audit --no-fund; fi
COPY frontend/ ./
RUN npm run build

# Stage 2: Runtime container (S6-Overlay v3, non-root sharehouse:sharehouse)
FROM ghcr.io/home-assistant/base:3.24

ARG BUILD_ARCH
ARG TARGETARCH
ARG BUILD_VERSION="1.0.3"

LABEL \
    io.hass.name="ShareHouse" \
    io.hass.description="Local-first share house management for Home Assistant" \
    io.hass.arch="${BUILD_ARCH:-${TARGETARCH}}" \
    io.hass.type="addon" \
    io.hass.version="${BUILD_VERSION}" \
    org.opencontainers.image.title="ShareHouse" \
    org.opencontainers.image.description="Local-first share house management for Home Assistant" \
    org.opencontainers.image.source="https://github.com/belikh/ha-app-sharehouse" \
    org.opencontainers.image.licenses="Apache-2.0" \
    org.opencontainers.image.version="${BUILD_VERSION}"

ENV \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OMP_THREAD_LIMIT=1 \
    PATH="/opt/venv/bin:${PATH}" \
    SHAREHOUSE_STATIC_DIR="/app/static"

# Install Python 3.12+, SQLite, QPDF, Tesseract 5, ZBar, and runtime C libs
# Strictly excludes AGPL-3.0 PyMuPDF/fitz, Docling, and PaddleOCR.
RUN apk add --no-cache \
        python3 \
        py3-pip \
        sqlite \
        sqlite-libs \
        qpdf \
        qpdf-libs \
        tesseract-ocr \
        tesseract-ocr-data-eng \
        zbar \
        libffi \
        ca-certificates \
        tzdata \
        jq \
    && apk add --no-cache --virtual .build-deps \
        build-base \
        python3-dev \
        libffi-dev \
        qpdf-dev \
        zbar-dev \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip setuptools wheel

WORKDIR /app
COPY pyproject.toml /app/pyproject.toml
COPY sharehouse/README.md /app/sharehouse/README.md
COPY src/ /app/src/
COPY --from=frontend-builder /build/frontend/dist /app/static

RUN /opt/venv/bin/pip install --no-cache-dir /app \
    && apk del --no-network .build-deps \
    && /opt/venv/bin/python -m compileall -q /app/src /opt/venv/lib \
    && addgroup -g 1000 -S sharehouse \
    && adduser -u 1000 -S -G sharehouse -H -s /sbin/nologin sharehouse \
    && chown -R root:root /app \
    && find /app -type d -exec chmod 0555 {} + \
    && find /app -type f -exec chmod 0444 {} +

COPY sharehouse/rootfs /

RUN chmod +x \
    /usr/local/bin/backup-pre.sh \
    /usr/local/bin/backup-post.sh \
    /etc/s6-overlay/s6-rc.d/init-sharehouse/init.sh \
    /etc/s6-overlay/s6-rc.d/sharehouse/run \
    /etc/s6-overlay/s6-rc.d/sharehouse/finish
