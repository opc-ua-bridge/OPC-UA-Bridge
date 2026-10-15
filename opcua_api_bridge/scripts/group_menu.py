# -*- coding: utf-8 -*-
"""
bat 辅助：生成「分组选择菜单」文本（GBK 编码输出）
用法：python scripts/group_menu.py <表格路径> > menu.txt
bat 直接 type 该文件，完全避开 for /f 的编码陷阱
"""
import sys
import openpyxl

path = sys.argv[1] if len(sys.argv) > 1 else r'config\位点清单.xlsx'
wb = openpyxl.load_workbook(path, read_only=True)
names = list(wb.sheetnames)
wb.close()

lines = []
for i, n in enumerate(names, start=1):
    lines.append('      %d. %s' % (i, n))
lines.append('      A. 全部（全量订阅，以表格为准）')
lines.append('      C. 只保留当前，不做任何增删（核对用）')
lines.append('      0. 取消')

sys.stdout.buffer.write(('\n'.join(lines) + '\n').encode('gbk', errors='replace'))