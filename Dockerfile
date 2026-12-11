# Remote connector image: `icloud-domain-mail serve-http` behind the hosting platform's TLS proxy.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    ICLOUD_DOMAIN_MAIL_CONFIG=/app/config.toml

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-compile . && rm -rf /src

WORKDIR /app
COPY deploy/config.toml /app/config.toml
RUN useradd --system --uid 10001 --home /app mail \
    && mkdir -p /data && chown mail /data
USER mail

EXPOSE 8787
CMD ["icloud-domain-mail", "serve-http", "--host", "0.0.0.0", "--port", "8787"]
