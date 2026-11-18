# 警务遥感只读 MCP Server

给 AgentArts / 其他 MCP 客户端暴露平台已有的只读工具。P0 不依赖模型，不需要先买 token。

## 启动

同机模式（默认，直接调用 `app.agent_tools`）：

```bash
python mcp_server/server.py
```

远程模式（MCP Server 单独部署，工具请求回平台）：

```bash
POLICE_MCP_BACKEND=http \
POLICE_PLATFORM_URL=http://127.0.0.1:8080 \
POLICE_AGENT_TOKEN=<服务令牌> \
python mcp_server/server.py
```

`POLICE_AGENT_TOKEN` 在平台 `.env` 里设置；MCP 客户端用 stdio 启动本进程。

## MCP 客户端配置示例

```json
{
  "mcpServers": {
    "police-remote-sensing": {
      "command": "E:\\警务遥感\\.venv\\Scripts\\python.exe",
      "args": ["E:\\警务遥感\\mcp_server\\server.py"],
      "env": {
        "POLICE_MCP_BACKEND": "local"
      }
    }
  }
}
```

远程模式把 `POLICE_MCP_BACKEND` 改成 `http`，并加 `POLICE_PLATFORM_URL`、`POLICE_AGENT_TOKEN`。

## 工具

| 工具 | 作用 | 主要参数 |
|---|---|---|
| `get_platform_health` | 案件/证据统计、数据库路径 | 无 |
| `get_yantai_overview` | 烟台试点总览、数据状态、能力边界 | 无 |
| `list_yantai_events` | 烟台事件列表，支持过滤/排序 | `domain/status/event_type/bbox/since/until/limit` |
| `get_yantai_event` | 单条事件详情 | `event_id` |
| `get_p07_assessment` | 2025 v2 全年候选摘要（68/363.28） | `limit` |
| `search_legal` | 17 条草稿法条检索 | `query/hazard/limit` |
| `get_legal_checklist` | 取证清单 | `query/hazard/limit` |
| `list_cases` | 当前可见案件 | `status/limit` |
| `get_case` | 案件 + 任务/证据/复核 | `case_id` |
| `get_evidence_chain` | 证据链校验（可深校验） | `case_id/deep` |
| `plan_arrival_circle` | OSRM 30 分钟到达圈 | `lon/lat/minutes/force` |

## 边界

- 全部只读；没有建案、派单、复核、归档工具。
- 候选不是违法认定；法条是 `draft_requires_legal_review`；规则评分未校准。
- 到达圈是估算，不是真实车流；观测缺口没有几何，不能定位。
- 工具返回会截断长列表/长文本（`MAX_ITEMS=20`、`MAX_RESULT_CHARS=12000`），完整数据仍在平台页面。