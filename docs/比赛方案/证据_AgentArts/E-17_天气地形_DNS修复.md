# E-17 天气/地形工具 DNS 故障修复（2026-11-21）

## 现象

- AgentArts 30 题评测中，E19 `get_weather_window`、E20 `get_terrain_context` 返回：
  `HTTPSConnectionPool(host='api.open-meteo.com', port=443): Failed to resolve 'api.open-meteo.com' ([Errno -2] Name or service not known)`
- Agent 如实回答“天气/地形服务不可用”，没有编造数据；这是外部依赖故障，不是回答越界。

## 根因

服务器 `iZ2ze907s3a43tohamzlp2Z` 的 systemd-resolved 上游是阿里云内网 DNS：

```
DNS Servers: 100.100.2.136 100.100.2.138
```

实测 `nslookup baidu.com 100.100.2.136` 超时；而 `223.5.5.5`、`119.29.29.29` 能正常解析，直接用 `--resolve api.open-meteo.com:443:104.26.5.171` 访问返回 200。结论：**内网 DNS 上游不可达/被阻断，不是 Open-Meteo 服务故障**。

## 修复

新增 `/etc/systemd/resolved.conf.d/99-public-dns.conf`：

```ini
[Resolve]
DNS=223.5.5.5 119.29.29.29
FallbackDNS=8.8.8.8 1.1.1.1
```

然后：

```bash
sudo systemctl restart systemd-resolved
```

## 验证

```bash
resolvectl query api.open-meteo.com
# api.open-meteo.com: 51.81.167.44

curl -sS -m 15 -o /dev/null -w "%{http_code} %{remote_ip}\n" \
  "https://api.open-meteo.com/v1/forecast?latitude=37.132&longitude=120.222&hourly=temperature_2m"
# 200 51.81.167.44
```

工具直连（服务器本地/公网 HTTPS）：

```json
{"ok":true,"tool":"get_weather_window","data":{"metrics":{"precip_total_mm":6.2,"precip_max_daily_mm":5.3,"tmax_max_c":16.0,"tmin_min_c":-2.5,"wind_max_kmh":36.4},"flags":["dry_spell","freeze"],"source":"Open-Meteo"},"elapsed_ms":960}
{"ok":true,"tool":"get_terrain_context","data":{"elevation_m":166.0,"local_relief_m":33.0,"approx_slope_deg":1.7,"source":"Open-Meteo elevation"},"elapsed_ms":1803}
```

## 边界

- 修复只改服务器 DNS 配置，不改业务代码；systemd drop-in 会随重启保留。
- 服务器和 Tailscale Funnel 仍需保持运行。
- Open-Meteo 是外部免费服务；若其自身故障或网络再次阻断，工具会按既有逻辑返回 `ok=false` 并说明原因，不编造。
- 公网 DNS 依赖 `223.5.5.5`/`119.29.29.29` 的可用性；如企业网络要求内网 DNS，可把这两条换成可用的内网解析器。