# -*- coding: utf-8 -*-
r"""bat 辅助：把工序编号解析为组名
==================================================
用法：python scripts\pick_report_groups.py <输入> <输出文件>

设计要点（乱码教训）：
本机是 Windows UTF-8 模式，Python stdout 强制 UTF-8，cmd 按 GBK 解读会乱码。
所以**结果一律写入 GBK 文件**，由 bat 用 set /p 读回——这条路径已验证正常。

输出文件内容：
  成功 -> 只写组名（如 "磺化" 或 "磺化,中和碱熔"），退出码 0
  失败 -> 写错误信息，退出码 1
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

pick = (sys.argv[1] if len(sys.argv) > 1 else '').strip()
outfile = sys.argv[2] if len(sys.argv) > 2 else ''


def write(text, code):
    """结果写 GBK 文件；无输出路径时退回 stdout（仅调试）"""
    if outfile:
        Path(outfile).write_bytes((text + '\n').encode('gbk', errors='replace'))
    else:
        sys.stdout.buffer.write((text + '\n').encode('gbk', errors='replace'))
        sys.stdout.buffer.flush()
    sys.exit(code)


if pick == '' or pick.upper() in ('A', 'ALL'):
    write('', 0)

out = []
for part in pick.split(','):
    part = part.strip()
    if not part:
        continue
    if not part.isdigit():
        write('[错误] 工序编号必须是数字：%s' % part, 1)
    n = int(part)
    if n < 1 or n > len(groups):
        write('[错误] 工序编号 %d 超出范围（共 %d 个：%s）' % (
            n, len(groups), '、'.join(g for g, _ in groups)), 1)
    out.append(groups[n - 1][0])

if not out:
    write('[错误] 未解析到有效工序', 1)

write(','.join(out), 0)