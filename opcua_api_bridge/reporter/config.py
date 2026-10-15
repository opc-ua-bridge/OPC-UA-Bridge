"""
报表模块配置
修改这里来定制你的采集目标和调度参数
"""

import sys
from pathlib import Path

# ── 位点清单来源 ───────────────────────────────
# 位点定义不再写死在本文件，统一由 config/nodes.py 提供。
# 该文件由 scripts/sync_nodes.py 依据「位点清单.xlsx」自动生成，
# 修改位点请改 Excel 表格后运行 同步位点.bat，不要直接编辑本文件或 nodes.py。
_CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
if str(_CONFIG_DIR) not in sys.path:
    sys.path.insert(0, str(_CONFIG_DIR))

try:
    import nodes as _nodes
    _FIXED_NODES = list(_nodes.active_nodes())
except Exception as exc:  # pragma: no cover - 仅在 nodes.py 缺失时触发
    raise RuntimeError(
        "无法加载 config/nodes.py（%s）。"
        "请运行 同步位点.bat 从位点清单表格重新生成。" % exc
    )

REPORT_CONFIG = {
    # ── 采集节点（实时值 + 故障信号，每分钟记录一次） ───────
    # 来源：config/nodes.py（表格驱动，当前 75 个：磺化20 + 中和碱熔20 + 酸化35）
    "fixed_nodes": _FIXED_NODES,

    # ── 定时调度间隔（分钟） ─────────────────────
    "schedule_interval_minutes": 1,

    # ── 报表输出目录 ─────────────────────────────
    "output_dir": str(Path(__file__).parent / "output"),

    # ── 报表文件名（固定文件名，持续追加） ────────
    "output_filename": "opcua_report.xlsx",
}