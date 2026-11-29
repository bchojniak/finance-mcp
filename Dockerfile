# syntax=docker/dockerfile:1

FROM debian:bookworm-slim AS tunnel-client-download
ARG TARGETARCH
ARG TUNNEL_CLIENT_VERSION=v0.0.10
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl unzip \
    && rm -rf /var/lib/apt/lists/*
RUN set -eux; \
    case "$TARGETARCH" in \
        amd64) release_arch='amd64' ;; \
        arm64) release_arch='arm64' ;; \
        *) echo "Unsupported architecture: $TARGETARCH" >&2; exit 1 ;; \
    esac; \
    release_base="https://github.com/openai/tunnel-client/releases/download/${TUNNEL_CLIENT_VERSION}"; \
    curl -fsSLo /tmp/SHA256SUMS.txt "${release_base}/SHA256SUMS.txt"; \
    asset="$(awk '{name=$2; sub(/^\\*/, "", name); print name}' /tmp/SHA256SUMS.txt \
        | grep -E "linux[_-]${release_arch}\\.zip$" | head -n 1)"; \
    test -n "$asset"; \
    curl -fsSLo "/tmp/$asset" "${release_base}/${asset}"; \
    expected="$(awk -v asset="$asset" '{name=$2; sub(/^\\*/, "", name); if (name == asset) print $1}' /tmp/SHA256SUMS.txt)"; \
    test -n "$expected"; \
    (cd /tmp && echo "$expected  $asset" | sha256sum -c -); \
    mkdir -p /tmp/tunnel-client; \
    unzip -q "/tmp/$asset" -d /tmp/tunnel-client; \
    find /tmp/tunnel-client -type f -name tunnel-client -exec cp '{}' /out-tunnel-client \;; \
    test -x /out-tunnel-client || chmod +x /out-tunnel-client

FROM python:3.12-slim-bookworm AS runtime
COPY --from=ghcr.io/astral-sh/uv:0.8.15 /uv /uvx /bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl gosu \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 finance \
    && useradd --uid 10001 --gid finance --home-dir /app --shell /usr/sbin/nologin finance

WORKDIR /app/finance-mcp-server
COPY README.md /app/README.md
COPY finance-mcp-server/pyproject.toml finance-mcp-server/uv.lock ./
RUN uv sync --frozen --no-dev
COPY finance-mcp-server/*.py ./

COPY --from=tunnel-client-download /out-tunnel-client /usr/local/bin/tunnel-client
COPY --from=docker.io/tailscale/tailscale:v1.102.2 /usr/local/bin/tailscaled /usr/local/bin/tailscale /usr/local/bin/
COPY deploy/entrypoint.sh /app/bin/entrypoint.sh
RUN chmod +x /app/bin/entrypoint.sh /usr/local/bin/tunnel-client /usr/local/bin/tailscale /usr/local/bin/tailscaled \
    && mkdir -p /data \
    && chown -R finance:finance /app /data \
    && chmod 0700 /data

ENV PLUGGY_API_BASE_URL=https://api.pluggy.ai \
    FINANCE_MCP_READ_ONLY=true \
    FINANCE_MCP_TRANSPORT=streamable-http \
    FINANCE_MCP_HOST=127.0.0.1 \
    FINANCE_MCP_PORT=8000 \
    HEALTH_LISTEN_ADDR=127.0.0.1:8081 \
    OPEN_WEB_UI=false

ENTRYPOINT ["/app/bin/entrypoint.sh"]
