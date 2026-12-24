FROM node:22-slim AS ui
WORKDIR /ui
COPY packages/server/src/agent_lab_server/ui/package.json packages/server/src/agent_lab_server/ui/package-lock.json ./
RUN npm ci
COPY packages/server/src/agent_lab_server/ui/ ./
RUN npm run build

# ---- Firecracker assets: the VMM, a guest kernel and the guest root disk (SANDBOX_BACKEND=firecracker).
# `docker build --target firecracker-assets --output runtime/firecracker .` extracts them for native runs.

FROM debian:trixie-slim AS firecracker-download
ARG TARGETARCH
ARG FIRECRACKER_VERSION=v1.19.0
ARG FIRECRACKER_SHA256_x86_64=400ed33374acad0ab938d0462bfcc4b86a972ea0ae36c8caaab2cf9dc9df5d4a
ARG FIRECRACKER_SHA256_aarch64=73ff6d342a3a318c8c233325dbcbc422ee40713ea174d53c190bf76cd2f6d19d
# Guest kernel from Firecracker's CI artifacts, which are kept for about a year.
ARG KERNEL_BUILD=firecracker-ci/20261223-b7cee793f541-0
ARG KERNEL_VERSION=6.1.188
ARG KERNEL_SHA256_x86_64=9cb9fd35172f639bbdf0ccde6274e0a13175efb8278117fc5d1b0db1f039afef
ARG KERNEL_SHA256_aarch64=10fb17188c2e9eaabe5eac159f24edd8314a263b3e2633b40eb7a4cfb76784d9
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    case "$TARGETARCH" in amd64) arch=x86_64 ;; arm64) arch=aarch64 ;; *) echo "unsupported: $TARGETARCH"; exit 1 ;; esac; \
    eval fc_sha=\$FIRECRACKER_SHA256_$arch kernel_sha=\$KERNEL_SHA256_$arch; \
    curl -fsSL -o fc.tgz "https://github.com/firecracker-microvm/firecracker/releases/download/$FIRECRACKER_VERSION/firecracker-$FIRECRACKER_VERSION-$arch.tgz"; \
    curl -fsSL -o /vmlinux "https://s3.amazonaws.com/spec.ccfc.min/$KERNEL_BUILD/$arch/vmlinux-$KERNEL_VERSION"; \
    echo "$fc_sha  fc.tgz" | sha256sum -c -; \
    echo "$kernel_sha  /vmlinux" | sha256sum -c -; \
    tar -xzf fc.tgz; \
    mv "release-$FIRECRACKER_VERSION-$arch/firecracker-$FIRECRACKER_VERSION-$arch" /firecracker

# What each VM boots: Python and the guest agent, mounted read-only and shared by every VM.
FROM debian:trixie-slim AS guest-rootfs
RUN apt-get update && apt-get install -y --no-install-recommends python3 tini e2fsprogs && rm -rf /var/lib/apt/lists/*
COPY packages/core/src/agent_lab/sandbox/local.py packages/core/src/agent_lab/sandbox/guest/agent.py /opt/agent/
COPY --chmod=755 packages/core/src/agent_lab/sandbox/guest/init /sbin/agent-init
RUN mkdir /workspace

# mkfs.ext4 -d builds the disk image from a directory: no loop device, no privileges.
FROM debian:trixie-slim AS guest-image
RUN apt-get update && apt-get install -y --no-install-recommends e2fsprogs && rm -rf /var/lib/apt/lists/*
COPY --from=guest-rootfs / /rootfs
RUN size=$(( $(du -sm /rootfs | cut -f1) * 5 / 4 + 32 )) \
 && mkfs.ext4 -q -L rootfs -d /rootfs /rootfs.ext4 "${size}M"

FROM scratch AS firecracker-assets
COPY --from=firecracker-download /firecracker /vmlinux /
COPY --from=guest-image /rootfs.ext4 /

# ---- The app
FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /srv
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/
COPY packages/server/pyproject.toml packages/server/
RUN uv sync --frozen --no-dev --no-install-workspace
COPY --from=firecracker-assets / /opt/firecracker/
COPY packages/ packages/
RUN uv sync --frozen --no-dev
# Outside packages/, so Compose's source mount (for hot reload) doesn't hide it.
COPY --from=ui /ui/dist /srv/ui-dist
# Under the local backend, model-written code runs as this user: keep it unprivileged.
RUN useradd --uid 1000 --create-home app
USER app
ENV PATH="/srv/.venv/bin:$PATH" RUNTIME_DIR=/srv/runtime UI_DIST=/srv/ui-dist
EXPOSE 8000
# 0.0.0.0 inside the container; Compose publishes it on 127.0.0.1 only.
CMD ["uvicorn", "agent_lab_server.app:app", "--host", "0.0.0.0", "--port", "8000"]
