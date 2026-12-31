# syntax=docker/dockerfile:1.7

# The frontend compiler is not shipped in the runtime image.
FROM node:24-bookworm-slim AS frontend-build
WORKDIR /build
RUN npm install --global pnpm@10.15.1
COPY package.json pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY client ./client
COPY app ./app
COPY public ./public
COPY vite.client.config.ts tsconfig.json postcss.config.mjs ./
RUN pnpm build

# Keep the wheel runtime identical during testing and deployment.
FROM python:3.12-slim-bookworm AS python-base
RUN --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install --yes --no-install-recommends libstdc++6 ca-certificates

FROM python-base AS backend-build
WORKDIR /build
COPY backend/requirements.txt ./backend/requirements.txt
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --only-binary=rapidfuzz --no-cache-dir -r backend/requirements.txt
COPY backend/app ./backend/app
COPY backend/tests ./backend/tests
COPY backend/demo.py ./backend/demo.py
COPY app/data ./app/data
RUN PYTHONPATH=/build/backend /opt/venv/bin/python -m pytest backend/tests -q

FROM python-base AS runtime
RUN groupadd --gid 10001 procure && useradd --uid 10001 --gid procure --create-home procure \
    && mkdir -p /var/lib/procure && chown procure:procure /var/lib/procure
WORKDIR /srv/procure
COPY --from=backend-build /opt/venv /opt/venv
COPY --from=backend-build /build/backend/app ./backend/app
COPY --from=backend-build /build/app/data ./app/data
COPY --from=frontend-build /build/client-dist ./client-dist
ENV PATH="/opt/venv/bin:$PATH" PYTHONPATH=/srv/procure/backend \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PROCUREMENT_DB=/var/lib/procure/procure.db
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
