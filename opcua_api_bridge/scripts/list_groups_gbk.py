# -*- coding: utf-8 -*-
"""bat 辅助（GBK 输出）：列出分组，供 cmd for /f 解析
用法：python scripts/list_groups_gbk.py <表格路径>
输出为 GBK 编码，避免 cmd 在 chcp936 下对UTF-8 中文误判为空行
"""
import sys
import openpyxl

path = sys.argv[1] if len(sys.argv) > 1 else r'config\点位清单.xlsx'
wb = openpyxl.load_workbook(path, read_only=True)
lines = ['%d|%s' % (i, n) for i, n in enumerate(wb.sheetnames, start=1)]
wb.close()
sys.stdout.buffer.write(('\n'.join(lines) + '\n').encode('gbk', errors='replace'))