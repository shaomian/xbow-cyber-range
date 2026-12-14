# -*- coding: utf-8 -*-
"""终端 I/O 与清理回归：专用读线程、ready 失败仍关闭 exec socket。"""
import asyncio
import socket
import threading

from app.api import exec as exec_api
from app import models
from app.database import SessionLocal
from app.services.docker_service import DockerError


def test_reader_thread_queues_data_and_eof():
    loop = asyncio.new_event_loop()
    try:
        a, b = socket.socketpair()
        q = asyncio.Queue()
        stop = threading.Event()
        t = threading.Thread(target=exec_api._reader, args=(b, q, loop, stop), daemon=True)

        async def run():
            t.start()
            a.send(b"hello")
            data = await asyncio.wait_for(q.get(), 3)
            assert data == b"hello"
            # 对端关闭 -> EOF -> None 哨兵
            a.close()
            sentinel = await asyncio.wait_for(q.get(), 3)
            assert sentinel is None

        loop.run_until_complete(run())
        t.join(timeout=3)
        assert not t.is_alive()
    finally:
        loop.close()


class FakeSock:
    def __init__(self):
        self.closed = False

    def setblocking(self, v):
        pass

    def shutdown(self, mode):
        pass

    def close(self):
        self.closed = True

    def recv(self, n):
        return b""


class ReadyFailWebSocket:
    """accept 后在发送 ready 时断开的客户端（历史泄漏窗口）。"""

    def __init__(self):
        self.closed = False

    async def accept(self):
        pass

    async def send_text(self, msg):
        if msg.startswith('{"type": "ready"'):
            raise RuntimeError("client gone before ready")
        raise RuntimeError("unexpected send")

    async def send_bytes(self, msg):
        raise RuntimeError("unexpected send")

    async def close(self, code=None):
        self.closed = True

    async def receive(self):
        from starlette.websockets import WebSocketDisconnect
        raise WebSocketDisconnect(code=1000)


def test_ready_failure_still_closes_socket(monkeypatch):
    last_sock = []

    db = SessionLocal()
    inst_id = None
    try:
        user = db.query(models.User).filter(models.User.username == "admin").first()
        inst = models.Instance(
            container_id="abc111222333",
            name="tty-ready-fail",
            user_id=user.id,
            image="x",
            status="running",
            ports={},
            kind="container",
            expires_at=None,
        )
        db.add(inst)
        db.commit()
        inst_id = inst.id
    finally:
        db.close()

    monkeypatch.setattr(exec_api, "_authenticate_ws", lambda token: "admin")
    monkeypatch.setattr(exec_api.docker_service, "create_exec", lambda cid, command="/bin/sh": "exec-1")

    fake = FakeSock()
    monkeypatch.setattr(exec_api.docker_service, "start_exec_socket", lambda exec_id: last_sock.append(fake) or fake)

    ws = ReadyFailWebSocket()
    asyncio.run(exec_api.terminal_ws(ws, inst_id, token="admin"))

    assert ws.closed is True
    # 核心断言：ready 发送失败时 exec socket 必须被关闭（历史泄漏点）
    assert fake.closed is True


def test_start_exec_socket_failure_closes_cleanly(monkeypatch):
    """start_exec_socket 失败路径也不应抛出未处理异常。"""

    class FailWS(ReadyFailWebSocket):
        async def send_text(self, msg):
            pass  # 客户端正常，能收到错误消息

    db = SessionLocal()
    inst_id = None
    try:
        user = db.query(models.User).filter(models.User.username == "admin").first()
        inst = models.Instance(
            container_id="abc111222333",
            name="tty-start-fail",
            user_id=user.id,
            image="x",
            status="running",
            ports={},
            kind="container",
            expires_at=None,
        )
        db.add(inst)
        db.commit()
        inst_id = inst.id
    finally:
        db.close()

    monkeypatch.setattr(exec_api, "_authenticate_ws", lambda token: "admin")
    monkeypatch.setattr(exec_api.docker_service, "create_exec", lambda cid, command="/bin/sh": "exec-1")

    def boom(exec_id):
        raise DockerError("docker hiccups")

    monkeypatch.setattr(exec_api.docker_service, "start_exec_socket", boom)

    ws = FailWS()

    asyncio.run(exec_api.terminal_ws(ws, inst_id, token="admin"))
    assert ws.closed is True
