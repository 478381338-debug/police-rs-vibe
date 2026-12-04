"""警务遥感应用包。

导入时读取仓库根 `.env`（若存在），保证本地脚本与 Web 进程看到同一组
环境变量；已注入的变量优先，任何值都不会被打印。
"""
try:  # 仓库根在 sys.path（本地脚本/uvicorn/Docker 均满足）
    from dotenv_lite import load_dotenv as _load_dotenv

    _load_dotenv()
except Exception:  # noqa: BLE001 - 缺 .env 或非仓库运行方式时静默跳过
    pass