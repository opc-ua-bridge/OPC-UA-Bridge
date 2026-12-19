# -*- coding: utf-8 -*-
"""
点位清单同步工具（表格驱动）
==================================================
唯一权威来源 = 点位清单 Excel 表格（每个 sheet = 一个工段分组）

设计原则
--------
1. 表格里每个 sheet 对应一个分组（如磺化 / 酸化 / 中和碱熔），
   将来新增分组只需在表格加一个 sheet，本工具与运行时均无需改代码。
2. 每行：仪表实时值 + 仪表故障信号（ERR，可为空）；仪表单位 / 仪表描述
   仅作看板展示与搜索的元信息，不参与订阅。
3. 只读表格 + 只生成报告，默认不修改任何生产配置。
   加 --apply 才写出 nodes.py，并自动把所用表格同步为项目内基准表
   （旧版归档到 config/history/），保证基准表与实际生效来源永不脱节。
4. 支持直接读取桌面原始表格，无需先把副本替换进项目。

用法
----
    python scripts/sync_nodes.py                      # 用项目内基准表出报告
    python scripts/sync_nodes.py --table <路径>        # 指定表格（可拖入bat）
    python scripts/sync_nodes.py --apply              # 报告确认后写出 nodes.py
    python scripts/sync_nodes.py --dry-groups 磺化酸化  # 只纳入指定分组订阅
"""
import argparse
import hashlib
import os
import re
import shutil
import sys
import time
from collections import Counter, OrderedDict

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.dirname(HERE)
sys.path.insert(0, BRIDGE)

DEFAULT_TABLE = os.path.join(BRIDGE, 'config', '点位清单.xlsx')
NODES_OUT = os.path.join(BRIDGE, 'config', 'nodes.py')
BASELINE_OUT = os.path.join(BRIDGE, 'config', 'active_baseline.txt')
SNAPSHOT_DIR = os.path.join(BRIDGE, 'config', 'history')

# ── 命名规则（换厂 / 新项目只改 config/naming_rules.json，不改代码）──────
# 列描述（表头）是唯一的语义入口；后缀仅用于预览诊断，绝不参与逻辑判定。
RULES_PATH = os.path.join(BRIDGE, 'config', 'naming_rules.json')


def load_rules(path=None):
    """加载命名规则；文件缺失时回退到与旧版等价的最小规则并告警。"""
    import json
    p = path or RULES_PATH
    if not os.path.exists(p):
        print('[WARN] 未找到命名规则 %s，使用内置最小规则（等价于旧版行为）' % p)
        return {
            'column_roles': {
                'priority': ['ignore', 'err', 'unit', 'pv'],
                'ignore': ['序号', '编号', '备注', '联锁'],
                'err': ['故障'], 'unit': ['单位'],
                'pv': ['实时值', '测量值', '位号', '点位'],
            },
            'instrument_types': {}, 'kind_separator': '_',
            'ns': 'ns=1;s=', 'suffix_hints': {'pv': [], 'err': []},
            'fault_semantics': {'active_values': [1, True, '1'],
                                'quality_good': 'Good',
                                'normal_label': 'Good', 'fault_label': 'Bad'},
            'sheet_name': {'max_len': 31,
                           'illegal_chars': ['[', ']', ':', '*', '?', '/', '\\']},
            'node_id_pattern': r'^[A-Za-z0-9_]+\.[A-Za-z0-9_]+$',
        }
    with open(p, encoding='utf-8') as f:
        return json.load(f)


RULES = load_rules()
NS = RULES['ns']


# --------------------------------------------------------------------------- #
# 快照管理：保证项目内基准表与被应用的表格始终一致
# --------------------------------------------------------------------------- #
def file_fingerprint(path):
    """内容指纹（忽略修改时间差异）"""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    parts = []
    for name in wb.sheetnames:
        if name == '填写说明':
            continue  # 说明 sheet 不参与指纹，避免改说明文字误触发表格变化
        parts.append(name)
        for row in wb[name].iter_rows(values_only=True):
            parts.append('|'.join('' if v is None else str(v) for v in row))
    wb.close()
    return hashlib.md5('\n'.join(parts).encode('utf-8')).hexdigest()


def sync_snapshot(src_table):
    """把实际使用的表格同步为项目内基准表，返回 (是否变化, 说明)"""
    if os.path.abspath(src_table) == os.path.abspath(DEFAULT_TABLE):
        return False, '使用的就是项目内基准表，无需同步'

    src_fp = file_fingerprint(src_table)
    if os.path.exists(DEFAULT_TABLE):
        dst_fp = file_fingerprint(DEFAULT_TABLE)
        if src_fp == dst_fp:
            return False, '项目内基准表与所用表格内容一致，无需更新'
        # 旧版归档，避免历史版本丢失
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        old = os.path.join(SNAPSHOT_DIR, '点位清单.%s.xlsx' % stamp)
        shutil.copy2(DEFAULT_TABLE, old)
        note = '基准表已更新，旧版归档至 config/history/%s.xlsx' % stamp
    else:
        note = '首次生成项目内基准表'

    shutil.copy2(src_table, DEFAULT_TABLE)
    return True, note


# --------------------------------------------------------------------------- #
# 读取表格
# --------------------------------------------------------------------------- #
# 合法点位格式由命名规则给出：只校验字符集与「必须有一个点」，不认后缀。
# 单位值（kg/h、℃、r/min、PH ...）一律不匹配，用作最后一道防误订阅的闸门。
NODE_RE = re.compile(RULES['node_id_pattern'])


def col_roles(header, rules=None, with_detail=False):
    """按【表头描述】定位列角色，返回 {'pv': i, 'err': i, 'unit': i, 'desc': i}。

    与旧版的三点区别（换厂适配）：
      1) 角色词来自 naming_rules.json，可配；不再硬编码「单位/故障/值」。
      2) 不再用 endswith('值') 模糊猜测 —— 「设定值」「报警值」曾会抢走 pv 列。
      3) 认不出 pv 列时【硬失败】，绝不回退固定列号（回退会把单位列当故障列订阅）。
    联锁明确归 ignore：不属于故障，不订阅、不计入 ERR_NODES。

    with_detail=True 时返回 (roles, detail)，供 Web 预览展示列角色映射。
    """
    R = rules or RULES
    cr = R['column_roles']
    priority = cr.get('priority', ['ignore', 'err', 'unit', 'pv'])
    words = {r: [str(w) for w in cr.get(r, [])]
             for r in ('ignore', 'err', 'unit', 'desc', 'pv')}
    roles, detail = {}, {'columns': [], 'ambiguous': [], 'ignored': []}
    for i, raw in enumerate(header):
        h = str(raw).strip() if raw is not None else ''
        if not h:
            continue
        matched = next((r for r in priority
                        if any(w and w.lower() in h.lower() for w in words[r])), None)
        if matched is None:
            detail['columns'].append({'index': i, 'header': h, 'role': 'unrecognized'})
            continue
        detail['columns'].append({'index': i, 'header': h, 'role': matched})
        if matched == 'ignore':
            detail['ignored'].append({'index': i, 'header': h})
            continue
        if matched in roles:
            detail['ambiguous'].append({'role': matched, 'index': i, 'header': h})
        else:
            roles[matched] = i
    return (roles, detail) if with_detail else roles


def read_table(path, rules=None, with_diagnostics=False):
    """读取点位清单，返回 OrderedDict{分组名: {'pv','err','unit','desc'}}。

    语义一律来自表头列描述。with_diagnostics=True 时额外返回诊断字典
    （列角色映射、被拒值、未登记前缀/后缀、sheet 名问题、计数），供 Web 预览。
    """
    import openpyxl

    if not os.path.exists(path):
        raise FileNotFoundError('找不到点位清单表格：%s' % path)

    R = rules or RULES
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    groups = OrderedDict()
    rejected = Counter()
    diagnostics = {
        'sheets': {}, 'rejected': {}, 'unregistered_kinds': [],
        'unregistered_suffixes': [], 'sheet_name_issues': [], 'duplicate_nodes': [],
        'counts': {'pv': 0, 'err': 0, 'unit': 0, 'ignored_columns': 0},
    }

    for name in wb.sheetnames:
        if name == '填写说明':
            continue  # 填写说明是给人看的文档 sheet，无位号数据，跳过以免硬失败
        ws = wb[name]
        pv, err, unit, desc = [], OrderedDict(), OrderedDict(), OrderedDict()
        i_pv = i_err = i_unit = i_desc = None

        for r_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if not row:
                continue
            if r_idx == 1:
                # 首行是表头 → 按【列描述】定位。认不出 PV 列直接硬失败，
                # 取消旧版的 "1,2,None" 静默回退（那会把单位列当故障列订阅）。
                roles, cdetail = col_roles(row, R, with_detail=True)
                i_pv = roles.get('pv')
                i_err = roles.get('err')
                i_unit = roles.get('unit')
                i_desc = roles.get('desc')
                if i_pv is None:
                    headers = [str(x).strip() if x is not None else '' for x in row]
                    raise ValueError(
                        '表头无法识别「实时值」列（sheet=%r，表头=%r）。'
                        '请在 config/naming_rules.json 的 column_roles.pv 补充新厂列名。'
                        '禁止回退固定列号。' % (name, headers))
                diagnostics['sheets'][name] = cdetail
                diagnostics['counts']['ignored_columns'] += len(cdetail['ignored'])
                for a in cdetail['ambiguous']:
                    diagnostics['sheet_name_issues'].append(
                        'sheet「%s」第 %d 列「%s」也像 %s 列，已取最左列'
                        % (name, a['index'], a['header'], a['role']))
                continue

            def cell(i):
                if i is None or i >= len(row):
                    return ''
                v = row[i]
                return str(v).strip() if v is not None else ''

            pv_id = cell(i_pv)
            if not pv_id or pv_id == 'None':
                continue

            # 闸门：不是合法点位格式（例如误把单位列当成了点位列）直接丢弃并计数
            if not NODE_RE.match(pv_id):
                rejected[pv_id] += 1
                continue

            pv.append(pv_id)

            u = cell(i_unit)
            if u and u != 'None':
                unit[pv_id] = u

            dsc = cell(i_desc)
            if dsc and dsc != 'None':
                desc[pv_id] = dsc

            err_id = cell(i_err)
            if err_id and err_id != 'None':
                if NODE_RE.match(err_id):
                    err[pv_id] = err_id
                else:
                    rejected[err_id] += 1

        # 重复位号只订阅一次（write_nodes 会保序去重），但要提示用户表格有重复行
        for node, n in Counter(pv).items():
            if n > 1:
                diagnostics['duplicate_nodes'].append(
                    'sheet「%s」位号「%s」重复 %d 行，已自动去重只订阅 1 次'
                    % (name, node, n))
        groups[name] = {'pv': pv, 'err': err, 'unit': unit, 'desc': desc}
    wb.close()

    if rejected:
        print()
        print('[拦截] 以下 %d 类值不符合点位格式，已拒绝订阅（多半是单位或说明文字）：' % len(rejected))
        for v, c in rejected.most_common(12):
            print('        %-16s x%d' % (v, c))
        print()

    if with_diagnostics:
        diagnostics['rejected'] = dict(rejected)
        sep = R.get('kind_separator', '_')
        kinds, suffixes = set(), set()
        for g in groups.values():
            kinds.update(x.split(sep)[0] for x in g['pv'])
            for x in list(g['pv']) + list(g['err'].values()):
                if '.' in x:
                    suffixes.add('.' + x.rsplit('.', 1)[1])
        known_kinds = {c for codes in R['instrument_types'].values()
                       if isinstance(codes, list) for c in codes}
        diagnostics['unregistered_kinds'] = sorted(kinds - known_kinds)
        hints = {s for k in ('pv', 'err') for s in R['suffix_hints'].get(k, [])}
        diagnostics['unregistered_suffixes'] = sorted(suffixes - hints)
        diagnostics['counts']['pv'] = sum(len(g['pv']) for g in groups.values())
        diagnostics['counts']['err'] = sum(len(g['err']) for g in groups.values())
        diagnostics['counts']['unit'] = sum(len(g['unit']) for g in groups.values())
        diagnostics['counts']['desc'] = sum(len(g.get('desc', {})) for g in groups.values())
        maxlen = R['sheet_name']['max_len']
        illegal = R['sheet_name']['illegal_chars']
        seen_titles = {}
        for s in groups:
            if len(s) > maxlen:
                diagnostics['sheet_name_issues'].append(
                    'sheet「%s」超过 %d 字符，将被截断为「%s」' % (s, maxlen, s[:maxlen]))
            bad = [c for c in illegal if c in s]
            if bad:
                diagnostics['sheet_name_issues'].append(
                    'sheet「%s」含 Excel 非法字符 %r' % (s, ''.join(bad)))
            t = s[:maxlen]
            if t in seen_titles:
                diagnostics['sheet_name_issues'].append(
                    'sheet「%s」与「%s」截断后同名，openpyxl 会自动改名'
                    % (s, seen_titles[t]))
            seen_titles[t] = s
        return groups, diagnostics
    return groups


# --------------------------------------------------------------------------- #
# 读取当前订阅
# --------------------------------------------------------------------------- #
def current_subscribed():
    """生产实际生效的订阅位点短名集合。

    注意：config.py 的fixed_nodes 已改为读取 config/nodes.py，
    因此「重新读取 config」拿到的是上次生成的 nodes.py，会自我累积。
    这里改为读取「上一次 --apply 落地时记录的生产基线文件」，
    保证 --keep-current 永远以真实生效量为准。
    """
    try:
        if os.path.exists(BASELINE_OUT):
            with open(BASELINE_OUT, encoding='utf-8') as f:
                return set(x.strip() for x in f if x.strip())
        # 无基线文件（首次运行）→ 回退读当前 nodes.py 的活跃节点
        _cfg = os.path.join(BRIDGE, 'config')
        if _cfg not in sys.path:
            sys.path.insert(0, _cfg)
        import nodes
        return set(x.split(';s=')[-1] for x in nodes.active_nodes())
    except Exception as e:
        print('[WARN] 无法读取生产基线（%s），按空集处理' % e)
        return set()


def atomic_write_text(path, content):
    """原子写文本：临时文件 → fsync → os.replace，杜绝重启读到半截文件。"""
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save_baseline(nodes_short):
    """记录本次将生效的订阅清单，作为下次的生产基线（原子写）"""
    atomic_write_text(BASELINE_OUT, ''.join(x + '\n' for x in nodes_short))


def classify(node, err_nodes):
    """按【列描述判定结果】归类 PV / ERR，绝不靠后缀。

    err_nodes 由 read_table 的 err 映射提供；后缀在换厂时不可靠。
    """
    return 'ERR' if node in err_nodes else 'PV'


def node_kind(node):
    """仪表类型：FIT / IIAS / TIT ...（取前缀）"""
    return node.split('_')[0]


# --------------------------------------------------------------------------- #
# 对账报告
# --------------------------------------------------------------------------- #
def build_report(groups, cur):
    rows = []
    for gname, g in groups.items():
        for pv in g['pv']:
            rows.append({'group': gname, 'node': pv, 'kind': 'PV'})
        for pv, e in g['err'].items():
            rows.append({'group': gname, 'node': e, 'kind': 'ERR'})

    table_set = set(r['node'] for r in rows)
    keep = sorted(table_set & cur)          # 表格有、已订阅 -> 保留
    add = sorted(table_set - cur)           # 表格有、未订阅 -> 新增
    drop = sorted(cur - table_set)          # 已订阅、表格没有 -> 删除
    return rows, keep, add, drop


def print_report(groups, rows, keep, add, drop, cur):
    err_nodes = {e for g in groups.values() for e in g['err'].values()}
    W = 64
    print('=' * W)
    print('  点位清单同步 - 对账报告')
    print('=' * W)

    print()
    print('【表格分组】共 %d 个' % len(groups))
    for gname, g in groups.items():
        n_pv = len(g['pv'])
        n_err = len(g['err'])
        no_err = [x for x in g['pv'] if x not in g['err']]
        print('  %-10s 位点 %3d  (PV %3d + ERR %3d)   无ERR的PV %d 个' % (
            gname, n_pv + n_err, n_pv, n_err, len(no_err)))

    print()
    print('【汇总】')
    print('  表格位点总数      : %4d' % len(set(r['node'] for r in rows)))
    print('  当前已订阅        : %4d' % len(cur))
    print('  保留(表格有+已订阅): %4d' % len(keep))
    print('  新增(表格有未订阅): %4d' % len(add))
    print('  删除(已订阅表格无): %4d' % len(drop))

    if add:
        print()
        print('-' * W)
        print('【新增】%d 个' % len(add))
        by_g = OrderedDict()
        for r in rows:
            if r['node'] in add:
                by_g.setdefault(r['group'], []).append(r['node'])
        for gname, lst in by_g.items():
            c = Counter(classify(x, err_nodes) for x in lst)
            print('  %s (%d): PV %d + ERR %d' % (
                gname, len(lst), c.get('PV', 0), c.get('ERR', 0)))
            for x in lst:
                print('      + %s' % x)

    if drop:
        print()
        print('-' * W)
        print('【删除】%d 个' % len(drop))
        for x in drop:
            print('      - %s' % x)

    if keep:
        print()
        print('-' * W)
        print('【保留】%d 个（已订阅且表格中存在，不重复订阅）' % len(keep))
        by_g = OrderedDict()
        node2grp = {r['node']: r['group'] for r in rows}
        for x in keep:
            by_g.setdefault(node2grp.get(x, '?'), []).append(x)
        for gname, lst in by_g.items():
            print('  %s: %d 个' % (gname, len(lst)))

    print()
    print('-' * W)
    print('【仪表类型分布】表格全量')
    c = Counter(node_kind(r['node']) for r in rows)
    print('  ' + '  '.join('%s=%d' % (k, v) for k, v in sorted(c.items())))
    print('=' * W)


# --------------------------------------------------------------------------- #
# 写出 nodes.py
# --------------------------------------------------------------------------- #
def write_nodes(groups, only_groups=None, cur=None, keep_extra=None, only_nodes=None,
                out_path=None, rules=None):
    R = rules or RULES
    sel = OrderedDict()
    for gname, g in groups.items():
        if only_groups and gname not in only_groups:
            continue
        sel[gname] = g
    keep_extra = keep_extra or []
    only_nodes = only_nodes or []

    lines = []
    lines.append('# -*- coding: utf-8 -*-')
    lines.append('"""')
    lines.append('OPC UA 点位清单（自动生成，请勿手工编辑）')
    lines.append('')
    lines.append('本文件由 scripts/sync_nodes_v2.py 依据点位清单 Excel 自动生成。')
    lines.append('PV / 故障信号的语义由表头列描述判定并固化为 ERR_NODES / ERR_TO_PV，')
    lines.append('下游一律查集合，禁止用点位后缀推断（换厂后缀不固定）。')
    lines.append('修改位点请改Excel 表格后重新运行同步工具，不要直接改本文件。')
    lines.append('')
    lines.append('结构：GROUPS[分组名] = {')
    lines.append('    "order": 分组序号,')
    lines.append('    "pv":   [实时值位点...],       # 卡片/数据源')
    lines.append('    "err":  {PV位点: ERR位点},    # 故障信号配对，无 ERR 的 PV 不出现在此')
    lines.append('}')
    lines.append('"""')
    lines.append('')
    lines.append('GROUPS = {')
    for idx, (gname, g) in enumerate(sel.items(), start=1):
        lines.append('    %r: {' % gname)
        lines.append('        "order": %d,' % idx)
        lines.append('        "pv": [')
        # 同一位号在表格中重复出现时只订阅一次：active_nodes() 按 pv 列表逐行
        # append、不去重，而 web 预览的 new_count 用 set 去重，两边口径不一致
        # 会导致写后校验失败（期望去重数、实际含重复）。此处保序去重统一口径。
        seen_pv = set()
        for pv in g['pv']:
            if pv in seen_pv:
                continue
            seen_pv.add(pv)
            lines.append('            %r,' % pv)
        lines.append('        ],')
        lines.append('        "err": {')
        for pv, e in g['err'].items():
            lines.append('            %r: %r,' % (pv, e))
        lines.append('        },')
        lines.append('    },')
    lines.append('}')
    lines.append('')
    lines.append('# ── 仪表单位 / 仪表描述（仅作展示与搜索元信息，绝不参与订阅）──────')
    lines.append('# 来源：点位清单表格的「仪表单位」「仪表描述」列。带「仪表」前缀的列才是订阅点位，')
    lines.append('# 这两列只用于看板/报表显示，订阅逻辑不得读取本字典。')
    lines.append('UNITS = {')
    for gname, g in sel.items():
        if not g.get('unit'):
            continue
        lines.append('    # %s' % gname)
        for pv, u in g['unit'].items():
            lines.append('    %r: %r,' % (pv, u))
    lines.append('}')
    lines.append('')
    lines.append('DESCRIPTIONS = {')
    for gname, g in sel.items():
        if not g.get('desc'):
            continue
        lines.append('    # %s' % gname)
        for pv, dsc in g['desc'].items():
            lines.append('    %r: %r,' % (pv, dsc))
    lines.append('}')
    lines.append('')
    lines.append('# ── 语义集合（表头列描述是唯一权威，下游零后缀判断）────────')
    lines.append('ERR_NODES = {')
    for g in sel.values():
        for e in g['err'].values():
            lines.append('    %r,' % e)
    lines.append('}')
    lines.append('ERR_TO_PV = {')
    for g in sel.values():
        for pv, e in g['err'].items():
            lines.append('    %r: %r,' % (e, pv))
    lines.append('}')
    lines.append('')
    lines.append('def is_err(node):')
    lines.append('    """故障信号判定：只查列描述生成的集合，不看后缀。"""')
    lines.append('    return node in ERR_NODES')
    lines.append('')
    lines.append('NS = %r' % NS)
    lines.append('')
    lines.append('# ── 仪表类型标签（一个标签可对应多个前缀，来自 naming_rules.json）──')
    lines.append('KIND_LABELS = {')
    kinds = {}
    for label, codes in (R.get('instrument_types') or {}).items():
        if isinstance(codes, list):
            for c in codes:
                kinds.setdefault(c, label)
    for c in sorted(kinds):
        lines.append('    %r: %r,' % (c, kinds[c]))
    lines.append('}')
    lines.append('KIND_SEPARATOR = %r' % R.get('kind_separator', '_'))
    lines.append('')
    lines.append('# ── 故障值语义（换厂可能 1=正常 / 0=故障，改 naming_rules.json 即可）──')
    lines.append('FAULT_SEMANTICS = %r' % (R['fault_semantics'],))
    lines.append('')
    lines.append('# ── 启用范围（分批放量开关）──────────────────────────────')
    lines.append('# ACTIVE_GROUPS = None  → 订阅全部分组')
    lines.append('# ACTIVE_GROUPS = [..] → 只订阅列出的分组')
    lines.append('ACTIVE_GROUPS = %r' % (list(sel.keys()) if not only_groups else only_groups))
    lines.append('')
    lines.append('# ── ONLY_NODES 白名单（非空时只订阅这些位点，忽略 ACTIVE_GROUPS）──')
    lines.append('# 用于分批放量：只增不减地逐步扩容，而不必一次性订阅整组')
    lines.append('ONLY_NODES = [')
    for x in only_nodes:
        lines.append('    %r,' % x)
    lines.append(']')
    lines.append('')
    lines.append('# ── 额外保留节点（表格里没有但暂不删除的过渡项）─────────')
    lines.append('# 例：FIQ_*.OUT 表格中已不再列出，但下线前先保持订阅，避免历史断档')
    lines.append('EXTRA_KEEP = [')
    for x in keep_extra:
        lines.append('    %r,' % x)
    lines.append(']')
    lines.append('')
    lines.append('')
    lines.append('def active_groups():')
    lines.append('    """返回实际启用的分组名列表"""')
    lines.append('    if ACTIVE_GROUPS is None:')
    lines.append('        return list(GROUPS.keys())')
    lines.append('    return [g for g in GROUPS if g in ACTIVE_GROUPS]')
    lines.append('')
    lines.append('')
    lines.append('def active_nodes():')
    lines.append('    """展开为完整 ns 引用字符串列表（供订阅使用）"""')
    lines.append('    if ONLY_NODES:')
    lines.append('        return [%r + x for x in ONLY_NODES]' % NS)
    lines.append('    out = []')
    lines.append('    for g in active_groups():')
    lines.append('        d = GROUPS[g]')
    lines.append('        for pv in d["pv"]:')
    lines.append('            out.append(%r + pv)' % NS)
    lines.append('        for err in d["err"].values():')
    lines.append('            out.append(%r + err)' % NS)
    lines.append('    for x in EXTRA_KEEP:')
    lines.append('        out.append(%r + x)' % NS)
    lines.append('    return out')
    lines.append('')
    lines.append('')
    lines.append('def all_pv():')
    lines.append('    """全部实时值位点短名（不含 ERR）"""')
    lines.append('    if ONLY_NODES:')
    lines.append('        return [x for x in ONLY_NODES if x not in ERR_NODES]')
    lines.append('    out = []')
    lines.append('    for g in active_groups():')
    lines.append('        out.extend(GROUPS[g]["pv"])')
    lines.append('    out.extend(EXTRA_KEEP)')
    lines.append('    return out')
    lines.append('')
    lines.append('')
    lines.append('def all_nodes():')
    lines.append('    """全部位点短名（含 ERR）"""')
    lines.append('    if ONLY_NODES:')
    lines.append('        return list(ONLY_NODES)')
    lines.append('    out = []')
    lines.append('    for g in active_groups():')
    lines.append('        d = GROUPS[g]')
    lines.append('        for pv in d["pv"]:')
    lines.append('            out.append(pv)')
    lines.append('            if pv in d["err"]:')
    lines.append('                out.append(d["err"][pv])')
    lines.append('    out.extend(EXTRA_KEEP)')
    lines.append('    return out')
    lines.append('')
    lines.append('')
    lines.append('def unit_of(node):')
    lines.append('    """返回单位；故障点靠 ERR_TO_PV 反查其 PV 的单位，不拼后缀。"""')
    lines.append('    if node in UNITS:')
    lines.append('        return UNITS[node]')
    lines.append('    if node in ERR_NODES:')
    lines.append('        pv = ERR_TO_PV.get(node)')
    lines.append('        return UNITS.get(pv, "") if pv else ""')
    lines.append('    return ""')
    lines.append('')
    lines.append('')
    lines.append('def desc_of(node):')
    lines.append('    """返回仪表描述；故障点靠 ERR_TO_PV 反查其 PV 的描述，不拼后缀。"""')
    lines.append('    if node in DESCRIPTIONS:')
    lines.append('        return DESCRIPTIONS[node]')
    lines.append('    if node in ERR_NODES:')
    lines.append('        pv = ERR_TO_PV.get(node)')
    lines.append('        return DESCRIPTIONS.get(pv, "") if pv else ""')
    lines.append('    return ""')
    lines.append('')

    atomic_write_text(out_path or NODES_OUT, '\n'.join(lines))
    return sel


# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description='点位清单同步工具')
    ap.add_argument('--table', default=DEFAULT_TABLE, help='点位清单 Excel 路径')
    ap.add_argument('--apply', action='store_true', help='写出 config/nodes.py')
    ap.add_argument('--dry-groups', default='', help='只纳入这些分组（逗号分隔）')
    ap.add_argument('--keep-extra', default='', help='额外保留的节点（逗号分隔），如FIQ_05R301F01.OUT')
    ap.add_argument('--keep-current', action='store_true',
                    help='白名单模式：只订阅「当前已订阅且表格中存在」+ --dry-groups 指定分组，'
                         '实现只增不减的精确扩容')
    args = ap.parse_args()

    groups = read_table(args.table)
    cur = current_subscribed()
    rows, keep, add, drop = build_report(groups, cur)

    only = [x.strip() for x in args.dry_groups.split(',') if x.strip()] or None
    extra = [x.strip() for x in args.keep_extra.split(',') if x.strip()]

    # 白名单模式：当前已有的 40 个 + 指定分组全部
    only_nodes = []
    if args.keep_current:
        for x in keep:
            only_nodes.append(x)
        for gname in (only or []):
            g = groups.get(gname)
            if not g:
                continue
            for pv in g['pv']:
                only_nodes.append(pv)
                if pv in g['err']:
                    only_nodes.append(g['err'][pv])
        seen = set()
        only_nodes = [x for x in only_nodes if not (x in seen or seen.add(x))]

    print()
    print('表格路径: %s' % args.table)
    if only:
        print('仅纳入分组: %s（其余分组仍列出但不订阅）' % ', '.join(only))
    if extra:
        print('额外保留: %s' % ', '.join(extra))
    if args.keep_current:
        print('白名单模式：当前已有 %d + 指定分组新增 %d = %d 个' % (
            len(keep), len(only_nodes) - len(keep), len(only_nodes)))
    print()
    print_report(groups, rows, keep, add, drop, cur)

    if args.apply:
        # 先同步基准表，保证项目内基准表 == 实际生效的位点来源
        changed, note = sync_snapshot(args.table)
        print()
        print('[快照] %s' % note)

        sel = write_nodes(groups, only, cur, extra, only_nodes)
        n_group = sum(len(g['pv']) + len(g['err']) for g in sel.values())

        # 记录本次将生效的订阅清单，作为下次的生产基线
        if only_nodes:
            final = list(only_nodes)
        else:
            final = []
            for gname in (only or sel.keys()):
                d = sel[gname]
                for pv in d['pv']:
                    final.append(pv)
                    if pv in d['err']:
                        final.append(d['err'][pv])
            final.extend(extra)
        save_baseline(final)

        print()
        print('[OK] 已写出 %s' % NODES_OUT)
        if only_nodes:
            print('     白名单模式：实际订阅 %d 个位点' % len(only_nodes))
        else:
            print('     纳入分组 %d 个，表格位点 %d 个，额外保留 %d 个' % (
                len(sel), n_group, len(extra)))
            print('     订阅总数将为: %d' % (n_group + len(extra)))
        print('     生产基线已记录到 config/active_baseline.txt')
        print('     注意：订阅清单在内存中，需重启 OPCUABridge 才生效。')
    else:
        # 只看报告时也提示基准表是否已落后
        if os.path.abspath(args.table) != os.path.abspath(DEFAULT_TABLE):
            if os.path.exists(DEFAULT_TABLE):
                same = file_fingerprint(args.table) == file_fingerprint(DEFAULT_TABLE)
                print()
                if same:
                    print('[提示] 项目内基准表与所用表格内容一致。')
                else:
                    print('[提示] 项目内基准表与所用表格不同步。')
                    print('       输入 y 应用时会自动同步基准表（旧版归档到 config/history）。')
        print()
        print('[提示] 本次仅出报告，未修改任何文件。')
        print('       确认无误后加 --apply 写出 nodes.py。')


if __name__ == '__main__':
    main()