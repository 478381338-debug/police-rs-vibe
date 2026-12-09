"""独立同步控制服务（方案 §3、§5.3）。

只挂 `/api/sync/v1` 路由，不挂案件、证据和站点口令；由 systemd 常驻在
127.0.0.1:8090，经单位 HTTPS 入口（当前为 Tailscale Funnel）暴露。
启动命令：
  uvicorn app.sync_service:app --host 127.0.0.1 --port 8090 --workers 1
"""
from __future__ import annotations

import os

from fastapi import FastAPI

from app import yantai_sync
from app.yantai_sync_api import NoStoreMiddleware, router

app = FastAPI(title="Yantai Incremental Sync", version="1.0",
              docs_url=None, redoc_url=None,
              openapi_url=None if os.environ.get(
                  "POLICE_DISABLE_DOCS", "1") not in {"0", "false"} else "/openapi.json")
app.add_middleware(NoStoreMiddleware)
app.include_router(router)


@app.on_event("startup")
def _startup() -> None:
    yantai_sync.init_db()
    result = yantai_sync.reconcile()
    if result.get("pending"):
        print(f"[sync] 启动补齐交付意图：{result}", flush=True)


@app.get("/api/sync/health")
def health() -> dict:
    state = yantai_sync.channel_state()
    return {"ok": True, "channel": state["channel"],
            "stream_epoch": state["stream_epoch"], "seq": state["last_seq"],
            "time": yantai_sync.now_iso()}