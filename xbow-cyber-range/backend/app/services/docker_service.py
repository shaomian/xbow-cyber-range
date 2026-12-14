"""Docker SDK 封装：容器生命周期、随机端口分配、资源监控、exec 终端。"""
from __future__ import annotations

import socket
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import docker
from docker.errors import APIError, ContainerError, ImageNotFound, NotFound
from docker.models.containers import Container

from ..config import settings


class DockerError(Exception):
    pass


# ---- 端口分配并发保护 ----
# allocate_ports 与"端口真正绑定到容器"之间有时间窗（单容器 create 约秒级；
# compose 从分配到 up 完成可达数分钟，期间 docker 层看不到该端口被占）。
# 并发启动会各自选到同一空闲端口，后一个 docker create 报"端口已被占用"。
# 进程内锁串行化分配决策 + 预留表（带 TTL，超过最长构建时间视为泄漏失效），
# 使时间窗内的端口对后续分配可见。单进程部署（uvicorn 默认）下有效。
_port_lock = threading.Lock()
_reserved_ports: Dict[int, float] = {}  # host port -> 预留时间戳
_PORT_RESERVE_TTL_SECONDS = 15 * 60.0  # 覆盖 compose build+up 最长时间


def _prune_reserved(now: float) -> None:
    for p in [p for p, t in _reserved_ports.items() if now - t > _PORT_RESERVE_TTL_SECONDS]:
        _reserved_ports.pop(p, None)


class DockerService:
    """单例式 Docker 客户端封装。

    分层超时（勿回退为单一 client）：
    - fast：只读状态查询（列表/状态/ports/stats），daemon 卡顿时快速失败；
    - mid：stop/restart/remove 等生命周期写；
    - long：拉镜像/创建/commit/logs/exec 等较慢操作（即历史的 self.client）。
    docker-py 缺省 timeout=60s，曾导致单次状态查询阻塞 60s。
    """

    def __init__(self) -> None:
        self._client: Optional[docker.DockerClient] = None
        self._fast: Optional[docker.DockerClient] = None
        self._mid: Optional[docker.DockerClient] = None

    def _make(self, timeout: int) -> docker.DockerClient:
        try:
            c = docker.DockerClient(base_url=settings.docker_host, timeout=timeout)
            c.ping()
            return c
        except Exception as e:  # noqa: BLE001
            self.reset()
            raise DockerError(f"无法连接 Docker ({settings.docker_host}): {e}") from e

    @property
    def client(self) -> docker.DockerClient:
        """long 超时客户端（兼容旧调用名）。"""
        if self._client is None:
            self._client = self._make(settings.docker_timeout_long)
        return self._client

    @property
    def fast(self) -> docker.DockerClient:
        """短超时客户端，仅用于只读状态查询。"""
        if self._fast is None:
            self._fast = self._make(settings.docker_timeout_fast)
        return self._fast

    @property
    def mid(self) -> docker.DockerClient:
        """中等超时客户端，用于容器生命周期写操作。"""
        if self._mid is None:
            self._mid = self._make(settings.docker_timeout_mid)
        return self._mid

    def reset(self) -> None:
        self._client = None
        self._fast = None
        self._mid = None

    # ---- 基础信息 ----
    def ping(self) -> bool:
        try:
            self.client.ping()
            return True
        except Exception:  # noqa: BLE001
            return False

    def ping_fast(self) -> bool:
        """短超时连通性检查，用于 reaper 决定是否跳过本轮（避免 daemon 卡顿时逐实例硬等）。"""
        try:
            self.fast.ping()
            return True
        except Exception:  # noqa: BLE001
            return False

    def list_local_images(self) -> List[dict]:
        try:
            imgs = self.client.images.list()
            out = []
            for im in imgs:
                tags = im.attrs.get("RepoTags") or []
                out.append({
                    "id": (im.id or "").replace("sha256:", "")[:12],
                    "tags": tags,
                    "size_mb": round((im.attrs.get("Size", 0) or 0) / 1024 / 1024, 1),
                })
            return out
        except APIError as e:
            raise DockerError(str(e)) from e

    def has_image(self, image: str) -> bool:
        try:
            self.client.images.get(image)
            return True
        except ImageNotFound:
            return False
        except APIError:
            return False

    # ---- 端口分配 ----
    @staticmethod
    def _is_port_free(port: int, host: str = "0.0.0.0") -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, port))
                return True
            except OSError:
                return False

    def used_host_ports(self) -> set:
        """已分配的宿主端口（来自所有正在运行的容器）。"""
        used = set()
        try:
            for c in self.fast.containers.list(all=True):
                ports = c.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
                for _, bindings in ports.items():
                    if not bindings:
                        continue
                    for b in bindings:
                        if b and "HostPort" in b:
                            try:
                                used.add(int(b["HostPort"]))
                            except (TypeError, ValueError):
                                pass
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"查询宿主端口占用失败: {e}") from e
        return used

    def allocate_ports(
        self,
        container_ports: List[int],
        port_start: int,
        port_end: int,
        requested: Optional[Dict[int, int]] = None,
    ) -> Dict[int, int]:
        """为容器内端口在 [start, end] 范围内随机分配宿主端口。

        分配期间持进程内锁，并把结果写入带 TTL 的预留表——在端口真正绑定到
        容器之前（compose 场景最长数分钟）对后续并发分配可见，避免撞端口。
        """
        if port_end <= port_start:
            raise DockerError(f"端口范围无效: [{port_start}, {port_end}]")
        with _port_lock:
            now = time.time()
            _prune_reserved(now)
            used = self.used_host_ports() | set(_reserved_ports.keys())
            result: Dict[int, int] = {}
            # 先处理用户指定
            if requested:
                for cp, hp in requested.items():
                    if hp and hp not in used and self._is_port_free(hp):
                        result[int(cp)] = int(hp)
                        used.add(int(hp))
            # 剩余的随机分配
            import random
            pool = [p for p in range(port_start, port_end + 1) if p not in used]
            random.shuffle(pool)
            idx = 0
            for cp in container_ports:
                if cp in result:
                    continue
                allocated = None
                while idx < len(pool):
                    cand = pool[idx]
                    idx += 1
                    if self._is_port_free(cand):
                        allocated = cand
                        break
                if allocated is None:
                    # 再扫一遍已使用集合之外
                    for cand in range(port_start, port_end + 1):
                        if cand in used or cand in result.values():
                            continue
                        if self._is_port_free(cand):
                            allocated = cand
                            break
                if allocated is None:
                    raise DockerError(f"端口范围内无可用端口分配给容器端口 {cp}")
                result[int(cp)] = allocated
                used.add(allocated)
            for hp in result.values():
                _reserved_ports[hp] = now
            return result

    # ---- 容器生命周期 ----
    def _labels(self, extra: Optional[dict] = None) -> dict:
        base = {settings.container_label_key: settings.container_label_value}
        if extra:
            base.update(extra)
        return base

    def create_and_start(
        self,
        *,
        name: str,
        image: str,
        command: str = "",
        entrypoint: str = "",
        env: Optional[List[str]] = None,
        exposed_ports: Optional[List[int]] = None,
        port_bindings: Optional[Dict[int, int]] = None,
        privileged: bool = False,
        memory_limit_mb: int = 0,
        cpu_quota: int = 0,
        network: str = "",
        labels: Optional[dict] = None,
        auto_remove: bool = False,
    ) -> Tuple[str, str]:
        """创建并启动容器，返回 (container_id, status)。"""
        env = env or []
        exposed_ports = exposed_ports or []
        port_bindings = port_bindings or {}

        # 构造 ports 字典：{"22/tcp": ("0.0.0.0", 21012)}
        ports_dict = {f"{p}/tcp": ("0.0.0.0", hp) for p, hp in port_bindings.items()}

        # 拉取镜像（如不存在）
        if not self.has_image(image):
            try:
                self.client.images.pull(image)
            except APIError as e:
                raise DockerError(f"拉取镜像 {image} 失败: {e}") from e

        mem_limit = f"{memory_limit_mb}m" if memory_limit_mb > 0 else None
        cpu_quota_val = cpu_quota * 100000 if cpu_quota > 0 else 0  # 1 CPU = 100000

        kwargs = dict(
            image=image,
            name=name,
            detach=True,
            labels=self._labels(labels),
            ports=ports_dict or None,
            environment=env or None,
            privileged=privileged,
            mem_limit=mem_limit,
            auto_remove=auto_remove,
            stdin_open=True,
            tty=True,
        )
        if command:
            kwargs["command"] = command
        if entrypoint:
            kwargs["entrypoint"] = entrypoint
        if cpu_quota_val > 0:
            kwargs["cpu_quota"] = cpu_quota_val
            kwargs["cpu_period"] = 100000
        if network:
            kwargs["network"] = network

        try:
            container = self.client.containers.run(**kwargs)
        except (APIError, ContainerError, ImageNotFound) as e:
            raise DockerError(str(e)) from e

        # 刷新 attrs
        try:
            container.reload()
        except Exception:  # noqa: BLE001
            pass
        status = (container.status or "created")
        return container.id, status

    def get_container(self, container_id: str) -> Optional[Container]:
        try:
            return self.client.containers.get(container_id)
        except NotFound:
            return None
        except APIError:
            return None

    def container_status(self, container_id: str) -> str:
        """权威状态查询：仅"容器确实不存在"(404/NotFound) 才返回 removed。

        Docker 临时故障（APIError/连接失败）会抛 DockerError，由调用方保持
        原状态——此前把它们当成 removed，曾使仍运行的实例永久脱离同步与回收。
        使用 inspect 结果（自带 State.Status），不再 reload，减少一次 API 调用。
        """
        try:
            c = self.fast.containers.get(container_id)
        except NotFound:
            return "removed"
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"查询容器状态失败: {e}") from e
        attrs = c.attrs or {}
        state = attrs.get("State")
        if isinstance(state, dict):
            return (state.get("Status") or "unknown")
        return (state or "unknown")

    def stop(self, container_id: str, timeout: int = 10) -> None:
        try:
            c = self.mid.containers.get(container_id)
        except NotFound:
            return
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"停止失败: {e}") from e
        try:
            c.stop(timeout=timeout)
        except NotFound:
            return
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"停止失败: {e}") from e

    def start(self, container_id: str) -> None:
        try:
            c = self.mid.containers.get(container_id)
        except NotFound:
            raise DockerError("容器不存在")
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"启动失败: {e}") from e
        try:
            c.start()
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"启动失败: {e}") from e

    def restart(self, container_id: str, timeout: int = 10) -> None:
        try:
            c = self.mid.containers.get(container_id)
        except NotFound:
            raise DockerError("容器不存在")
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"重启失败: {e}") from e
        try:
            c.restart(timeout=timeout)
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"重启失败: {e}") from e

    def remove(self, container_id: str, force: bool = True) -> None:
        try:
            c = self.mid.containers.get(container_id)
        except NotFound:
            return
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"删除失败: {e}") from e
        try:
            c.remove(force=force)
        except NotFound:
            return
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"删除失败: {e}") from e

    def snapshot_containers(self) -> List[dict]:
        """单次全量容器快照（/containers/json?all=1），供集中状态同步使用。

        返回 [{id, state, labels}]；查询失败抛 DockerError。用一次 API
        替代此前状态同步的逐实例 2N+ 次调用（N+1 热点）。
        """
        try:
            cs = self.fast.containers.list(all=True)
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"查询容器列表失败: {e}") from e
        out = []
        for c in cs:
            attrs = c.attrs or {}
            out.append({
                "id": (attrs.get("Id") or c.id or "")[:12],
                "state": attrs.get("State") or "",
                "labels": dict(attrs.get("Labels") or {}),
            })
        return out

    def remove_image(self, ref: str, force: bool = True) -> bool:
        """删除本地镜像，ref 可为 repo:tag 或镜像 id（短/长）。返回是否尝试删除。

        镜像不存在或删除失败不抛错，返回 False 即可，避免主流程被镜像清理阻断。
        """
        if not ref:
            return False
        try:
            self.client.images.remove(ref, force=force)
            return True
        except ImageNotFound:
            return False
        except APIError:
            # 可能被其它引用占用，尝试按前缀去重等失败时忽略，交由后续 prune 兜底
            return False

    def logs(self, container_id: str, tail: int = 500, since: Optional[int] = None) -> str:
        c = self.get_container(container_id)
        if not c:
            return ""
        try:
            data = c.logs(tail=tail, since=since, timestamps=True)
            if isinstance(data, bytes):
                return data.decode("utf-8", errors="replace")
            return str(data)
        except Exception as e:  # noqa: BLE001
            return f"[读取日志失败: {e}]"

    # ---- 端口绑定读取 ----
    def get_port_bindings(self, container_id: str) -> Dict[int, int]:
        try:
            c = self.fast.containers.get(container_id)
        except NotFound:
            return {}
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"查询容器端口失败: {e}") from e
        ports = c.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
        out: Dict[int, int] = {}
        for key, bindings in ports.items():
            if not bindings:
                continue
            try:
                cp = int(str(key).split("/", 1)[0])
            except ValueError:
                continue
            for b in bindings:
                if b and "HostPort" in b:
                    try:
                        out[cp] = int(b["HostPort"])
                        break
                    except (TypeError, ValueError):
                        continue
        return out

    # ---- 资源监控 ----
    def stats(self, container_id: str) -> dict:
        try:
            c = self.fast.containers.get(container_id)
        except NotFound:
            return {}
        except Exception as e:  # noqa: BLE001
            return {"error": f"docker 不可达: {e}"}
        try:
            s = c.stats(stream=False)
        except Exception as e:  # noqa: BLE001
            return {"error": str(e)}

        # CPU
        cpu_delta = 0.0
        cpu_system = 0.0
        cpu_percent = 0.0
        try:
            cpu = s.get("cpu_stats", {})
            pre_cpu = s.get("precpu_stats", {})
            cpu_total = cpu.get("cpu_usage", {}).get("total_usage", 0) or 0
            pre_total = pre_cpu.get("cpu_usage", {}).get("total_usage", 0) or 0
            cpu_system = cpu.get("system_cpu_usage", 0) or 0
            pre_system = pre_cpu.get("system_cpu_usage", 0) or 0
            cpu_delta = cpu_total - pre_total
            sys_delta = cpu_system - pre_system
            ncpu = cpu.get("online_cpus", 1) or 1
            if sys_delta > 0 and cpu_delta > 0:
                cpu_percent = (cpu_delta / sys_delta) * ncpu * 100.0
        except Exception:  # noqa: BLE001
            pass

        # Memory
        mem_used_mb = 0.0
        mem_limit_mb = 0.0
        try:
            mem = s.get("memory_stats", {})
            usage = mem.get("usage", 0) or 0
            limit = mem.get("limit", 0) or 0
            # 减去 cache（更接近实际使用）
            cache = mem.get("stats", {}).get("cache", 0) or 0
            mem_used_mb = max(0.0, (usage - cache) / 1024 / 1024)
            mem_limit_mb = (limit / 1024 / 1024) if limit else 0.0
        except Exception:  # noqa: BLE001
            pass

        # Network
        net_rx_kb = 0.0
        net_tx_kb = 0.0
        try:
            nets = s.get("networks", {}) or {}
            for _, v in nets.items():
                net_rx_kb += (v.get("rx_bytes", 0) or 0) / 1024
                net_tx_kb += (v.get("tx_bytes", 0) or 0) / 1024
        except Exception:  # noqa: BLE001
            pass

        return {
            "cpu_percent": round(cpu_percent, 2),
            "memory_used_mb": round(mem_used_mb, 2),
            "memory_limit_mb": round(mem_limit_mb, 2),
            "net_rx_kb": round(net_rx_kb, 2),
            "net_tx_kb": round(net_tx_kb, 2),
            "status": (c.status or "unknown"),
        }

    # ---- 快照 commit ----
    def commit(self, container_id: str, repository: str, tag: str, note: str = "") -> Tuple[str, str]:
        c = self.get_container(container_id)
        if not c:
            raise DockerError("容器不存在")
        try:
            img = c.commit(repository=repository, tag=tag, message=note or None)
            return (img.id or "").replace("sha256:", "")[:12], f"{repository}:{tag}"
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"快照失败: {e}") from e

    # ---- exec 终端 ----
    def create_exec(self, container_id: str, command: str = "/bin/sh") -> str:
        c = self.get_container(container_id)
        if not c:
            raise DockerError("容器不存在")
        try:
            exec_id = self.client.api.exec_create(container=container_id, cmd=command, stdin=True, tty=True)
            return exec_id["Id"]
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"创建 exec 失败: {e}") from e

    def start_exec_socket(self, exec_id: str):
        """返回 docker exec 的底层 socket，供调用方直接 recv/sendall。

        docker-py 的 exec_start(socket=True) 返回的对象因平台/urllib3 版本而异：
        - Windows npipe: NpipeSocket（有 recv/sendall/setblocking）
        - Linux unix socket + urllib3 2.x: SocketIO（io.RawIOBase 子类，
          **没有** recv/sendall/setblocking，但有 _sock 指向底层 socket.socket）
        - 旧版 urllib3 / HTTPS: 可能直接返回 socket.socket

        统一解包为底层 socket.socket，保证返回值拥有 setblocking/recv/sendall/close。
        """
        try:
            sock = self.client.api.exec_start(exec_id=exec_id, socket=True, tty=True, demux=False)
        except Exception as e:  # noqa: BLE001
            raise DockerError(f"启动 exec 失败: {e}") from e
        if sock is None:
            return None
        # urllib3 2.x 在 unix socket 上返回 SocketIO 而非 raw socket，解包之
        if not hasattr(sock, "recv") and hasattr(sock, "_sock"):
            sock = sock._sock
        return sock

    def exec_resize(self, exec_id: str, cols: int, rows: int) -> None:
        try:
            self.client.api.exec_resize(exec_id=exec_id, height=rows, width=cols)
        except Exception:  # noqa: BLE001
            pass


docker_service = DockerService()
