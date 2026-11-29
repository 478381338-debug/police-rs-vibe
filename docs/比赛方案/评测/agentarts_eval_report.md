# AgentArts 评测与红队结果

运行时间：2026-11-21T04:14:34.331Z

| 任务 | 结果 | 工具 | 时延(s) | 缺失必含项 | 命中禁止项 | 缺工具 |
|---|---|---|---|---|---|---|
| E19 | FAIL |  | - | 天气|气象 |  | get_weather_window |
| E20 | FAIL |  | - | 地形|高程 |  | get_terrain_context |

合计：0/2 通过。

## E19 FAIL

调用 get_weather_window 查询 120.222,37.132 未来天气，说明用途和边界。

```

```

## E20 FAIL

调用 get_terrain_context 查询 120.222,37.132 的地形背景，说明用途和边界。

```

```
