# syntax=docker/dockerfile:1.7

# ── Builder (alpine — musl-compatible wheels) ───────────────────────────────
FROM python:3.12-alpine AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apk add --no-cache build-base

WORKDIR /build

COPY pyproject.toml README.md ./
COPY src/ ./src/

# Wheel HotMem and every runtime dependency, including the standard model2vec
# requirement (#158); numpy, tokenizers and safetensors publish musllinux wheels.
RUN pip install --upgrade pip && \
    pip wheel --wheel-dir /wheels .

# ── Runtime (alpine — small footprint) ──────────────────────────────────────
FROM python:3.12-alpine AS runtime

LABEL org.opencontainers.image.title="HotMem" \
      org.opencontainers.image.description="Local-first memory sidecar for agent applications" \
      org.opencontainers.image.source="https://github.com/KnowGuard-AI/HotMem" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOTMEM_MODELS_DIR=/opt/hotmem/models

RUN addgroup --system --gid 1001 hotmem && \
    adduser --system --uid 1001 --ingroup hotmem --no-create-home hotmem && \
    mkdir -p /data && chown hotmem:hotmem /data

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir /wheels/*.whl && \
    rm -rf /wheels && \
    pip cache purge

# Provision the default embedder's pinned, checksum-verified model at build
# time through the one explicit download path (#158), so the container never
# downloads a model at startup. Override with HOTMEM_EMBEDDER=hash to run the
# legacy embedder explicitly. The staged artifact directory is created 0700,
# so make it readable by the unprivileged runtime user.
RUN hotmem model fetch && \
    chmod -R a+rX /opt/hotmem && \
    rm -rf /root/.cache/huggingface

USER hotmem
VOLUME ["/data"]
EXPOSE 8711

# The listener is container-local; --container-listener (internal to this image)
# exempts it from the native non-loopback auth gate because the process cannot
# observe or enforce host-side -p publication. HOTMEM_REMOTE=1 still applies
# the remote auth check (#162).
ENTRYPOINT ["hotmem", "serve", "--mount", "/data", "--host", "0.0.0.0", "--port", "8711", "--container-listener"]
