"""测试隔离：避免 open_watch_job 默认把临时注册表写入正式 data 缓存。"""
from __future__ import annotations

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolate_open_watch_cache(tmp_path_factory):
    from mining_watch import open_watch_job
    original = getattr(open_watch_job, "CACHE_BASE", None)
    tmp = tmp_path_factory.mktemp("open_watch_cache")
    try:
        open_watch_job.CACHE_BASE = tmp
    except Exception:
        pass
    yield
    if original is not None:
        open_watch_job.CACHE_BASE = original
