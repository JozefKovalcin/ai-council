# syntax=docker/dockerfile:1

FROM node:22-slim AS web-builder
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.13-slim AS runtime
LABEL org.opencontainers.image.source="https://github.com/JozefKovalcin/ai-council" \
      org.opencontainers.image.description="AI Council local-first multi-agent workspace with AI platform observability"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AI_COUNCIL_HOST=0.0.0.0 \
    AI_COUNCIL_PORT=8765 \
    AI_COUNCIL_DATABASE=/data/council.sqlite3 \
    AI_COUNCIL_OLLAMA_URL=http://mock-ollama:11434

WORKDIR /app

COPY requirements-web.txt requirements-platform.txt ./
RUN pip install --no-cache-dir -r requirements-platform.txt

COPY pyproject.toml LICENSE README.md ./
COPY ai_council/ ./ai_council/
COPY observability/ ./observability/
COPY evals/ ./evals/
COPY --from=web-builder /src/web/dist /app/web/dist

RUN groupadd --gid 1000 council \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin council \
    && mkdir -p /data \
    && chown -R council:council /data /app

USER council
EXPOSE 8765

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=2).read()"]

CMD ["python", "-m", "observability.app"]
