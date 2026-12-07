FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    POLICE_INSTANCE_DIR=/app/instance

# 国内/代理网络下 http 源可能被拦截，改用 https 源再装 libexpat1。
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list /etc/apt/sources.list.d/* 2>/dev/null || true \
    && apt-get update && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --create-home appuser

COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser crawler ./crawler
COPY --chown=appuser:appuser mining_watch ./mining_watch
COPY --chown=appuser:appuser mcp_server ./mcp_server
COPY --chown=appuser:appuser scripts ./scripts
COPY --chown=appuser:appuser web ./web
COPY --chown=appuser:appuser matlab ./matlab
COPY --chown=appuser:appuser arcgis ./arcgis
COPY --chown=appuser:appuser config_yantai_evidence.yaml ./config_yantai_evidence.yaml

RUN mkdir -p /app/instance /app/logs /app/data/cache /app/data/thumbs /app/data/zhangqiu /app/data/external \
    && chown -R appuser:appuser /app/instance /app/logs /app/data

USER appuser
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health/ready', timeout=4)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]