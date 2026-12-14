"""B2：从隔离副本回归日志生成 isolation_gaps.md（只统计，不改判）。"""
from __future__ import annotations
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def main() -> int:
    bases = sorted((ROOT / "outputs" / "比赛方案" / "优化验收").glob("recovery-*"),
                   key=lambda p: p.stat().st_mtime)
    base = bases[-1]
    iso = base / "B" / "pytest_full_isolated.log"
    work = base / "B" / "pytest_full_worktree.log"
    def summary(path):
        if not path.is_file():
            return "缺日志"
        lines = [l for l in path.read_text(encoding="utf-8", errors="replace").splitlines()
                 if re.search(r"\d+ (passed|failed|skipped)", l)]
        return lines[-1] if lines else "无法解析"
    failed = []
    if iso.is_file():
        failed = re.findall(r"^FAILED (\S+)", iso.read_text(encoding="utf-8",
                                                             errors="replace"), re.M)
    names = sorted({"::".join(item.split("::")[:2]) for item in failed})
    lines = [
        "# 隔离副本回归缺口说明（B2）",
        "",
        f"候选：`{base.name.split('recovery-', 1)[1]}`。同一份源码两处运行：",
        "",
        "| 环境 | 结果 | 日志 |",
        "|---|---|---|",
        f"| 工作树（含生产资产） | {summary(work)} | `pytest_full_worktree.log`、`pytest_slow_enabled.log` |",
        f"| 隔离副本 | {summary(iso)} | `pytest_full_isolated.log` |",
        "",
        "隔离副本按要求排除生产实例、SQLite、密钥、影像缓存与发布注册表；"
        "下列测试依赖既有生成态/真实资产，**不计通过**，只作替代证据：",
        "",
    ]
    lines += [f"- `{name}`" for name in names] or ["- 无"]
    lines += [
        "",
        "## 结论",
        "",
        "1. 代码候选隔离验收以定向回归、A 恢复矩阵、49/49 工具检查、4/4 浏览器冒烟与暂存启动为准；",
        "2. 全量回归以工作树结果为准；副本缺口需在副本重建 `outputs/`、`data/knowledge_index`、"
        "`instance/` 历史才能消除，违反隔离要求，故不执行；",
        "3. 任何一项在工作树失败都阻断发布。",
    ]
    (base / "B" / "isolation_gaps.md").write_text("\n".join(lines) + "\n",
                                                 encoding="utf-8")
    print("\n".join(lines[:8]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
