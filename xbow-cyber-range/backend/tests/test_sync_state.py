# -*- coding: utf-8 -*-
"""状态同步语义回归：权威 removed 语义、DockerError 保持原状态、批量快照单次查询。"""
import threading
from datetime import datetime, timedelta

import pytest

from app import models
from app.database import SessionLocal
from app.services import instance_service
from app.services.docker_service import DockerError, docker_service


import threading
import itertools
from datetime import datetime, timedelta

import pytest

from app import models
from app.database import SessionLocal
from app.services import instance_service
from app.services.docker_service import DockerError, docker_service

_instance_names = itertools.count()


def _reset_sync_state():
    """跨用例隔离节流状态。"""
    instance_service._last_attempt_monotonic = 0.0
    instance_service._last_success_monotonic = 0.0


def _mk_inst(db, *, kind="container", status="running", container_id=None,
             project_name=None, build_failed=False, expires_in_h=1, last_error=""):
    inst = models.Instance(
        container_id=container_id or "",
        name=f"t-{build_failed}-{status}-{next(_instance_names)}",
        user_id=db.query(models.User).first().id,
        image="x",
        status=status,
        ports={},
        kind=kind,
        project_name=project_name,
        build_failed=build_failed,
        last_error=last_error,
        expires_at=datetime.utcnow() + timedelta(hours=expires_in_h),
    )
    db.add(inst)
    db.commit()
    db.refresh(inst)
    return inst


def test_single_container_states_and_removal():
    _reset_sync_state()
    db = SessionLocal()
    iid = None
    try:
        inst = _mk_inst(db, status="stopped", container_id="abc111222333")
        iid = inst.id

        snap = [{"id": "abc111222333", "state": "running", "labels": {}}]
        changed = instance_service._apply_runtime_status(inst, snap)
        assert changed and inst.status == "running"

        snap = [{"id": "abc111222333", "state": "exited", "labels": {}}]
        instance_service._apply_runtime_status(inst, snap)
        assert inst.status == "exited"
        assert inst.stopped_at is not None

        # 权威 removed：全量快照（含 stopped 容器）中不存在 == 确认不存在
        instance_service._apply_runtime_status(inst, [])
        assert inst.status == "removed"
    finally:
        db.expunge_all()
        if iid:
            db.query(models.Instance).filter(models.Instance.id == iid).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_compose_states_backfill():
    _reset_sync_state()
    db = SessionLocal()
    iid = None
    try:
        inst = _mk_inst(db, kind="compose", status="stopped", project_name="proj-a")
        iid = inst.id
        snap = [
            {"id": "aaaa11112222", "state": "running", "labels": {"com.docker.compose.project": "proj-a"}},
            {"id": "bbbb33334444", "state": "exited", "labels": {"com.docker.compose.project": "proj-a"}},
        ]
        changed = instance_service._apply_runtime_status(inst, snap)
        assert changed and inst.status == "partial"
        assert inst.container_id == "aaaa11112222"
    finally:
        db.expunge_all()
        if iid:
            db.query(models.Instance).filter(models.Instance.id == iid).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_docker_error_keeps_db_status(monkeypatch):
    _reset_sync_state()
    db = SessionLocal()
    iid = None
    try:
        inst = _mk_inst(db, status="running", container_id="abc111222333")
        iid = inst.id
        original_status = inst.status

        # 快照查询失败：不修改任何状态
        def boom():
            raise DockerError("docker down")

        monkeypatch.setattr(docker_service, "snapshot_containers", boom)
        instance_service.sync_all_status(db, min_interval=0)
        db.expire_all()
        db.refresh(inst)
        assert inst.status == original_status

        # 单实例 apply（真实 docker 快照路径）抛 DockerError 同样向上传播
        with pytest.raises(DockerError):
            instance_service._apply_runtime_status(inst, None)

        # 同步被快速失败后：状态未变
        instance_service.sync_all_status(db)
        db.expire_all()
        db.refresh(inst)
        assert inst.status == original_status
    finally:
        db.expunge_all()
        if iid:
            db.query(models.Instance).filter(models.Instance.id == iid).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_compose_transient_error_not_removed(monkeypatch):
    """历史回归：Docker 临时故障不得把活 compose 栈写成 removed。"""
    _reset_sync_state()
    db = SessionLocal()
    iid = None
    try:
        inst = _mk_inst(db, kind="compose", status="running", project_name="proj-b")
        iid = inst.id

        def fail_snapshot():
            raise DockerError("daemon hiccups")

        monkeypatch.setattr(docker_service, "snapshot_containers", fail_snapshot)
        instance_service.sync_all_status(db, min_interval=0)
        db.expire_all()
        db.refresh(inst)
        assert inst.status == "running"
    finally:
        db.expunge_all()
        if iid:
            db.query(models.Instance).filter(models.Instance.id == iid).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_compose_build_failed_sticky(monkeypatch):
    _reset_sync_state()
    db = SessionLocal()
    ids = []
    try:
        inst = _mk_inst(db, kind="compose", status="stopped", project_name="proj-f",
                        build_failed=True)
        inst.last_error = "build 失败"
        db.commit()
        ids.extend((inst.id,))

        # 快照为空（构建失败资源已被清理）→ 保持终态，不收敛 removed
        instance_service._apply_runtime_status(inst, [])
        assert inst.status == "stopped"
        assert inst.last_error == "build 失败"

        # 未打 build_failed 标记的空项目仍按外部删除收敛为 removed
        inst2 = _mk_inst(db, kind="compose", status="stopped", project_name="proj-g")
        ids.append(inst2.id)
        instance_service._apply_runtime_status(inst2, [])
        assert inst2.status == "removed"
    finally:
        db.expunge_all()
        if ids:
            db.query(models.Instance).filter(models.Instance.id.in_(ids)).delete(synchronize_session=False)
            db.commit()
        db.close()


def test_sync_uses_single_snapshot_call(monkeypatch):
    """性能回归：一轮同步只做一次全量快照（不再逐实例 2N+ 次 API 调用）。"""
    _reset_sync_state()
    db = SessionLocal()
    try:
        for i in range(5):
            _mk_inst(db, container_id=f"cid1234{i}5678", status="running")
        calls = {"n": 0}

        def snap_snapshot():
            calls["n"] += 1
            return [
                {"id": f"cid1234{i}5678", "state": "running", "labels": {}}
                for i in range(5)
            ]

        monkeypatch.setattr(docker_service, "snapshot_containers", snap_snapshot)
        instance_service.sync_all_status(db, min_interval=0)
        assert instance_service._last_attempt_monotonic > 0
        print("snapshot calls:", calls["n"], flush=True)
        assert calls["n"] == 1

        # 失败也不形成扫描风暴：失败后 10s 内直接跳过
        calls["n"] = 0

        def boom():
            calls["n"] += 1
            raise DockerError("down")

        monkeypatch.setattr(docker_service, "snapshot_containers", boom)
        # 强制同步：失败也会记账（last_attempt 已更新，不形成扫描风暴）
        instance_service.sync_all_status(db, min_interval=0)
        assert calls["n"] == 1
        # 失败后 10s 内默认同步直接跳过
        instance_service.sync_all_status(db)
        assert calls["n"] == 1
    finally:
        db.query(models.Instance).filter(models.Instance.name.like("t-%")).delete(synchronize_session=False)
        db.commit()
        db.close()
