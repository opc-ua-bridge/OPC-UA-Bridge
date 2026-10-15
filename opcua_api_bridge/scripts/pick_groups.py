# -*- coding: utf-8 -*-
"""
bat 辅助：把用户输入的分组编号解析为组名（GBK 输出到 stdout）
用法：python scripts/pick_groups.py <表格路径> <输入>
  输入可以是：
    A            → 全量（输出空串）
    C            → 逐组扩容模式（输出空串，由 bat 传给 --keep-current）
    1 / 2 / 3     逗号分隔
错误时退出码非 0，错误信息输出到 stdout（GBK）
"""
import sys
import openpyxl


def emit(text):
    sys.stdout.buffer.write((text + '\n').encode('gbk', errors='replace'))


path = sys.argv[1]
pick = sys.argv[2].strip()

wb = openpyxl.load_workbook(path, read_only=True)
names = list(wb.sheetnames)
wb.close()

if pick.upper() in ('A', 'C'):
    emit('')          # 空串= 全量 或 逐组扩容
    sys.exit(0)

if not pick:
    emit('[错误] 未输入分组编号')
    sys.exit(1)

out = []
for part in pick.split(','):
    part = part.strip()
    if not part:
        continue
    if not part.isdigit():
        emit('[错误] 分组编号必须是数字：%s' % part)
        sys.exit(1)
    n = int(part)
    if n < 1 or n > len(names):
        emit('[错误] 分组编号 %d 超出范围（表格共 %d 个分组）' % (n, len(names)))
        sys.exit(1)
    out.append(names[n - 1])

if not out:
    emit('[错误] 未解析到有效分组')
    sys.exit(1)

emit(','.join(out))
sys.exit(0)