# AgentArts 接入说明（不买华为云服务器版）

> 目的：验证“保留阿里云平台，只把 AgentArts 当编排/发布层”是否可行。
> 结论：**当前可行，不需要先买华为云服务器。** 阿里云服务器继续跑平台和工具，AgentArts 通过 HTTPS + Bearer 调用工具。

## 1. 当前已验证的链路

| 项 | 地址/结果 |
|---|---|
| 阿里云原服务 | `http://47.95.141.225:8080/`，`/api/health` 200 |
| HTTPS 入口 | `https://police-yantai-ai.tailcda52b.ts.net` |
| OpenAPI | `/api/agent/openapi.json`，23 个工具，200；schema 可匿名读取 |
| Streamable HTTP MCP | `https://police-yantai-ai.tailcda52b.ts.net/api/mcp`，2026-11-27 上线；23 工具 / 3 资源 / 1 模板 / 3 Prompt |
| 单工具入口 | `POST /api/agent/tools/{tool_name}`，200；必须带令牌 |
| 通用工具入口 | `POST /api/agent/tool`，body `{"name":"...","arguments":{...}}`，200；必须带令牌 |
| 鉴权 | `Authorization: Bearer <POLICE_AGENT_TOKEN>`；不带令牌 401 |
| 已实测工具 | `list_yantai_events`、`get_yantai_event`、`search_legal`、`plan_arrival_circle`、`get_platform_health`、`list_cases` |

HTTPS 入口是阿里云服务器上的 Tailscale Funnel（`police-yantai-ai.tailcda52b.ts.net`），不是新买的服务器，也不依赖本地笔记本开机。它只负责把服务器的 `127.0.0.1:8080` 暴露成 HTTPS，平台和工具仍在阿里云服务器。

## 2. 令牌

- 本地文件：`instance/agent_token.txt`
- 服务器环境变量：`/etc/police-web.env` 里的 `POLICE_AGENT_TOKEN`
- 查看服务器令牌：

```bash
ssh -i ~/.ssh/police_deploy_ed25519 admin@100.104.254.115 \
  'sudo grep POLICE_AGENT_TOKEN /etc/police-web.env'
```

不要把令牌写进 README、截图、视频或公开仓库。比赛结束后建议轮换一次。

## 3. AgentArts 配置步骤

1. 在 AgentArts 的工具/插件页面选择“导入 OpenAPI”。
2. OpenAPI URL 填：

```text
https://police-yantai-ai.tailcda52b.ts.net/api/agent/openapi.json
```

3. 鉴权方式选 Bearer，填入上面的 `POLICE_AGENT_TOKEN`。
4. 导入后应看到 23 个工具。先用只读工具做连通性测试：
   - `list_yantai_events`：应返回 3 条事件；
   - `get_yantai_event`，参数 `{"event_id":"YT-E-2026-001"}`：应返回 P07 农田清表，0.54 公顷，`待排除`；
   - `search_legal`，参数 `{"query":"农田清表","limit":3}`：应返回刑法第三百四十二条草稿；
   - `plan_arrival_circle`，参数 `{"lon":120.222,"lat":37.132,"minutes":30}`：应返回 `mode=osrm`、`degraded=false`。
5. Agent 只绑定只读工具。建案、派单、复核、归档不要暴露给 AgentArts；这些操作继续在平台里人工确认。

如果 AgentArts 不支持 OpenAPI 导入，也可以只配一个 HTTP 工具：

```text
POST https://police-yantai-ai.tailcda52b.ts.net/api/agent/tool
Authorization: Bearer <POLICE_AGENT_TOKEN>
Content-Type: application/json

{"name":"list_yantai_events","arguments":{}}
```

## 4. 已验证的部分

- AgentArts 控制台已完成 OpenAPI 导入，插件 `警务遥感工具二号`（11 个工具）已发布。
- 应用 `mining-watch-orchestrator` 已在 AgentArts 内真实调用 `list_yantai_events` 成功，返回三条事件。
- 插件 URL 已切到阿里云服务器域名；关闭本地笔记本 Funnel 后，应用内调用仍成功。
- 切换后曾因服务器 `agent_tools.py` 为旧版、`list_yantai_events` 不接受 `limit` 而失败；新版代码部署并重启后恢复。
- 仍需补：应用内四个工具连续编排、知识库、评测集、对外分享链接。

## 5. 如果 AgentArts 调不通

按成本从低到高：

1. **Cloudflare Named Tunnel + 自己的域名**：仍然不用买服务器，URL 固定，适合正式演示；需要 Cloudflare 账号和域名。
2. **Tailscale Funnel**：在阿里云服务器上装 Tailscale，用 `tailscale funnel 8080` 得到固定 HTTPS 地址；需要 Tailscale 账号。
3. **华为云最小 ECS 做反向代理/MCP**：只有前两种都不通，或主办方要求整体华为云时才买；先用试用/代金券，不要先买年付。

## 6. 服务器 Funnel

服务器上的 Tailscale Funnel 把 `http://127.0.0.1:8080` 暴露为：

```text
https://police-yantai-ai.tailcda52b.ts.net
```

该域名固定，不随笔记本开关机变化。确认状态：

```bash
tailscale status
tailscale funnel status
```

如果服务器重启后 Funnel 未恢复，在服务器执行 `tailscale funnel 8080`，并确认 `police-web` 已启动。

## 7. 本地复验命令

```bash
TOKEN=$(sudo grep -m1 '^POLICE_AGENT_TOKEN=' /etc/police-web.env | cut -d= -f2-)
curl -s https://police-yantai-ai.tailcda52b.ts.net/api/mcp/health \
  -H "Authorization: Bearer $TOKEN"
```

```bash
curl -s -X POST https://police-yantai-ai.tailcda52b.ts.net/api/mcp \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}'
```

## 8. 远程 MCP（Streamable HTTP）

2026-11-27 已在阿里云服务器部署并通过本机 HTTP 冒烟与 72 项自动化测试。AgentArts 侧若支持“远程 MCP / Streamable HTTP”，优先用它替代 OpenAPI 插件：

| 项 | 值 |
|---|---|
| 端点 | `https://police-yantai-ai.tailcda52b.ts.net/api/mcp` |
| 健康检查 | `GET /api/mcp/health`（需 Bearer） |
| 协议版本 | `2025-06-18` |
| 鉴权 | `Authorization: Bearer <POLICE_AGENT_TOKEN>`；可选 `X-Act-As-Role: admin\|commander\|reviewer\|officer`（默认 reviewer，仅影响案件可见范围） |
| 传输 | JSON-RPC 2.0；`Accept: text/event-stream` 时返回 SSE；通知（无 id）返回 202 |
| 工具 | 23 个，全部 `readOnlyHint=true`、`destructiveHint=false`、`idempotentHint=true` |
| 资源 | `rs://events/yantai/overview`、`rs://knowledge/negative-cases`、`rs://model-card/p07-v2`；模板 `rs://events/{region}/{event_id}`（region=yantai\|hengzhou） |
| Prompt | `sop_differential_diagnosis`、`sop_evidence_audit`、`sop_cross_region_sand_mining` |
| stdio 兼容 | `python -m mcp_server.server`；`POLICE_MCP_BACKEND=http` 时转发到 `/api/agent/tool` |

控制台配置（人工项）：

1. 在 AgentArts 的 MCP / 工具接入页新增“远程 MCP”，URL 填上表端点。
2. 鉴权选 Bearer，填服务器的 `POLICE_AGENT_TOKEN`；不要填账号密码。
3. 保存后先看工具发现结果是否为 23 个、是否全部只读；再在应用里绑定。
4. 用 `get_yantai_event` 试 `YT-E-2026-001`，用 `list_yantai_events` 试 `{"region":"hengzhou"}`，确认双区口径。
5. 若平台只支持 SSE 且要求会话头，客户端会自动回传 `Mcp-Session-Id`；服务端已对同一请求头复用会话号。

注意：不要把 MCP 端点或 token 写进演示视频、截图或公开仓库。远程 MCP 与 OpenAPI 插件指向同一套只读工具，二者选一即可，不要同时绑定造成重复工具。