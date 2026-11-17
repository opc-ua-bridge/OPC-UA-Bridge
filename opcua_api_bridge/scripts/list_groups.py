# -*- coding: utf-8 -*-
"""
bat 辅助：列出点位清单表格的分组（输出「序号|组名」，供 for /f 解析）
用法：python scripts/list_groups.py <表格路径>
"""
import sys
import openpyxl

path = sys.argv[1] if len(sys.argv) > 1 else r'config\点位清单.xlsx'
wb = openpyxl.load_workbook(path, read_only=True)
for i, name in enumerate(wb.sheetnames, start=1):
    print('%d|%s' % (i, name))
wb.close()