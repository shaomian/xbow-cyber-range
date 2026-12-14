"""终端 exec 路由（WebSocket）。"""
from __future__ import annotations

import asyncio
import json
import logging
import socket as socket_mod
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from .. import models
from ..config import settings
from ..auth import decode_access_token
from ..database import SessionLocal
from ..deps import RuntimeSettings
from ..services import instance_service
from ..services.docker_service import DockerError, docker_service

router = APIRouter(tags=["terminal"])
logger = logging.getLogger("xbow_cyber_range.terminal")

# 终端专用短任务线程池（勿回退为默认 executor）：
# 每个终端的 exec 创建/resize/sendall 都是毫秒级短任务；此前放在默认线程池，
# 与 reaper（asyncio.to_thread）共用，且常驻阻塞的 sock.recv 也会占满默认池，
# 少量 idle 终端即可饿死 reaper，导致过期实例不再回收。
_terminal_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="xbow-terminal")


def _authenticate_ws(token: Optional[str]) -> Optional[str]:
    """从 query 参数鉴权，返回 username。"""
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload or "sub" not in payload:
        return None
    return payload["sub"]


def _shutdown_sock(sock) -> None:
    """尽力唤醒阻塞在 recv/send 上的线程：shutdown + close（幂等）。"""
    if sock is None:
        return
    try:
        sock.shutdown(socket_mod.SHUT_RDWR)
    except Exception:  # noqa: BLE001
        pass
    try:
        sock.close()
    except Exception:  # noqa: BLE001
        pass


def _resolve_terminal(username: str, instance_id: int) -> Dict[str, Any]:
    """鉴权与目标解析（同步函数，在终端专用线程池执行，只返回标量值）。

    DB 会话用完即归还连接池；终端会话本身可能存活数小时，绝不能持有会话。
    """
    db = SessionLocal()
    try:
        user = db.query(models.User).filter(models.User.username == username).first()
        if not user:
            return {"error": "用户不存在"}
        inst = instance_service.get_instance(db, instance_id, user)
        if not inst:
            return {"error": "实例不存在或无权限"}
        target_container_id = inst.container_id
        is_compose = inst.kind == "compose"
        compose_project = inst.project_name if is_compose else None
        try:
            cmd = RuntimeSettings(db).terminal_default_command
        except Exception:  # noqa: BLE001
            cmd = None
    finally:
        db.close()
    return {
        "target_container_id": target_container_id,
        "is_compose": is_compose,
        "compose_project": compose_project,
        "cmd": cmd,
    }


def _reader(sock, outq: asyncio.Queue, loop: asyncio.AbstractEventLoop, stop_ev: threading.Event) -> None:
    """容器 -> 输出队列的专用读取线程。

    独立线程而非共享 executor：recv 是生命周期与连接等长的阻塞调用，
    放共享线程池会饿死其他任务。stop_ev + shutdown 用于收尾唤醒。
    """
    def put(item) -> None:
        try:
            loop.call_soon_threadsafe(outq.put_nowait, item)
        except RuntimeError:
            pass  # 事件循环已关闭（进程退出）

    try:
        while not stop_ev.is_set():
            try:
                data = sock.recv(4096)
            except OSError:
                data = b""
            if not data:
                break
            put(data)
    except Exception:  # noqa: BLE001
        pass
    finally:
        put(None)


async def _relay(websocket: WebSocket, instance_id: int, sock, exec_id: str) -> None:
    """双向中继。任一方向结束即收尾：先关 socket 唤醒阻塞读线程，再限时等待/取消任务。

    历史教训（勿回退为 gather）：容器静默时 sock.recv 永不返回，无条件等两个
    方向都结束会让 handler 挂死，socket/线程/任务全部泄漏。
    """
    loop = asyncio.get_running_loop()
    outq: asyncio.Queue = asyncio.Queue()
    stop = asyncio.Event()
    stop_ev = threading.Event()

    async def pump_out():
        """容器 -> 浏览器"""
        while not stop.is_set():
            data = await outq.get()
            if data is None or stop.is_set():
                break
            try:
                await websocket.send_bytes(data)
            except Exception:  # noqa: BLE001
                break

    async def pump_in():
        """浏览器 -> 容器"""
        try:
            while not stop.is_set():
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if "bytes" in msg and msg["bytes"] is not None:
                    data = msg["bytes"]
                    try:
                        await loop.run_in_executor(_terminal_pool, sock.sendall, data)
                    except Exception:  # noqa: BLE001
                        break
                elif "text" in msg and msg["text"] is not None:
                    try:
                        ctl = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        continue
                    if ctl.get("type") == "resize":
                        try:
                            await loop.run_in_executor(
                                _terminal_pool,
                                docker_service.exec_resize,
                                exec_id,
                                int(ctl.get("cols", 80)),
                                int(ctl.get("rows", 24)),
                            )
                        except Exception:  # noqa: BLE001
                            pass
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: BLE001
            logger.debug("终端输入流异常: instance=%s", instance_id, exc_info=True)
        finally:
            stop.set()

    reader = threading.Thread(
        target=_reader, args=(sock, outq, loop, stop_ev),
        daemon=True, name=f"xbow-tty-{instance_id}",
    )
    reader.start()
    tasks = {asyncio.create_task(pump_out()), asyncio.create_task(pump_in())}
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop.set()
        stop_ev.set()
        _shutdown_sock(sock)  # 唤醒阻塞在 recv 的读线程
        if tasks:
            done2, pending2 = await asyncio.wait(tasks, timeout=3)
            for t in done2 | pending2:
                if t.done() and not t.cancelled():
                    exc = t.exception()
                    if exc is not None and not isinstance(exc, WebSocketDisconnect):
                        logger.warning("终端 relay 任务异常: instance=%s %r", instance_id, exc)
                if not t.done():
                    t.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=3)
        except Exception:  # noqa: BLE001
            pass
        if reader.is_alive():
            reader.join(timeout=3)


@router.websocket("/api/instances/{instance_id}/terminal")
async def terminal_ws(websocket: WebSocket, instance_id: int, token: Optional[str] = None, service: Optional[str] = None):
    """浏览器 <-> 容器 TTY 双向中继。

    约定：
    - 客户端发送二进制 = 写入容器 stdin
    - 客户端发送文本 = 控制消息 JSON：{"type":"resize","cols":..,"rows":..}
    - 服务端发送二进制 = 容器 stdout/stderr
    - service 参数：compose 多服务栈时指定目标服务（仅在实例自己的 project
      内按服务 label 解析，不接受任意 container id，防止越权 exec）

    连接池/线程安全（修复历史故障，勿回退）：
    1. DB 会话只在初始解析阶段短暂持有（专用线程内），relay 期间不占用连接。
    2. socket 建立后的所有操作都在统一 try/finally 内：任何一步失败都会
       关闭 exec socket（此前 ready 发送失败会直接泄漏 socket）。
    3. Docker 阻塞调用在专用线程池执行，不阻塞事件循环。
    """
    username = _authenticate_ws(token)
    if not username:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()

    # ---- 阶段 1：鉴权 + 解析目标容器（专用线程，短会话）----
    try:
        resolved = await loop.run_in_executor(_terminal_pool, _resolve_terminal, username, instance_id)
    except Exception as e:  # noqa: BLE001
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": f"初始化失败: {e}"}, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
        await websocket.close()
        return
    if "error" in resolved:
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": resolved["error"]}, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
        await websocket.close()
        return

    target_container_id: Optional[str] = resolved["target_container_id"]
    is_compose = bool(resolved["is_compose"])
    compose_project = resolved.get("compose_project")
    cmd = resolved.get("cmd") or settings.terminal_default_command or "/bin/sh"

    if service and is_compose:
        from ..services import benchmark_service
        try:
            if compose_project:
                cs = await loop.run_in_executor(_terminal_pool, benchmark_service._compose_containers, compose_project)
            else:
                cs = []
        except DockerError as e:
            logger.warning("终端解析服务失败: instance=%s %s", instance_id, e)
            cs = []
        running = [c for c in cs if c["service"] == service and c["status"] == "running"]
        if not running:
            try:
                await websocket.send_text(json.dumps({"type": "error", "message": f"服务不存在或未运行: {service}"}, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
            await websocket.close()
            return
        target_container_id = running[0]["id"]
    if not target_container_id:
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": "容器尚未创建（实例可能仍在构建中或已停止）"}, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
        await websocket.close()
        return

    # ---- 阶段 2：创建 exec（专用线程，不阻塞事件循环）----
    try:
        exec_id = await loop.run_in_executor(_terminal_pool, docker_service.create_exec, target_container_id, cmd)
    except DockerError as e:
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
        await websocket.close()
        return

    # docker-py exec_start(socket=True) 返回底层 socket，在线程池执行避免阻塞事件循环
    sock = None
    try:
        sock = await loop.run_in_executor(_terminal_pool, docker_service.start_exec_socket, exec_id)
    except DockerError as e:
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
        await websocket.close()
        return

    # ---- 阶段 3：socket 建立后的全部操作统一纳入清理 ----
    try:
        if sock is None:
            try:
                await websocket.send_text(json.dumps({"type": "error", "message": "无法建立终端连接"}, ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
            return
        sock.setblocking(True)
        await websocket.send_text(json.dumps({"type": "ready", "command": cmd}, ensure_ascii=False))
        # 初始尺寸（best-effort；失败不影响终端，socket/任务由 finally 清理）
        try:
            await loop.run_in_executor(
                _terminal_pool,
                docker_service.exec_resize,
                exec_id,
                settings.terminal_cols,
                settings.terminal_rows,
            )
        except Exception:  # noqa: BLE001
            pass

        # ---- 双向 relay（内部统一收尾）----
        await _relay(websocket, instance_id, sock, exec_id)
    except WebSocketDisconnect:
        logger.debug("终端 ws 断开: instance=%s", instance_id)
    except Exception as e:  # noqa: BLE001
        logger.exception("终端 ws 处理异常: instance=%s err=%s", instance_id, e)
        try:
            await websocket.send_text(json.dumps({"type": "error", "message": f"终端内部错误: {e}"}, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
    finally:
        _shutdown_sock(sock)
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001
            pass
