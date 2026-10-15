# -*- coding: utf-8 -*-
"""
重启后验证：确认订阅与报表都已加载最新节点清单（只读，不修改任何文件）
"""
import os
import sys
import time
import urllib.request
import json
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.dirname(HERE)
sys.path.insert(0, BRIDGE)
sys.path.insert(0, os.path.join(BRIDGE, 'reporter'))

from reporter.config import REPORT_CONFIG
from reporter.monthly_report import safe_table_name

NODES = REPORT_CONFIG['fixed_nodes']
SHORT = [x.split(';s=')[-1] for x in NODES]

ok = True
print('=' * 58)
print('  重启后验证')
print('=' * 58)

# 1) 配置层
print()
print('【1】配置（config/nodes.py）')
print('  节点数: %d' % len(NODES))
print('  含 FIQ: %d 个' % sum(1 for x in SHORT if 'FIQ' in x))

# 2) 桥接器健康
print()
print('【2】桥接器 OPCUABridge')
try:
    with urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=15) as r:
        d = json.loads(r.read().decode())
    print('  /health     : %s' % d.get('status'))
    print('  OPC 已连接  : %s' % d.get('opcua_connected'))
    print('  采集状态    : %s' % d.get('collect_status'))
    if d.get('status') != 'healthy' or not d.get('opcua_connected'):
        print('  [警告] 服务未完全就绪')
except Exception as e:
    ok = False
    print('  [失败] 无法访问 /health: %s' % e)

# 3) SQLite 数据
print()
print('【3】SQLite 数据落地情况')
conn = sqlite3.connect(os.path.join(BRIDGE, 'data', 'history.db'))
has = miss = 0
missing = []
now = time.time()
newest = 0.0
for n in NODES:
    t = safe_table_name(n)
    try:
        r = conn.execute(
            'SELECT timestamp FROM [%s] ORDER BY id DESC LIMIT 1' % t).fetchone()
        if r:
            has += 1
            try:
                ts = time.mktime(time.strptime(r[0][:19], '%Y-%m-%dT%H:%M:%S'))
                newest = max(newest, now - ts)
            except Exception:
                pass
        else:
            miss += 1
            missing.append(n.split(';s=')[-1])
    except Exception:
        miss += 1
        missing.append(n.split(';s=')[-1])
conn.close()
print('  有数据: %d / 无表或无记录: %d' % (has, miss))
if newest:
    print('  最新数据: %.0f 秒前' % newest)
if missing:
    print('  缺数据(前10): %s' % ', '.join(missing[:10]))
    if len(missing) > 10:
        print('             ...共 %d 个' % len(missing))

# 4) 分钟报表列数
print()
print('【4】分钟报表列数')
try:
    import openpyxl
    import glob
    files = sorted(glob.glob(os.path.join(BRIDGE, 'reporter', 'output', 'opcua_report_*.xlsx')))
    if files:
        ws = openpyxl.load_workbook(files[-1], read_only=True).active
        hdr = next(ws.iter_rows(min_row=1, max_row=1, values_only=True))
        ncol = len([h for h in hdr if h])
        print('  文件: %s' % os.path.basename(files[-1]))
        print('  列数: %d（1 时间列 + %d 节点列）' % (ncol, ncol - 1))
        if ncol - 1 != len(NODES):
            print('  [警告] 报表列数与配置不一致 → 调度器可能未重启')
            print('          期望 %d，实际 %d' % (len(NODES), ncol - 1))
            ok = False
        else:
            print('  与配置一致 ✓')
    else:
        print('  未找到报表文件')
except Exception as e:
    print('  读取失败: %s' % e)

print()
print('=' * 58)
if ok:
    print('  验证通过')
else:
    print('  验证未完全通过，请检查上述警告')
print('=' * 58)

sys.exit(0 if ok else 1)