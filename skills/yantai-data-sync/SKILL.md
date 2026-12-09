---
name: yantai-data-sync
description: 烟台取数、开机同步、发布版本校验、同步积压与清理预览的确定性与只读操作入口。用于回答“同步到哪了/为什么没更新/怎么补拉/能不能清理”，只调用项目现有命令，不替代发布、回滚和实际删除的业务审批。
---

# 烟台数据同步

## 触发词

烟台取数、开机同步、发布版本校验、同步积压、清理预览、ACK、基线、
Windows 镜像、`run_id` 校验、同步服务状态。

## 先看状态（只读）

```bash
set -a; . /etc/police-sync.env; set +a
cd /opt/police
./venv/bin/python scripts/yantai_sync_admin.py status
curl -s http://127.0.0.1:8090/api/sync/health
```

输出固定给：数据集 `yantai-core`、来源（发布 `trigger`）、最新 `run_id`、云端 `seq`、
`stream_epoch`、Windows 本地游标（`mirror/ACTIVE.json` 的 `seq`）、待确认数、最近错误
（`journalctl -u yantai-sync` 或 `state/sync.log`）。

## 常用确定性命令

| 目的 | 命令 |
| --- | --- |
| 补登记当前生效发布 | `python scripts/yantai_sync_admin.py backfill` |
| 补齐中断的交付意图 | `python scripts/yantai_sync_admin.py reconcile` |
| 校验某版本 | `python scripts/yantai_sync_admin.py status`，核对 `run_id` 与 `manifest_sha256` |
| 清理预览 | `python scripts/yantai_sync_admin.py prune-spool`（默认不删） |
| 签发/吊销设备 | `add-device --client-id ... --days 90` / `revoke --credential-id ...` |
| Windows 手动拉一轮 | `python scripts/yantai_sync_pull.py --base-url https://<主机>/api/sync --root <root> --token-file <DPAPI文件>` |

## 契约要点

- 客户端基地址必须包含挂载前缀：当前为 `https://<主机>/api/sync`。
- 控制面 `Cache-Control: private, no-store`；对象下载支持 `Range` + 强 ETag + `X-Content-SHA256`。
- 校验顺序：清单摘要 → 每个 core 资产的大小与 SHA-256 → 原子写 `ACTIVE.json` → 发 ACK。
- 410 表示游标过期或 epoch 更换，按 `/baselines/latest` 重建，不手工改游标。
- 默认投影是 0.05° 网格；精确图斑只在 `geometry_mode=precise` 的独立通道。

## 边界

- 不自动启用 CDSE/GEE 定时器，不改 `YANTAI_RETENTION_MODE`，不执行 `prune-spool --apply`。
- 发布、回滚、实际删除走既有角色权限与审计入口；本技能只做状态、补登记、重试与预览。
- 账本与暂存目录必须归运行账户所有；用 `sudo` 跑管理命令会造成 root 属主和 500。