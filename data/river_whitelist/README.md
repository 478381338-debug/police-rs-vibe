# 河道业务白名单（合规核对层）

本目录只放**有权部门提供的真实红线/许可/施工公告**，用于把遥感物理发现与合法作业分开。
在文件为空时，系统对每个候选输出 `compliance_status = "待核查合规性"`，不会把
“未接入白名单”写成“违法”，也不会补 0。

## 文件命名与类型

| 文件 | `properties.kind` | 用途 |
|---|---|---|
| `river_blue_line.geojson` | `river_blue_line` | 河道蓝线/管理范围；命中只提示“需核对管理范围”，不自动放行 |
| `sand_permits.geojson` | `sand_permit` | 合法采砂许可证范围；命中且日期在有效期内 → `authorized_activity` |
| `dredging_projects.geojson` | `dredging_project` | 水利清淤/疏浚施工范围；命中且日期有效 → `authorized_activity` |

也接受同目录下任意 `*.geojson`，`kind` 取属性值，缺省用文件名。

## 要素属性

```json
{
  "type": "Feature",
  "geometry": {"type": "Polygon", "coordinates": [[[121.0, 37.5], "...", [121.0, 37.5]]]},
  "properties": {
    "kind": "sand_permit",
    "name": "××河段采砂许可",
    "permit_no": "鲁采砂许〔2026〕001 号",
    "valid_from": "2026-01-01",
    "valid_to": "2026-12-31",
    "issuer": "××市水利局",
    "source_url": "（可追溯的公告链接，可选）",
    "note": "许可范围与开采深度以许可证附图为准"
  }
}
```

## 规则

1. **日期**：`valid_from`/`valid_to` 为 `YYYY-MM-DD`；观测日期不在窗口内不视为授权。
2. **几何**：WGS84（EPSG:4326），多边形；系统按候选中心点做点面判断。
3. **不覆盖物理事实**：授权只改写 `compliance`，不删除候选的观测指标；审计时仍可追溯。
4. **不得伪造**：没有正式许可文件时保持文件为空，不要用估计范围代替。
5. **更新留痕**：替换文件时保留版本日期与来源，建议文件名带 `_20261231` 后缀并在提交说明中登记。

## 与模型的关系

- 非法采砂 A1/A2、侵占 B、水体异常 C1–C4 的物理判据不读取本目录；
- 只有融合输出阶段的 `authorized_activity` 与 `compliance_status` 读取；
- 因此拿到新红线后**不需要改模型代码**，下一次运行自动生效。