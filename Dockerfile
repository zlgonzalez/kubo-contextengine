FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir uv==0.6.14

COPY pyproject.toml uv.lock AGENT_GUIDE.md ./
COPY src ./src
COPY migrations ./migrations

RUN uv sync --frozen --no-dev \
    && groupadd --gid 10001 contextengine \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin contextengine \
    && chown -R 10001:10001 /app

ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
USER 10001:10001

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"

CMD ["kubo-ctx", "serve", "--api", "--mcp", "http", "--host", "0.0.0.0", "--port", "8080"]
