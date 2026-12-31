# Build context is the uv workspace root. Only installed packages reach the runtime.
FROM python:3.12-slim AS builder
WORKDIR /app
RUN pip install --no-cache-dir uv==0.11.21
COPY pyproject.toml uv.lock ./
COPY pytossinvest/pyproject.toml pytossinvest/README.md pytossinvest/LICENSE ./pytossinvest/
COPY pytossinvest/src ./pytossinvest/src
COPY pytossinvest-mcp/pyproject.toml pytossinvest-mcp/README.md pytossinvest-mcp/LICENSE pytossinvest-mcp/NOTICE ./pytossinvest-mcp/
COPY pytossinvest-mcp/src ./pytossinvest-mcp/src
RUN uv sync --locked --no-editable --no-dev --package pytossinvest-mcp --extra redis --extra http

FROM python:3.12-slim
COPY --from=builder /app/.venv /app/.venv
RUN install -d -m 0700 -o 10001 -g 10001 /data
WORKDIR /data
USER 10001:10001
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    TOSSINVEST_TRANSPORT=http \
    TOSSINVEST_HTTP_HOST=0.0.0.0 \
    TOSSINVEST_HTTP_PORT=8000 \
    TOSSINVEST_STATE_BACKEND=redis

EXPOSE 8000
CMD ["pytossinvest-mcp"]
