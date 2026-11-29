#!/usr/bin/env bash
# 华为云部署验收：健康检查 + worker 数 + Redis 连通性。
# 用法：./verify.sh https://police.example.gov.cn
set -euo pipefail

BASE="${1:-https://police.example.gov.cn}"

echo "== health =="
curl -fsS "$BASE/api/health" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print(json.dumps({
    "status": d.get("status"),
    "db": d.get("db"),
    "db_backend": d.get("db_backend"),
    "cache": d.get("cache"),
    "storage": d.get("storage"),
}, ensure_ascii=False, indent=2))
assert d.get("db_backend") == "postgres", "db_backend 不是 postgres"
assert (d.get("cache") or {}).get("backend") == "redis", "cache 不是 redis"
assert (d.get("storage") or {}).get("backend") == "obs", "storage 不是 obs"
assert d.get("status") == "ok", "health status 不是 ok"
'

echo "== workers =="
COUNT="$(pgrep -fc 'uvicorn app.main:app' || true)"
echo "uvicorn processes: $COUNT"
if [ "$COUNT" -lt 2 ]; then
  echo "期望至少 2 个 uvicorn worker" >&2
  exit 1
fi

echo "== redis =="
if command -v redis-cli >/dev/null 2>&1; then
  redis-cli -u "${POLICE_REDIS_URL:?POLICE_REDIS_URL 未设置}" ping
else
  echo "redis-cli 未安装，跳过（可在 DCS 控制台确认）"
fi

echo "OK"