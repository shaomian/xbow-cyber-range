# -*- coding: utf-8 -*-
"""构建收尾/失败的并发语义回归：不再把 removed/stopped 复活成 running。"""
import itertools
from datetime import datetime, timedelta

from app import models
from app.database import SessionLocal
from app.services.benchmark_service import (
    _build_finalize_running,
    _build_is_creating,
    _mark_build_failed,
)

_n = itertools.count()


def _mk_creating():
    db = SessionLocal()
    inst = models.Instance(
        container_id="",
        name=f"bc-{next(_n)}",
        user_id=db.query(models.User).first().id,
        image="XBEN-TEST",
        status="creating",
        ports={},
        kind="compose",
        project_name=f"proj-{next(_n)}",
        flag="FLAG{abc}",
        expires_at=None,
        started_at=datetime.utcnow(),
    )
    db.add(inst)
    db.commit()
    db.refresh(inst)
    db.close()
    return inst.id


def _get(inst_id):
    db = SessionLocal()
    try:
        return db.query(models.Instance).filter(models.Instance.id == inst_id).first()
    finally:
        db.close()


def _delete(inst_id):
    db = SessionLocal()
    try:
        db.query(models.Instance).filter(models.Instance.id == inst_id).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_finalize_writes_running_when_still_creating():
    inst_id = _mk_creating()
    db = SessionLocal()
    try:
        row = db.query(models.Instance).filter(models.Instance.id == inst_id).first()
        row.started_at = datetime.utcnow() - timedelta(seconds=1)
        row.expires_at = datetime.utcnow() + timedelta(seconds=30)
        db.commit()
    finally:
        db.close()

    written, cleanup = _build_finalize_running(inst_id, "aaa111222333")
    assert written and not cleanup
    row = _get(inst_id)
    assert row.status == "running"
    assert row.container_id == "aaa111222333"
    print("expires_at after finalize:", row.expires_at)
    assert row.expires_at is not None  # 已按 planned 重算
    db2 = SessionLocal()
    try:
        db2.expunge_all()
        db2.query(models.Instance).filter(models.Instance.id == inst_id).delete(synchronize_session=False)
        db2.commit()
    finally:
        db2.close()


def test_finalize_aborts_after_concurrent_removal():
    inst_id = _mk_creating()
    # 并发删除：记录消失
    _delete(inst_id)
    written, cleanup = _build_finalize_running(inst_id, "aaa111222333")
    assert not written and cleanup  # 需要清理刚 up 的栈，防止复活

    # 并发 stop：状态已不是 creating
    inst_id2 = _mk_creating()
    db = SessionLocal()
    try:
        row = db.query(models.Instance).filter(models.Instance.id == inst_id2).first()
        row.status = "stopped"
        db.commit()
    finally:
        db.close()
    written, cleanup = _build_finalize_running(inst_id2, "aaa111222333")
    assert not written and cleanup
    row = _get(inst_id2)
    assert row.status == "stopped"  # 不被覆盖成 running
    db2 = SessionLocal()
    try:
        db2.expunge_all()
        db2.query(models.Instance).filter(models.Instance.id == inst_id2).delete(synchronize_session=False)
        db2.commit()
    finally:
        db2.close()


def test_mark_build_failed_conditional():
    inst_id = _mk_creating()
    assert _mark_build_failed(inst_id, "build 失败") is True
    row = _get(inst_id)
    assert row.status == "exited"
    assert row.build_failed is True
    assert "build 失败" in row.last_error
    assert row.stopped_at is not None

    # 并发变化后不再覆盖
    assert _mark_build_failed(inst_id, "第二次") is False
    row = _get(inst_id)
    assert row.last_error == "build 失败"
    db2 = SessionLocal()
    try:
        db2.expunge_all()
        db2.query(models.Instance).filter(models.Instance.id == inst_id).delete(synchronize_session=False)
        db2.commit()
    finally:
        db2.close()


def test_build_is_creating_gate():
    inst_id = _mk_creating()
    assert _build_is_creating(inst_id) is True
    _delete(inst_id)
    assert _build_is_creating(inst_id) is False
