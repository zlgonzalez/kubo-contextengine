# Production multi-stage Dockerfile for Kubo Context Engine Query Server (MCP + FastAPI)
FROM python:3.12-slim AS builder

WORKDIR /app
RUN pip install --no-cache-dir uv
COPY pyproject.toml AGENT_GUIDE.md ./
COPY src/ ./src/
COPY migrations/ ./migrations/
RUN uv pip install --system --no-cache .

FROM python:3.12-slim AS runtime
WORKDIR /app
RUN useradd --create-home --shell /bin/bash appuser
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin/kubo-ctx /usr/local/bin/kubo-ctx
COPY --from=builder /app/migrations /app/migrations
USER appuser

EXPOSE 8080
CMD ["kubo-ctx", "serve", "--api", "--host", "0.0.0.0", "--port", "8080"]
