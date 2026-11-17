# -*- coding: utf-8 -*-
r"""
月报表工段分组清单（供 bat 显示）
==================================================
用法：python scripts\list_report_groups.py <输出文件>

设计要点（乱码教训）：
本机启用了 Windows UTF-8 模式，Python 3.13 的 stdout 强制按 UTF-8 输出，
而 cmd 控制台按 GBK(936) 解读字节 -> 直接写控制台必然显示中文问号。
因此**必须写入 GBK 文件，再由 bat 用 type 显示**（type 已在 chcp 936 下验证正常）。

用法：python scripts\list_report_groups.py "%TEMP%\grp.txt"
"""
import sys
from pathlib import Path

BRIDGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BRIDGE))
sys.path.insert(0, str(BRIDGE / 'reporter'))

from reporter.monthly_report_v2 import load_groups, _all_nodes
from reporter.monthly_report import short_node

ns = {n: short_node(n) for n in _all_nodes()}
groups = load_groups(ns)

lines = ['可选工段（直接回车 = 全部工段）：']
for i, (g, lst) in enumerate(groups, start=1):
    lines.append('      %d. %-10s %3d 列' % (i, g, len(lst)))
lines.append('      A. 全部工段')
lines.append('      0. 取消')

out = sys.argv[1] if len(sys.argv) > 1 else ''
if out:
    # 显式写 GBK 文件，不依赖 stdout
    Path(out).write_bytes(('\n'.join(lines) + '\n').encode('gbk', errors='replace'))
else:
    # 无参数时退回 stdout（可能乱码，仅供调试）
    sys.stdout.buffer.write(('\n'.join(lines) + '\n').encode('gbk', errors='replace'))
    sys.stdout.buffer.flush()