"""稳定入口：始终转发当前活跃版本。

历史 README / Dockerfile / tests 都引用 ``src.api.main:app``。这里只做一个薄别名，
不复制业务逻辑；生产 NSSM 仍显式使用 ``src.api.main_v1_8:app``。
"""

from src.api.main_v1_8 import app

__all__ = ["app"]