"""
健康检查模块（自适应采集模式 + 推送超时检测）
Author: WorkBuddy SRE
Version: 3.0.0

适配 client.py v7.0.0 的状态：
- active: 正常采集（推送正常）
- yielded: Session 已让出（客户端在用）
- reconnecting: 正在重连
- push_timeout: 推送超时（连接异常）
- waiting_first_push: 已连接但未收到首条推送
"""

import re
import time
from datetime import datetime
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from src.opcua_client.client import OPCUAClient

logger = structlog.get_logger()

# 缓存数据过期阈值（秒）
CACHE_STALE_TIMEOUT = 120

# 免鉴权地址：这些本身不携带位置信息，脱敏反而妨碍本地排障
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal"}


def mask_endpoint(endpoint: str) -> str:
    """脱敏 OPC UA 端点地址：IP 和端口一律不出现在对外响应里。

    2026-10-16 安全修复：`/health` 是免鉴权接口（运维探活需要，且经 Tailscale 公网可达），
    此前它直接返回 `opc.tcp://<真实IP>:<真实端口>` —— 任何人一条 curl 就能拿到工控网里的
    OPC 服务器坐标。

    约定（用户 2026-10-16 明确要求）：**除本机 .env 外，任何地方都不得体现真实 OPC
    服务器信息，端口同样属于敏感信息**。真实地址的唯一出处是 `opcua_api_bridge/.env`。

    同日二次收紧：初版保留了端口（理由是便于排障），按上述约定一并脱敏为 `opc.tcp://***`。
    前端看板从不读取该字段（已 grep 确认零引用），脱敏无副作用。
    """
    if not endpoint:
        return endpoint
    m = re.match(r"^(opc\.tcp://)([^:/?#]+)(:\d+)?(.*)$", endpoint)
    if not m:
        return "opc.tcp://***"  # 非预期格式：宁可不返回
    proto, host, port, rest = m.groups()
    if host.lower() in _LOCAL_HOSTS:
        return endpoint
    return f"{proto}***"


class HealthCheck:
    """系统健康检查"""

    def __init__(self, opcua_client: "OPCUAClient"):
        self.client = opcua_client

    async def check_all(self) -> dict:
        """执行所有健康检查"""
        uptime = getattr(self.client, '_start_time', None)
        uptime_seconds = int(time.time() - uptime) if uptime else 0

        opc_check = self._check_opcua()
        memory_check = self._check_memory()

        checks = {
            "opcua": opc_check,
            "memory": memory_check,
        }

        # 整体状态：所有检查都 OK 才算 healthy
        all_ok = all(c["status"] == "ok" for c in checks.values())
        status = "healthy" if all_ok else "unhealthy"

        return {
            "status": status,
            "timestamp": datetime.now().isoformat(),
            "uptime_seconds": uptime_seconds,
            "opcua_connected": self.client.is_connected(),
            "collect_status": self.client.get_collect_status(),
            "cache_freshness_seconds": self.client.get_cache_freshness(),
            "push_age_seconds": self.client.get_push_age(),
            "memory_mb": memory_check.get("value_mb", 0),
            "checks": checks,
        }

    def _check_opcua(self) -> dict:
        """检查 OPC UA 采集状态"""
        collect_status = self.client.get_collect_status()
        push_age = self.client.get_push_age()
        freshness = self.client.get_cache_freshness()

        if collect_status == "active":
            return {
                "status": "ok",
                "endpoint": mask_endpoint(self.client.endpoint),
                "collect_status": "active",
                "push_age_seconds": push_age,
                "cache_freshness_seconds": freshness,
                "cache_size": self.client.get_cache_size(),
            }
        elif collect_status == "waiting_first_push":
            return {
                "status": "degraded",
                "endpoint": mask_endpoint(self.client.endpoint),
                "collect_status": "waiting_first_push",
                "detail": "已连接 OPC 服务器，等待首条数据推送",
                "push_age_seconds": push_age,
                "cache_freshness_seconds": freshness,
                "cache_size": self.client.get_cache_size(),
            }
        elif collect_status == "push_timeout":
            return {
                "status": "error",
                "endpoint": mask_endpoint(self.client.endpoint),
                "collect_status": "push_timeout",
                "detail": f"推送超时（{push_age} 秒未收到数据），可能 OPC 服务器异常断开",
                "push_age_seconds": push_age,
                "cache_freshness_seconds": freshness,
                "cache_size": self.client.get_cache_size(),
            }
        elif collect_status == "yielded":
            return {
                "status": "degraded",
                "endpoint": mask_endpoint(self.client.endpoint),
                "collect_status": "yielded",
                "detail": "Session 已让出给 OPC 客户端，等待恢复",
                "cache_freshness_seconds": freshness,
                "cache_size": self.client.get_cache_size(),
            }
        else:
            # reconnecting
            is_stale = freshness > CACHE_STALE_TIMEOUT or freshness < 0
            return {
                "status": "degraded" if not is_stale else "error",
                "endpoint": mask_endpoint(self.client.endpoint),
                "collect_status": collect_status,
                "cache_freshness_seconds": freshness,
                "cache_size": self.client.get_cache_size(),
                "detail": "正在重连" if not is_stale else "缓存数据已过期",
            }

    def _check_memory(self) -> dict:
        """检查内存使用"""
        try:
            import psutil
            process = psutil.Process()
            mem_mb = round(process.memory_info().rss / 1024 / 1024, 1)
            return {
                "status": "ok",
                "value_mb": mem_mb,
            }
        except ImportError:
            return {
                "status": "ok",
                "detail": "psutil 未安装，跳过内存检查",
                "value_mb": 0,
            }
