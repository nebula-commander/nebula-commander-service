# -----------------------------------------------------------------------------
# Stage 1: Build ncclient binary with Python 3.13 and PyInstaller
# -----------------------------------------------------------------------------
FROM python:3.13-slim AS builder

WORKDIR /app

# Copy the whole repo (the build context is the repo root)
COPY . /app/

# Install build deps: binutils (for objdump) + PyInstaller and deps
RUN apt-get update && apt-get install -y binutils && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir \
        -r /app/build/binaries/requirements.txt \
        -r /app/requirements.txt

# Build: run from build/binaries/ so ncclient.spec's paths resolve; PYTHONPATH so the "ncclient" package is found
ENV PYTHONPATH=/app
RUN cd /app/build/binaries && python build.py

# -----------------------------------------------------------------------------
# Stage 2: Runtime image with ncclient binary, Nebula, and entrypoint
# -----------------------------------------------------------------------------
FROM debian:stable-slim

# Set by BuildKit/buildx for each platform being built (amd64, arm64).
ARG TARGETARCH

# dnsmasq: lighthouse DNS fallback for servers that predate per-client views (CoreDNS).
# nftables/iproute2/iptables: the gateway automation (ncclient/linux/routing.py - NAT,
# forwarding, Docker's DOCKER-USER chain) and exit-node routing (ncclient/core/exit_routing.py)
# run against the host's network stack (network_mode: host) and need these tools.
RUN apt-get update && apt-get install -y \
    dnsmasq \
    curl \
    ca-certificates \
    procps \
    xz-utils \
    iputils-ping \
    nftables \
    iproute2 \
    iptables \
    && rm -rf /var/lib/apt/lists/*

# Install s6-overlay v3 for the platform being built
ARG S6_OVERLAY_VERSION=v3.2.2.0
RUN case "${TARGETARCH:-amd64}" in \
        amd64) S6_ARCH=x86_64 ;; \
        arm64) S6_ARCH=aarch64 ;; \
        *) echo "unsupported TARGETARCH ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && base="https://github.com/just-containers/s6-overlay/releases/download/${S6_OVERLAY_VERSION}" \
    && curl -fsSL -o /tmp/s6-noarch.tar.xz "${base}/s6-overlay-noarch.tar.xz" \
    && curl -fsSL -o /tmp/s6-arch.tar.xz "${base}/s6-overlay-${S6_ARCH}.tar.xz" \
    && tar -C / -Jxpf /tmp/s6-noarch.tar.xz \
    && tar -C / -Jxpf /tmp/s6-arch.tar.xz \
    && rm -f /tmp/s6-noarch.tar.xz /tmp/s6-arch.tar.xz

# Copy ncclient binary from builder
COPY --from=builder /app/build/binaries/dist/ncclient /usr/local/bin/ncclient
RUN chmod +x /usr/local/bin/ncclient

# Download the Nebula release for the platform being built from GitHub at build time
ARG NEBULA_VERSION=1.11.1
RUN curl -fsSL -o /tmp/nebula.tar.gz \
    "https://github.com/slackhq/nebula/releases/download/v${NEBULA_VERSION}/nebula-linux-${TARGETARCH:-amd64}.tar.gz" \
    && mkdir /tmp/nebula-dl && tar -xzf /tmp/nebula.tar.gz -C /tmp/nebula-dl \
    && install -m 755 /tmp/nebula-dl/nebula /usr/local/bin/nebula \
    && rm -rf /tmp/nebula.tar.gz /tmp/nebula-dl

# CoreDNS for lighthouse DNS with per-client views (docker/s6/dns/run). Checksums from
# the release's .sha256 files; update them together with the version.
ARG COREDNS_VERSION=1.15.0
ARG COREDNS_SHA256_AMD64=2495c5b8f3fab6d0a336c397f1227b75406d86e6ec7125744a29df9e936ab8cd
ARG COREDNS_SHA256_ARM64=73a5bf107c9791d57741ccd59ad138ab00bcd5bb3f62e2e28c999f5c047334a4
RUN case "${TARGETARCH:-amd64}" in \
        amd64) SUM="${COREDNS_SHA256_AMD64}" ;; \
        arm64) SUM="${COREDNS_SHA256_ARM64}" ;; \
        *) echo "unsupported TARGETARCH ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/coredns.tgz \
    "https://github.com/coredns/coredns/releases/download/v${COREDNS_VERSION}/coredns_${COREDNS_VERSION}_linux_${TARGETARCH:-amd64}.tgz" \
    && echo "${SUM}  /tmp/coredns.tgz" | sha256sum -c - \
    && tar -xzf /tmp/coredns.tgz -C /usr/local/bin coredns \
    && chmod 755 /usr/local/bin/coredns \
    && rm -f /tmp/coredns.tgz

ENV NEBULA_COMMANDER_SERVER=""
ENV NEBULA_DNS_POLL_INTERVAL="60"
ENV NEBULA_OUTPUT_DIR="/etc/nebula"
# NEBULA_DEVICE_TOKEN_FILE: set at runtime; path to device token file (default in s6 scripts: /etc/nebula-commander/token). Not set in image to avoid ENV-secrets linter.

# s6-overlay services for ncclient and lighthouse DNS
RUN mkdir -p /etc/s6-overlay/s6-rc.d/ncclient /etc/s6-overlay/s6-rc.d/dns /etc/s6-overlay/s6-rc.d/user/contents.d
# The build context is the repo root; the s6 scripts live under docker/s6.
COPY docker/s6/ncclient/run /etc/s6-overlay/s6-rc.d/ncclient/run
COPY docker/s6/dns/run      /etc/s6-overlay/s6-rc.d/dns/run
# sed: a Windows checkout (core.autocrlf) gives the scripts CRLF line endings.
RUN sed -i 's/\r$//' /etc/s6-overlay/s6-rc.d/ncclient/run /etc/s6-overlay/s6-rc.d/dns/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/ncclient/run /etc/s6-overlay/s6-rc.d/dns/run \
    && printf 'longrun\n' > /etc/s6-overlay/s6-rc.d/ncclient/type \
    && printf 'longrun\n' > /etc/s6-overlay/s6-rc.d/dns/type \
    && touch /etc/s6-overlay/s6-rc.d/user/contents.d/ncclient \
    && touch /etc/s6-overlay/s6-rc.d/user/contents.d/dns

# Host networking is expected at runtime; the DNS server binds the Nebula IP in the host namespace.
ENV S6_KEEP_ENV=1
ENTRYPOINT ["/init"]
