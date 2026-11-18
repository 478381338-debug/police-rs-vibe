# AgentArts 接入说明（不买华为云服务器版）

> 目的：验证“保留阿里云平台，只把 AgentArts 当编排/发布层”是否可行。
> 结论：**当前可行，不需要先买华为云服务器。** 阿里云服务器继续跑平台和工具，AgentArts 通过 HTTPS + Bearer 调用工具。

## 1. 当前已验证的链路

| 项 | 地址/结果 |
|---|---|
| 阿里云原服务 | `http://47.95.141.225:8080/`，`/api/health` 200 |
| HTTPS 入口 | `https://dual-richardson-beijing-favors.trycloudflare.com` |
| OpenAPI | `/api/agent/openapi.json`，11 个工具，200；schema 可匿名读取 |
| 单工具入口 | `POST /api/agent/tools/{tool_name}`，200；必须带令牌 |
| 通用工具入口 | `POST /api/agent/tool`，body `{"name":"...","arguments":{...}}`，200；必须带令牌 |
| 鉴权 | `Authorization: Bearer <POLICE_AGENT_TOKEN>`；不带令牌 401 |
| 已实测工具 | `list_yantai_events`、`get_yantai_event`、`search_legal`、`plan_arrival_circle`、`get_platform_health`、`list_cases` |

HTTPS 入口是阿里云服务器上的 Cloudflare Quick Tunnel，不是新买的服务器。它只负责把 `127.0.0.1:8080` 暴露成 HTTPS，平台和工具仍在本机。

## 2. 令牌

- 本地文件：`instance/agent_token.txt`
- 服务器环境变量：`/etc/police-web.env` 里的 `POLICE_AGENT_TOKEN`
- 查看服务器令牌：

```bash
ssh -i ~/.ssh/police_deploy_ed25519 admin@47.95.141.225 \
  'sudo grep POLICE_AGENT_TOKEN /etc/police-web.env'
```

不要把令牌写进 README、截图、视频或公开仓库。比赛结束后建议轮换一次。

## 3. AgentArts 配置步骤

1. 在 AgentArts 的工具/插件页面选择“导入 OpenAPI”。
2. OpenAPI URL 填：

```text
https://dual-richardson-beijing-favors.trycloudflare.com/api/agent/openapi.json
```

3. 鉴权方式选 Bearer，填入上面的 `POLICE_AGENT_TOKEN`。
4. 导入后应看到 11 个工具。先用只读工具做连通性测试：
   - `list_yantai_events`：应返回 3 条事件；
   - `get_yantai_event`，参数 `{"event_id":"YT-E-2026-001"}`：应返回 P07 农田清表，0.54 公顷，`待排除`；
   - `search_legal`，参数 `{"query":"农田清表","limit":3}`：应返回刑法第三百四十二条草稿；
   - `plan_arrival_circle`，参数 `{"lon":120.222,"lat":37.132,"minutes":30}`：应返回 `mode=osrm`、`degraded=false`。
5. Agent 只绑定只读工具。建案、派单、复核、归档不要暴露给 AgentArts；这些操作继续在平台里人工确认。

如果 AgentArts 不支持 OpenAPI 导入，也可以只配一个 HTTP 工具：

```text
POST https://dual-richardson-beijing-favors.trycloudflare.com/api/agent/tool
Authorization: Bearer <POLICE_AGENT_TOKEN>
Content-Type: application/json

{"name":"list_yantai_events","arguments":{}}
```

## 4. 还没验证的部分

- **AgentArts 控制台里的实际导入和调用**：需要你的华为云账号，我这边没有登录态。
- **华为云出网是否允许访问 `trycloudflare.com`**：需要你在 AgentArts 里点一次测试；如果被拦，换 named tunnel 或域名。
- **Quick Tunnel 的稳定性**：URL 在 cloudflared 重启后会变，不适合作为最终提交地址；只适合现在做接入验证。

## 5. 如果 AgentArts 调不通

按成本从低到高：

1. **Cloudflare Named Tunnel + 自己的域名**：仍然不用买服务器，URL 固定，适合正式演示；需要 Cloudflare 账号和域名。
2. **Tailscale Funnel**：在阿里云服务器上装 Tailscale，用 `tailscale funnel 8080` 得到固定 HTTPS 地址；需要 Tailscale 账号。
3. **华为云最小 ECS 做反向代理/MCP**：只有前两种都不通，或主办方要求整体华为云时才买；先用试用/代金券，不要先买年付。

## 6. 恢复 Quick Tunnel

服务器重启后，Cloudflare Quick Tunnel 不会自动恢复。登录服务器执行：

```bash
cloudflared tunnel --url http://127.0.0.1:8080 --no-autoupdate
```

日志里会打印新的 `https://*.trycloudflare.com` 地址。正式提交前建议改成 named tunnel 或 systemd 服务。

## 7. 本地复验命令

```bash
TOKEN=$(cat instance/agent_token.txt)
curl -s https://dual-richardson-beijing-favors.trycloudflare.com/api/agent/openapi.json \
  -H "Authorization: Bearer $TOKEN" | head -c 300
```

```bash
curl -s -X POST \
  https://dual-richardson-beijing-favors.trycloudflare.com/api/agent/tools/get_yantai_event \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"event_id":"YT-E-2026-001"}'
```