# syntax=docker/dockerfile:1
#
# The images the GitOps controller and its build Jobs run (published by the
# release workflow as ghcr.io/pynenc/piceli-controller and
# ghcr.io/pynenc/piceli-builder, one tag per version, pinned by digest).
#
# The build context is a directory holding `dist/` with the piceli wheel, the
# same file PyPI receives, so an image never installs anything newer:
#
#   uv build --wheel --out-dir ctx/dist
#   docker buildx build -f images/Dockerfile --target controller \
#       --platform linux/amd64,linux/arm64 -t REGISTRY/piceli-controller:VERSION --push ctx
#   docker buildx build -f images/Dockerfile --target builder \
#       --platform linux/amd64,linux/arm64 -t REGISTRY/piceli-builder:VERSION --push ctx
#
# Pass `--image REGISTRY/piceli-controller@sha256:…` and `--builder-image
# REGISTRY/piceli-builder@sha256:…` to `piceli gitops enable`.
#
# The controller carries `sops` (0.109.0, pinned by version and sha256) so a
# composition's `Sops(...)` secret sources decrypt in the cluster, with the
# age identity `piceli gitops enable` puts in the Secret `piceli-sops-age`.
#
# It carries `helm` (0.134.0, pinned the same way, the version CI tests the
# charts with) for environments that install the client's Helm chart
# (`Environment(chart=ChartInstall(...))`). Its sums are those published at
# https://get.helm.sh/helm-v4.3.0-linux-<arch>.tar.gz.sha256sum.

ARG PYTHON_IMAGE=docker.io/library/python:3.13-slim-bookworm@sha256:5024f48ba9441d4b13a95d3945abc6365538e3a31109833367a1923523c6efed
ARG RUST_IMAGE=docker.io/library/rust:1.97.0-slim-bookworm@sha256:6d220bf85c74e842a79da63997af8d2e74455c0b8847d8bb3a5888572334991d

FROM ${RUST_IMAGE} AS rust

# --- controller: piceli (with the UI it serves in the cluster), git, sops, helm ---
FROM ${PYTHON_IMAGE} AS controller
# Links the GHCR package to the repository (its page, README and access).
LABEL org.opencontainers.image.source="https://github.com/pynenc/piceli" \
      org.opencontainers.image.description="Piceli GitOps controller and in-cluster UI" \
      org.opencontainers.image.licenses="MIT"
ARG TARGETARCH
ARG SOPS_VERSION=3.13.3
ARG SOPS_SHA256_AMD64=e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b
ARG SOPS_SHA256_ARM64=53b0abacd38ef1b12a66d6c100956691b9cefce018d91f81e73ddf7438b94d77
ARG HELM_VERSION=4.3.0
ARG HELM_SHA256_AMD64=86584a54def73570558f66f5111cc53dfed56689637ae32c1201205d494f54fb
ARG HELM_SHA256_ARM64=31c5794dd55c66a51e6b7d2e2ac7a114ae8b1de41ff1d9ba51748ac973b06a08
RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# sops (0.109.0): fetched with Python's urllib (no curl in this image),
# retried, checked against its pinned sha256, installed to /usr/local/bin.
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) sum="$SOPS_SHA256_AMD64" ;; \
      arm64) sum="$SOPS_SHA256_ARM64" ;; \
      *) echo "no sops for $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    url="https://github.com/getsops/sops/releases/download/v${SOPS_VERSION}/sops-v${SOPS_VERSION}.linux.${TARGETARCH}"; \
    for attempt in 1 2 3 4 5; do \
      python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
        "$url" /tmp/sops && break; \
      [ "$attempt" = 5 ] && exit 1; sleep 3; \
    done; \
    echo "$sum  /tmp/sops" | sha256sum -c -; \
    install -m 0755 /tmp/sops /usr/local/bin/sops; \
    rm /tmp/sops
# helm (0.134.0): fetched, retried and checked like sops; only the program.
RUN set -eu; \
    case "$TARGETARCH" in \
      amd64) sum="$HELM_SHA256_AMD64" ;; \
      arm64) sum="$HELM_SHA256_ARM64" ;; \
      *) echo "no helm for $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    url="https://get.helm.sh/helm-v${HELM_VERSION}-linux-${TARGETARCH}.tar.gz"; \
    for attempt in 1 2 3 4 5; do \
      python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
        "$url" /tmp/helm.tgz && break; \
      [ "$attempt" = 5 ] && exit 1; sleep 3; \
    done; \
    echo "$sum  /tmp/helm.tgz" | sha256sum -c -; \
    tar -xzf /tmp/helm.tgz -C /tmp "linux-${TARGETARCH}/helm"; \
    install -m 0755 "/tmp/linux-${TARGETARCH}/helm" /usr/local/bin/helm; \
    rm -r /tmp/helm.tgz "/tmp/linux-${TARGETARCH}"
RUN --mount=type=bind,source=dist,target=/tmp/dist \
    set -eu; wheel="$(ls /tmp/dist/piceli-*.whl)"; \
    pip install --no-cache-dir "piceli[ui,telemetry] @ file://${wheel}"
# Last step of the Python files: their digests, verified when the controller
# and UI start (PICELI_SELF_CHECK, set by their Deployments). -B: writing
# the manifest compiles nothing new.
RUN python -B -m piceli.integrity write --out /usr/local/share/piceli/files.sha256
USER 65532:65532
WORKDIR /tmp
CMD ["piceli", "--help"]

# --- builder: the controller plus the host-build tools for Rust and Python --
# cargo (rustup, with the linux and wasm32 targets; clippy and rustfmt since
# 0.19.0), cargo-zigbuild, zig, uv, python3, sh, and what crates with C
# builds need (jemalloc-sys: make; aws-lc-sys: cmake; pkg-config, curl, xz),
# lld (`-C link-arg=-fuse-ld=lld` links large Rust binaries faster than GNU
# ld, 0.22.0) and node with npm (development runs of small JS tests,
# 0.18.0), cargo-nextest (parallel test binaries with retries, 0.57.0). A
# source that pins its own Rust, node or wasm tools gets those
# versions in the build cache instead (`[build] toolchains`, 0.22.0). The
# toolchain is read-only; cargo
# writes under $HOME, which the build Job points at its work directory.
FROM controller AS builder
LABEL org.opencontainers.image.description="Piceli cluster build Job (Rust and Python host builds)"
ARG TARGETARCH
ARG NEXTEST_VERSION=0.9.149
ARG NEXTEST_SHA256_AMD64=32d1d8c0567b7a80bee2bad8bb09125c846da96bc009b2de11ec08557290c770
ARG NEXTEST_SHA256_ARM64=6f82e375187cf3a1f3e336879a51940c315a5d0ce7253f7e517ad28295b74189
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       gcc g++ libc6-dev make cmake pkg-config curl xz-utils lld nodejs npm \
    && rm -rf /var/lib/apt/lists/*
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=rust /usr/local/cargo/bin /usr/local/cargo/bin
ENV RUSTUP_HOME=/usr/local/rustup \
    PATH=/usr/local/cargo/bin:$PATH
RUN rustup target add aarch64-unknown-linux-gnu x86_64-unknown-linux-gnu wasm32-unknown-unknown \
    && rustup component add clippy rustfmt \
    && pip install --no-cache-dir ziglang==0.16.0 cargo-zigbuild==0.23.4 uv==0.12.22 \
    && printf '#!/bin/sh\nexec python3 -m ziglang "$@"\n' > /usr/local/bin/zig \
    && chmod 0755 /usr/local/bin/zig \
    && case "$TARGETARCH" in \
         amd64) arch=x86_64; sum="$NEXTEST_SHA256_AMD64" ;; \
         arm64) arch=aarch64; sum="$NEXTEST_SHA256_ARM64" ;; \
         *) echo "no cargo-nextest for $TARGETARCH" >&2; exit 1 ;; \
       esac \
    && curl -sSfL --retry 5 --retry-all-errors --retry-delay 3 -o /tmp/nextest.tgz \
       "https://github.com/nextest-rs/nextest/releases/download/cargo-nextest-${NEXTEST_VERSION}/cargo-nextest-${NEXTEST_VERSION}-${arch}-unknown-linux-gnu.tar.gz" \
    && echo "$sum  /tmp/nextest.tgz" | sha256sum -c - \
    && tar -xzf /tmp/nextest.tgz -C /usr/local/cargo/bin cargo-nextest \
    && rm /tmp/nextest.tgz \
    && chmod -R a+rX /usr/local/rustup /usr/local/cargo \
    && python -B -m piceli.integrity write --out /usr/local/share/piceli/files.sha256
USER 65532:65532
