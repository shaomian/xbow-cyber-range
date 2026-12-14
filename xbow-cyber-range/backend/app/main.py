"""FastAPI 应用入口：挂载路由、CORS、后台超时清理任务。"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from . import models
from .config import settings
from .database import SessionLocal, init_db
from .services import instance_service
from .services.docker_service import docker_service
from .api import auth as auth_api
from .api import benchmarks as benchmarks_api
from .api import exec as exec_api
from .api import instances as instances_api
from .api import settings as settings_api
from .api import snapshots as snapshots_api
from .api import stats as stats_api
from .api import templates as templates_api
from . import mcp_server as mcp_server_module

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("xbow_cyber_range")


app = FastAPI(title=settings.app_name, version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# MCP HTTP 端点尾斜杠归一化中间件：把无尾斜杠的 /mcp 重写为 /mcp/，
# 避免 Starlette Mount 默认的 307 重定向——很多 MCP 客户端用 POST 直发
# /mcp 且不跟随 307（POST 不自动跳转是正确行为），会导致连接失败。
# 此中间件在路由前改写 scope.path，使 Mount 直接命中，不再 307。
_mcp_http_path_norm = (settings.mcp_http_path or "").strip().rstrip("/") or "/mcp"


@app.middleware("http")
async def _mcp_trailing_slash_normalizer(request, call_next):
    if request.url.path == _mcp_http_path_norm:
        scope = request.scope
        new_path = _mcp_http_path_norm + "/"
        scope["path"] = new_path
        scope["raw_path"] = new_path.encode("latin-1")
    return await call_next(request)


@app.middleware("http")
async def _slow_request_logger(request, call_next):
    """记录慢请求（默认 >2s）到 backend 日志，作为分层定位的辅助信号。

    注意读数含义：本日志记录的是"进入 handler 到调用返回"的耗时，且只在
    请求结束时输出——它不能单独证明请求是"晚到达"还是"晚处理完成"。
    定位"转圈"问题时，应结合：
    - uvicorn access 行（同样在请求结束时打印）与浏览器点击时间对照；
    - 若有反代，用其 $request_time / $upstream_response_time 区分网络与本应用；
    - 本应用内耗时大时，路径即元凶；耗时小则问题在到达路径（DNS/TLS/代理）。
    """
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:  # noqa: BLE001
        dur = time.perf_counter() - start
        if dur >= settings.slow_request_log_seconds:
            logger.warning("SLOWREQ %s %s -> exception after %.2fs", request.method, request.url.path, dur)
        raise
    dur = time.perf_counter() - start
    if dur >= settings.slow_request_log_seconds:
        logger.warning("SLOWREQ %s %s -> %s in %.2fs", request.method, request.url.path, response.status_code, dur)
    return response


@app.on_event("startup")
def _on_startup() -> None:
    init_db()
    Path(settings.compose_work_dir).mkdir(parents=True, exist_ok=True)
    logger.info("数据库已初始化")
    _warn_insecure_defaults()


def _warn_insecure_defaults() -> None:
    """检测危险默认配置并强警告。

    - secret_key 未修改：JWT 可被任意伪造（默认值公开在源码里），等同认证失效。
    - mcp_http_token 为空但挂载了 /mcp：MCP 以管理员身份操作全部实例，端点无鉴权。
    配置了 public_host（对外部署）时风险直接暴露公网，额外提示。
    """
    insecure_key = settings.secret_key.startswith("change-me")
    no_mcp_auth = not (settings.mcp_http_token or "").strip() and bool((settings.mcp_http_path or "").strip())
    if not (insecure_key or no_mcp_auth):
        return
    bar = "=" * 62
    logger.warning(bar)
    if insecure_key:
        logger.warning("安全警告: SECRET_KEY 仍为默认值，任何人可伪造管理员 JWT 绕过登录！")
        logger.warning("修复: 设置环境变量 XBOW_CYBER_RANGE_SECRET_KEY 为长随机字符串后重启。")
    if no_mcp_auth:
        logger.warning("安全警告: MCP_HTTP_TOKEN 为空，%s 端点完全无鉴权（MCP 以管理员身份操作全部实例）。", settings.mcp_http_path)
        logger.warning("修复: 设置环境变量 XBOW_CYBER_RANGE_MCP_HTTP_TOKEN 后重启；或置空 MCP_HTTP_PATH 停用 HTTP 挂载。")
    if (settings.public_host or "").strip():
        logger.warning("当前已配置 PUBLIC_HOST（对外部署），以上风险直接暴露公网，务必先修复！")
    logger.warning(bar)


@app.on_event("startup")
def _create_default_admin() -> None:
    """若无任何用户，自动创建默认管理员 admin / admin123（仅一次）。"""
    db = SessionLocal()
    try:
        from . import auth
        any_user = db.query(models.User).first()
        if any_user is None:
            admin = models.User(
                username="admin",
                hashed_password=auth.hash_password("admin123"),
                is_admin=True,
            )
            db.add(admin)
            db.commit()
            logger.warning("已创建默认管理员: admin / admin123 （请尽快修改密码）")
        # 若无默认模板，注入几个示例
        if db.query(models.Template).count() == 0:
            samples = [
                models.Template(name="kali-linux", image="kalilinux/kali-rolling", description="Kali 渗透测试", exposed_ports=[22], command="/bin/bash"),
                models.Template(name="ubuntu-base", image="ubuntu:22.04", description="Ubuntu 22.04 基础环境", exposed_ports=[], command="/bin/bash"),
                models.Template(name="web-dvwa", image="vulnerables/web-dvwa", description="DVWA Web 靶场", exposed_ports=[80], command=""),
                models.Template(name="metasploit", image="metasploitframework/metasploit-framework", description="Metasploit Framework", exposed_ports=[], command=""),
            ]
            db.add_all(samples)
            db.commit()
            logger.info("已注入 4 个示例模板")
    finally:
        db.close()


def _reaper_pass() -> None:
    """一轮状态同步 + 过期回收。

    同步函数，含大量阻塞 Docker 调用，只能在后台线程执行（必须放 worker）。
    """
    # daemon 卡死时会快速失败（fast 超时），本轮整体跳过，保留 DB 原状态
    if not docker_service.ping_fast():
        logger.warning("Docker 守护进程不可达，本轮跳过状态同步/回收（保留原状态）")
        return
    db = SessionLocal()
    try:
        # 先同步状态：让重启后残留的 running/creating/paused/restarting/partial
        # 实例的状态匹配 docker 实际状态（exited/stopped/removed）。
        instance_service.sync_all_status(db)
        stopped = instance_service.reap_expired(db)
        if stopped:
            logger.info("自动停止过期实例: %s", stopped)
    except Exception as e:  # noqa: BLE001
        logger.warning("reaper 异常: %s", e)
    finally:
        db.close()


def _sync_all_status_once() -> None:
    db = SessionLocal()
    try:
        # 启动时强制同步一次（等锁并绕过节流），把环境重启前残留的状态纠正掉
        instance_service.sync_all_status(db, min_interval=0)
    finally:
        db.close()


_reaper_task: Optional["asyncio.Task"] = None


async def _reaper_worker() -> None:
    """后台状态同步/回收 worker：不阻塞服务就绪，shutdown 时被取消。"""
    global _reaper_task
    try:
        await asyncio.to_thread(_sync_all_status_once)
        logger.info("启动时已同步实例状态")
    except Exception as e:  # noqa: BLE001
        logger.warning("启动时同步实例状态失败: %s", e)
    interval = max(5, settings.reaper_interval_seconds)
    while True:
        await asyncio.sleep(interval)
        await asyncio.to_thread(_reaper_pass)


@app.on_event("startup")
async def _start_reaper() -> None:
    """启动后台同步/回收任务。

    之前直接 `await to_thread(整轮扫描)` 会阻塞 uvicorn 的 startup 完成：
    旧库实例多/Docker 卡顿时，服务长时间不可用。改为后台任务立即返回。
    """
    global _reaper_task
    _reaper_task = asyncio.create_task(_reaper_worker())
    logger.info("后台实例状态同步/回收任务已启动（不阻塞服务就绪）")


@app.on_event("shutdown")
async def _stop_reaper() -> None:
    global _reaper_task
    if _reaper_task is None:
        return
    task, _reaper_task = _reaper_task, None
    task.cancel()
    # 注意：await 被取消的 task 会抛 CancelledError（3.12 中是 BaseException，
    # suppress(Exception) 压不住），必须用 BaseException 兜住，否则
    # lifespan shutdown 会以 CancelledError 失败（TestClient 下必现）。
    with suppress(BaseException):  # noqa: BLE001
        await asyncio.wait_for(task, timeout=10)
    logger.info("后台实例状态同步/回收任务已停止")


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "app": settings.app_name}


@app.get("/api/health/ready")
def health_ready() -> dict:
    """真实就绪探测：至少验证 DB 可用（连接池耗尽/锁死时返回 503）。

    以前的 /api/health 不触 DB，连接池耗尽时仍返回 ok，曾掩盖故障。
    """
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1")).close()
        return {"status": "ready", "db": "ok", "app": settings.app_name}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"db not ready: {e}")
    finally:
        db.close()


# 挂载路由
app.include_router(auth_api.router)
app.include_router(auth_api.admin_router)
app.include_router(templates_api.router)
app.include_router(instances_api.router)
app.include_router(benchmarks_api.router)
app.include_router(exec_api.router)
app.include_router(snapshots_api.router)
app.include_router(stats_api.router)
app.include_router(settings_api.router)

# 挂载 MCP HTTP/SSE 端点（供远程 agent 通过 streamable HTTP 接入）。
# 端点路径见 settings.mcp_http_path；置空则不挂载（仅以独立 stdio 进程运行）。
# 注意：streamable-http 子应用的 session manager 需要在应用 lifespan 内启动；
# 挂载到 FastAPI 时父应用不会自动 propagate 子应用 lifespan，故在此手动驱动。
_mcp_http_path = (settings.mcp_http_path or "").strip()
_mcp_session_cm = None

if _mcp_http_path:
    try:
        _mcp_asgi = mcp_server_module.streamable_http_asgi()
        # 标准 Mount 即可：上面的 _mcp_trailing_slash_normalizer 已把 /mcp
        # 重写为 /mcp/，Mount 会直接命中并转发给 MCP 子应用，不再走 307。
        app.mount(_mcp_http_path, _mcp_asgi)
        logger.info("MCP HTTP 端点已挂载: %s (无尾斜杠 /mcp 也可直连，不再 307)", _mcp_http_path)
    except Exception as e:  # noqa: BLE001
        logger.warning("挂载 MCP HTTP 端点失败: %s", e)


@app.on_event("startup")
async def _start_mcp_lifespan() -> None:
    global _mcp_session_cm
    if not _mcp_http_path:
        return
    mgr = mcp_server_module.get_server().session_manager
    if mgr is None:
        return
    _mcp_session_cm = mgr.run()
    await _mcp_session_cm.__aenter__()
    logger.info("MCP session manager 已启动")


@app.on_event("shutdown")
async def _stop_mcp_lifespan() -> None:
    global _mcp_session_cm
    if _mcp_session_cm is not None:
        try:
            await _mcp_session_cm.__aexit__(None, None, None)
        except Exception as e:  # noqa: BLE001
            logger.warning("MCP session manager 关闭异常: %s", e)
        _mcp_session_cm = None
