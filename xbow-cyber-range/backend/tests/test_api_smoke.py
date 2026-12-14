# -*- coding: utf-8 -*-
"""API 冒烟回归：启动/登录/列表/设置 + 就绪探测 + 连接池零占用。"""
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.main as main_mod
from app.database import SessionLocal, engine


def test_core_api_smoke_and_pool_clean():
    with TestClient(main_mod.app) as client:
        # 1. 健康与就绪（ready 会真正触 DB）
        r = client.get("/api/health")
        assert r.status_code == 200
        r = client.get("/api/health/ready")
        assert r.status_code == 200
        assert r.json()["db"] == "ok"

        # 2. 登录（历史事故端点）
        r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
        assert r.status_code == 200
        token = r.json()["access_token"]
        H = {"Authorization": f"Bearer {token}"}

        assert client.post("/api/auth/login", json={"username": "admin", "password": "wrong"}).status_code == 401
        r = client.get("/api/auth/me", headers=H)
        assert r.status_code == 200 and r.json()["is_admin"] is True
        assert client.get("/api/templates", headers=H).status_code == 200
        assert client.get("/api/instances", headers=H).status_code == 200
        assert client.get("/api/settings/public", headers=H).status_code == 200

        # 3. WS 终端鉴权拒绝路径
        try:
            with client.websocket_connect("/api/instances/1/terminal") as ws:
                ws.receive_text()
            assert False, "should not reach"
        except WebSocketDisconnect:
            pass

    # 4. 全部请求结束后连接池零占用（历史泄漏的直接指标）
    assert engine.pool.checkedout() == 0
