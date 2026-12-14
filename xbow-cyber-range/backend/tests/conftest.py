# -*- coding: utf-8 -*-
"""pytest 全局配置：在导入 app 前固定测试环境（独立 SQLite、禁用 MCP 挂载）。"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
_DB = os.path.join(tempfile.gettempdir(), "xbow_pytest.db").replace("\\", "/")
for _suffix in ("", "-wal", "-shm"):
    try:
        os.remove(_DB + _suffix)
    except OSError:
        pass

os.environ["XBOW_CYBER_RANGE_DATABASE_URL"] = f"sqlite:///{_DB}"
os.environ["XBOW_CYBER_RANGE_REAPER_INTERVAL_SECONDS"] = "3600"  # 测试期间不跑 reaper
os.environ["XBOW_CYBER_RANGE_MCP_HTTP_PATH"] = ""                # 不挂载 MCP（避免会话管理器）

# 任何 docker 调用都应被测试 monkeypatch；这里默认指向不存在的 endpoint
# （Windows=npipe / Linux=unix socket），ping_fast 会快速失败。
if not os.environ.get("XBOW_CYBER_RANGE_DOCKER_HOST"):
    os.environ["XBOW_CYBER_RANGE_DOCKER_HOST"] = "tcp://127.0.0.1:59999"

sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(scope="session", autouse=True)
def _init_db():
    """建表（含 ensure_schema 迁移）与种子管理员，供所有用例使用。"""
    from app.database import init_db

    init_db()
    from app import auth, models
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        if db.query(models.User).first() is None:
            db.add(models.User(
                username="admin",
                hashed_password=auth.hash_password("admin123"),
                is_admin=True,
            ))
            db.commit()
    finally:
        db.close()
    yield
