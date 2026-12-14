"""容器实例路由：列表/启动/停止/启动/删除/重启/续期/改超时/日志。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from typing import Literal, Optional

from .. import models, schemas
from ..config import settings
from ..deps import get_db_dep, get_current_user, get_runtime_settings
from ..services import instance_service
from ..services.docker_service import DockerError, docker_service

router = APIRouter(prefix="/api/instances", tags=["instances"])


def _to_out(inst: models.Instance, rs=None) -> schemas.InstanceOut:
    out = schemas.InstanceOut.model_validate(inst)
    out.remaining_seconds = instance_service.remaining_seconds(inst.expires_at)
    # 对外访问地址优先用平台配置 public_host（容器端口实际监听 0.0.0.0，
    # 远程用户/agent 需用对外可达地址访问，而非 127.0.0.1）。
    if settings.public_host:
        out.host = settings.public_host
    if rs is None or inst.status == "creating":
        # 未请求实时同步，或 compose 正在构建（build 期间无容器/容器未就绪，
        # 用 docker 实际状态会误判为 removed）——直接信任 DB 状态。
        return out
    if inst.kind == "compose":
        # compose 多服务栈：用 project 标签整体状态判断，而非单个 container_id
        from ..services import benchmark_service
        if not inst.project_name:
            real = "removed"
        else:
            try:
                real = benchmark_service.compose_status(inst.project_name)
            except Exception:  # noqa: BLE001
                real = inst.status
        if real == "running":
            out.status = "running"
        elif real == "partial":
            out.status = "partial"
        elif real in ("stopped", "exited"):
            if inst.status not in ("stopped", "removed"):
                out.status = "stopped"
        elif real == "removed":
            out.status = "removed"
        return out
    # 单容器实例
    try:
        real = docker_service.container_status(inst.container_id) if inst.container_id else "removed"
    except DockerError:
        # 查询失败保持 DB 状态，不误判为 removed
        return out
    if real == "running":
        out.status = "running"
    elif real in {"exited", "dead"} and inst.status not in {"stopped", "removed"}:
        out.status = "exited"
    elif real == "removed":
        out.status = "removed"
    return out


@router.get("", response_model=list[schemas.InstanceOut])
def list_instances(
    only_active: bool = False,
    include_removed: bool = False,
    status: Optional[Literal["active", "stopped", "removed", "all"]] = None,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
):
    # 状态由 reaper（15s）与 sync_all_status 的节流刷新维持，这里不再逐条实时
    # 查 docker：前端 5s 轮询下，逐实例 docker 查询会把老库/小机器直接拖垮。
    instance_service.sync_all_status(db)
    insts = instance_service.list_instances(
        db, user, only_active=only_active, include_removed=include_removed, status=status
    )
    outs = [_to_out(i) for i in insts]
    # _to_out 会用 docker 实时状态修正显示状态（如容器已被外部删除→removed），
    # 可能让 DB 仍是 exited/stopped 的实例显示为 removed，DB 过滤拦不住这类。
    # 基于显示状态再过滤一次，使筛选结果与用户实际所见一致。
    if status == "active":
        outs = [o for o in outs if o.status in ("running", "creating", "partial")]
    elif status == "stopped":
        outs = [o for o in outs if o.status in ("stopped", "exited")]
    elif status == "removed":
        outs = [o for o in outs if o.status == "removed"]
    elif status is None:
        # 仅旧参数路径（未传 status）走默认过滤；status="all" 不过滤
        if only_active:
            outs = [o for o in outs if o.status in ("running", "creating")]
        elif not include_removed:
            outs = [o for o in outs if o.status != "removed"]
    return outs


@router.post("/purge-removed", response_model=schemas.MessageOut)
def purge_removed(
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
):
    """一键清除当前用户可见的所有已删除（removed）实例记录。"""
    ok, fail = instance_service.purge_removed_instances(db, user)
    msg = f"已清除 {ok} 条已删除记录"
    if fail:
        msg += f"，{fail} 条失败"
    return schemas.MessageOut(message=msg)


@router.get("/{instance_id}", response_model=schemas.InstanceOut)
def get_instance(
    instance_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
    rs=Depends(get_runtime_settings),
):
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    try:
        instance_service._apply_runtime_status(inst)
        db.commit()
    except DockerError:
        # Docker 临时故障：保持 DB 状态返回，避免详情页 500
        db.rollback()
    out = _to_out(inst, rs)
    # compose 实例：回填运行中的服务名列表（详情页终端服务选择用）
    if inst.kind == "compose" and inst.project_name:
        from ..services import benchmark_service
        try:
            cs = benchmark_service._compose_containers(inst.project_name)
            out.compose_services = sorted({c["service"] for c in cs if c["service"] and c["status"] == "running"})
        except Exception:  # noqa: BLE001
            pass
    return out


@router.post("", response_model=schemas.InstanceOut, status_code=status.HTTP_201_CREATED)
def start_instance(
    payload: schemas.InstanceStartIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
    rs=Depends(get_runtime_settings),
):
    inst, err = instance_service.start_instance(db, user, payload, rs)
    if inst is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, err)
    return _to_out(inst, rs)


@router.post("/{instance_id}/stop", response_model=schemas.InstanceOut)
def stop(
    instance_id: int,
    timeout: int = 10,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
    rs=Depends(get_runtime_settings),
):
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    instance_service.stop_instance(db, inst, timeout=timeout)
    return _to_out(inst, rs)


@router.post("/{instance_id}/start", response_model=schemas.InstanceOut)
def start_existing(
    instance_id: int,
    timeout_seconds: Optional[int] = None,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
    rs=Depends(get_runtime_settings),
):
    """启动已停实例。若该实例已过期（expires_at <= now），会自动续期到
    timeout_seconds（受 max_instance_timeout 限制），不传则用默认超时，
    避免启动后被 reaper 立刻再次停止。响应的 renewed 字段指示是否续期。
    """
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    try:
        renewed = instance_service.start_existing(db, inst, rs=rs, timeout_seconds=timeout_seconds)
    except DockerError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e))
    out = _to_out(inst, rs)
    out.renewed = renewed or None
    return out


@router.post("/{instance_id}/restart", response_model=schemas.InstanceOut)
def restart(
    instance_id: int,
    timeout: int = 10,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
    rs=Depends(get_runtime_settings),
):
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    if not inst.container_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "容器尚未创建")
    try:
        docker_service.restart(inst.container_id, timeout=timeout)
        inst.status = "running"
        db.commit()
    except DockerError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e))
    return _to_out(inst, rs)


@router.delete("/{instance_id}", response_model=schemas.MessageOut)
def remove(
    instance_id: int,
    force: bool = True,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
):
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    instance_service.remove_instance(db, inst, force=force)
    return schemas.MessageOut(message="实例已删除")


@router.delete("/{instance_id}/purge", response_model=schemas.MessageOut)
def purge(
    instance_id: int,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
):
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    try:
        instance_service.purge_instance(db, inst)
    except DockerError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))
    return schemas.MessageOut(message="实例已永久删除")


@router.post("/{instance_id}/extend", response_model=schemas.InstanceOut)
def extend(
    instance_id: int,
    payload: schemas.InstanceExtendIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
    rs=Depends(get_runtime_settings),
):
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    instance_service.extend_instance(db, inst, payload.add_seconds, rs)
    return _to_out(inst, rs)


@router.put("/{instance_id}/timeout", response_model=schemas.InstanceOut)
def set_timeout(
    instance_id: int,
    payload: schemas.InstanceUpdateTimeoutIn,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
    rs=Depends(get_runtime_settings),
):
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    instance_service.set_instance_timeout(db, inst, payload.timeout_seconds, rs)
    return _to_out(inst, rs)


@router.get("/{instance_id}/logs")
def logs(
    instance_id: int,
    tail: int = 500,
    user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db_dep),
):
    inst = instance_service.get_instance(db, instance_id, user)
    if not inst:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "实例不存在")
    if inst.kind == "compose":
        from ..services import benchmark_service
        if not inst.project_name:
            return {"logs": ""}
        return {"logs": benchmark_service.compose_logs(inst.project_name, tail=tail)}
    if not inst.container_id:
        return {"logs": ""}
    return {"logs": docker_service.logs(inst.container_id, tail=tail)}
