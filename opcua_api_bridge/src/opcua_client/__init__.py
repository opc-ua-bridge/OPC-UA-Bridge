# src/opcua_client/__init__.py
"""OPC UA 客户端包入口。

改为惰性导入 frozen 版 client.py：V1.7 只使用 client_v1_7.py，
若在包初始化时就 import client.py，会提前注册一整套同名 Prometheus 指标，
虽然后续已由 metrics.get_or_create 兜底复用，但没必要制造双份依赖。
"""

from typing import Any

__all__ = ["OPCUAClient"]


def __getattr__(name: str) -> Any:
    if name == "OPCUAClient":
        from src.opcua_client.client import OPCUAClient
        return OPCUAClient
    raise AttributeError("module %r has no attribute %r" % (__name__, name))
