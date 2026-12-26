"""本地隔离演示启动器：统一受控实例 + 自动初始化种子 + 一次性口令 + 本机回环。

用法：
    python scripts/local_demo.py --port 8000
    python scripts/local_demo.py --instance-dir .tmp/demo_instance --port 8000

特性：
- 始终在同一 POLICE_INSTANCE_DIR 内完成种子初始化与服务启动，杜绝“种子库与服务库分离”；
- 默认启用 --auto-seed，自动写入合成演练存储、演示案件、2 条评测样条与合成主动查漏批次；
- 若外部已设置 POLICE_DEMO_PASSWORD_<ROLE> 则沿用（供同会话评测脚本共享），否则进程内随机生成且仅打印于终端。
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _seed_into_instance(instance: Path) -> None:
    """在同一实例环境变量就绪后执行种子初始化。"""
    import importlib
    from app import db, case_store

    # 确保模块使用最新的 POLICE_INSTANCE_DIR
    importlib.reload(db)
    importlib.reload(case_store)
    from scripts import seed_material_demo as smd
    import json

    out_path = ROOT / "data" / "material_impact" / "store.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fixture = json.loads((ROOT / "data" / "eval_fixtures" / "02_更正回放输入.json").read_text(encoding="utf-8"))
    from app import material_impact
    material_impact.seed_demo_store(fixture, out_path)
    smd.ensure_synthetic_demo_case()
    smd.ensure_eval_seed_events()
    smd.ensure_synthetic_audit_batch()
    print(f"[seed] 已在同一隔离实例初始化演示案件、评测样条、更正存储与合成盲审批次: {instance}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="生态警务遥感平台本地隔离演示启动器")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--instance-dir", default="", help="指定受控隔离实例目录；留空则新建临时目录")
    parser.add_argument("--no-seed", action="store_true", help="跳过自动初始化合成种子")
    args = parser.parse_args()

    os.chdir(ROOT)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    if args.instance_dir:
        instance = Path(args.instance_dir).resolve()
        instance.mkdir(parents=True, exist_ok=True)
    elif os.environ.get("POLICE_INSTANCE_DIR"):
        instance = Path(os.environ["POLICE_INSTANCE_DIR"]).resolve()
        instance.mkdir(parents=True, exist_ok=True)
    else:
        instance = Path(tempfile.mkdtemp(prefix="police-demo-instance-"))

    os.environ["POLICE_INSTANCE_DIR"] = str(instance)
    os.environ.setdefault("POLICE_DEMO_MODE", "1")
    os.environ.setdefault("POLICE_AGENT_LLM_ENABLED", "0")
    os.environ.setdefault("POLICE_INSTANCE_ID", f"inst-{secrets.token_hex(6)}")

    passwords: dict[str, str] = {}
    for role in ("admin", "commander", "officer", "reviewer"):
        env_key = f"POLICE_DEMO_PASSWORD_{role.upper()}"
        val = os.environ.get(env_key, "").strip()
        if not val:
            val = secrets.token_urlsafe(9)
            os.environ[env_key] = val
        passwords[role] = val

    if not args.no_seed:
        _seed_into_instance(instance)

    suppress_pw = os.environ.get("POLICE_SUPPRESS_BANNER_PASSWORDS", "0").strip().lower() in {"1", "true", "yes", "on"}
    print("=" * 64)
    print("本地隔离演示已启动（仅本机回环；数据为合成/公开样例）")
    print(f"实例标识: {os.environ['POLICE_INSTANCE_ID']}")
    print(f"评委导航: http://{args.host}:{args.port}/judge")
    print(f"烟台预警: http://{args.host}:{args.port}/yantai")
    print(f"三维沙盘: http://{args.host}:{args.port}/yantai/p07")
    print(f"主动查漏: http://{args.host}:{args.port}/yantai/audit")
    print(f"智能协办: http://{args.host}:{args.port}/agent")
    print(f"逐格更正: http://{args.host}:{args.port}/yantai/review")
    print(f"实例目录: {instance}")
    if not suppress_pw:
        print("本次临时演示口令（退出即失效，请勿写入公开材料）：")
        for role, pw in passwords.items():
            print(f"  {role:9s} / {pw}")
    print("=" * 64, flush=True)

    import uvicorn

    uvicorn.run("app.main:app", host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
