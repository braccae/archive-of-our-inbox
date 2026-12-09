FROM docker.io/library/python:3.15-slim-trixie AS builder

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-install-project --no-dev
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable


FROM docker.io/library/python:3.15-slim-trixie

LABEL org.opencontainers.image.title="archive-of-our-inbox" \
      org.opencontainers.image.description="Unified multi-account Twisted IMAP/IMAPS server for AO3 Atom feeds and Git-backed Maildir" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git openssh-client ca-certificates tzdata tini \
 && rm -rf /var/lib/apt/lists/*

COPY --from=builder /app/.venv /app/.venv
COPY config/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY config/gitconfig /etc/archive-of-our-inbox/gitconfig
RUN chmod 0755 /usr/local/bin/entrypoint.sh \
 && chmod 0644 /etc/archive-of-our-inbox/gitconfig

WORKDIR /data
EXPOSE 993
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/entrypoint.sh"]
CMD ["serve"]
