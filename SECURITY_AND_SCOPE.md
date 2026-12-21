# 安全与范围说明（v1.2.1）

- 本源码包不包含生产数据库、真实案件、未授权影像、`.env` 或生产密钥。
- 应用代码不再内置演示账号默认口令：`app/case_store.py` 的 `demo_password()` 优先读取 `POLICE_DEMO_PASSWORD_<ROLE>` / `POLICE_DEMO_PASSWORD`，未配置时仅在进程内生成随机口令；`scripts/local_demo.py` 会在临时实例中生成并只打印到终端。
- `tests/`、`tools/`、`scripts/` 中出现的演示口令字符串仅用于离线测试夹具/历史对照脚本，不是生产凭据；公网部署必须设置 `POLICE_DEMO_MODE=0` 并设置独立管理员口令。
- `docs/` 中的评测题集、更正回放输入与评分表仅含合成/演练数据；真实数据和授权材料另按授权范围提供。
- 法条知识库 `data/legal/knowledge_base.json` 为草稿，`review_status=draft_requires_legal_review`，需法制复核。
- 本包不包含真实出警、执法定性或违法概率输出；平台结果仅用于辅助复核，正式业务操作保留人工确认。
