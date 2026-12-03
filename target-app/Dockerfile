# One image for storefront, orders, inventory and the load generator.
# The container command picks which one runs, e.g.
#   uvicorn services.orders.main:app --host 0.0.0.0 --port 8000
#   python -m loadgen.loadgen

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY pyproject.toml uv.lock* ./
RUN uv sync --no-dev --no-install-project

COPY . .

# Non-root user; /var/lib/redline holds state that must survive restarts (run context, fault knobs).
RUN useradd --system --uid 10001 --home-dir /app redline \
    && mkdir -p /var/lib/redline \
    && chown redline:redline /var/lib/redline
USER redline

EXPOSE 8000 8090
CMD ["uvicorn", "services.storefront.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
