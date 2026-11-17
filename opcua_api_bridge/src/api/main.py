"""稳定入口：始终转发当前活跃版本。

历史 README / Dockerfile / tests 都引用 ``src.api.main:app``，但仓库长期只有
``main_v1_5.py`` / ``main_v1_6.py`` / ``main_v1_7.py``，导致按文档启动直接失败。
这里只做一个薄别名，不复制业务逻辑；生产 NSSM 仍显式使用
``src.api.main_v1_7:app``，回退时改成 ``src.api.main_v1_6:app``。
"""

from src.api.main_v1_7 import app

__all__ = ["app"]
