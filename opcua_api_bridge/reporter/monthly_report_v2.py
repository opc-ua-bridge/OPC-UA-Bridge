# -*- coding: utf-8 -*-
"""
月度报表生成器 V2（按工段分组多 sheet）
==================================================
与 V1 的差异
-----------
V1：单 sheet（月数据），309 列全部挤在一起，31 天数据难以浏览
V2：**每个工段分组一个 sheet**（磺化 / 酸化 / 中和碱熔），列数少、体积小、
    结构与「点位清单.xlsx」保持一致

取值口径与 V1 完全一致（整分钟分桶取桶内第一条），只是输出结构不同。

分组来源
---------
从 config/nodes.py 读取分组结构（由点位清单 Excel 生成），
因此表格改位点、新增工段分组，报表 sheet 会自动跟着变。

用法
----
    python reporter/monthly_report_v2.py --month 2026-10
    python reporter/monthly_report_v2.py --month 2026-05 --interval 3600
    python reporter/monthly_report_v2.py --month 2026-10 --single-sheet   # 退回单表
"""
import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import openpyxl
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from reporter.monthly_report import (          # 复用 V1 的取数与工具函数
    safe_table_name,
    short_node,
    parse_month,
    gen_minutes,
    query_node,
    DEFAULT_DB,
    COLOR_HEADER_BG,
    COLOR_HEADER_FONT,
)

CONFIG_DIR = ROOT / "config"


# --------------------------------------------------------------------------- #
# 分组结构
# --------------------------------------------------------------------------- #
def load_groups(nodes):
    """返回 [(分组名, [位点短名...]), ...]；nodes.py 不可用时回退为单一分组。

    分组顺序沿用 nodes.GROUPS 的分组顺序，与「同步位点.bat」菜单一致。
    ERR 位点紧跟其 PV 之后，保持与原表一致的 PV->ERR 配对顺序。
    """
    if str(CONFIG_DIR) not in sys.path:
        sys.path.insert(0, str(CONFIG_DIR))
    try:
        import nodes as nodes_mod
    except Exception as exc:
        print(f"[提示] 无法加载 config/nodes.py（{exc}），回退为单一分组")
        return [("全部", [short_node(n) for n in nodes])]

    # nodes.py 用 ns=1;s=XXX；REPORT_CONFIG 里同样是完整 ns 引用
    ns_index = {}
    for n in nodes:
        short = short_node(n)
        ns_index.setdefault(short, n)

    out = []
    used = set()
    for gname in nodes_mod.active_groups():
        d = nodes_mod.GROUPS[gname]
        ordered = []
        for pv in d["pv"]:
            if pv in ns_index:
                ordered.append(pv)
                used.add(pv)
            if pv in d["err"]:
                e = d["err"][pv]
                if e in ns_index:
                    ordered.append(e)
                    used.add(e)
        if ordered:
            out.append((gname, ordered))

    # nodes.py 里没有但配置里有（例如 EXTRA_KEEP）→ 归入「其他」
    leftover = [short_node(n) for n in nodes if short_node(n) not in used]
    if leftover:
        out.append(("其他", leftover))
    return out


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def generate(month_str: str, interval: int, outdir: Path, db_path: Path,
             suffix: str = "", single_sheet: bool = False,
             only_groups=None) -> str:
    start_dt, end_dt, month_str = parse_month(month_str)

    now_trunc = datetime.now().replace(second=0, microsecond=0)
    effective_end = min(end_dt, now_trunc)
    if effective_end <= start_dt:
        print(f"[跳过] {month_str} 尚无数据（起始 {start_dt}）")
        return ""

    start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S")
    end_iso = effective_end.strftime("%Y-%m-%dT%H:%M:%S")

    # 节点 → 短名，同时建立 分组: [短名] 映射
    node_short = {}
    for n in _all_nodes():
        node_short[n] = short_node(n)

    all_groups = load_groups(node_short)

    # 只导出指定工段分组
    if only_groups:
        want = {g.strip() for g in only_groups if g.strip()}
        picked = [(g, l) for g, l in all_groups if g in want]
        if not picked:
            print(f"[跳过] 指定的分组不存在：{', '.join(sorted(want))}")
            print(f"       可用分组：{', '.join(g for g, _ in all_groups)}")
            return ""
        groups = picked
    else:
        groups = all_groups

    if single_sheet:
        flat = [sn for _, lst in groups for sn in lst]
        groups = [("全部", flat)]

    total_cols = sum(len(lst) for _, lst in groups)
    print(f"月度报表 V2（分组多 sheet）| 月份: {month_str} | 间隔: {interval}s")
    print(f"  时间范围: {start_iso} ~ {end_iso}")
    print(f"  数据源  : {db_path}")
    print(f"  分组    : " + " | ".join(f"{g}={len(l)}列" for g, l in groups))
    print(f"  节点合计: {total_cols} 个")

    # 1) 只需查询本次导出的节点（按组过滤后大幅提速）
    need_shorts = {sn for _, lst in groups for sn in lst}
    all_nodes = [n for n in node_short if node_short[n] in need_shorts]

    t0 = time.time()
    conn = sqlite3.connect(str(db_path))
    has_any = False
    for n in all_nodes:
        try:
            row = conn.execute(
                f"SELECT 1 FROM [{safe_table_name(n)}] "
                f"WHERE timestamp >= ? AND timestamp < ? LIMIT 1",
                (start_iso, end_iso)).fetchone()
            if row:
                has_any = True
                break
        except sqlite3.Error:
            continue
    if not has_any:
        conn.close()
        print(f"[跳过] {month_str} 在历史库中无任何数据（未生成空文件）")
        return ""
    print(f"  有数据探测: 通过（需查询 {len(all_nodes)} 个节点）")

    # 2) 一次性查出所有节点该月数据（SQLite 游标复用，避免重复扫描）
    data = {}
    try:
        for i, n in enumerate(all_nodes, start=1):
            data[n] = query_node(conn, safe_table_name(n), start_iso, end_iso)
            if i % 50 == 0 or i == len(all_nodes):
                print(f"  已查询 {i}/{len(all_nodes)} 个节点...")
    finally:
        conn.close()
    print(f"  查询耗时: {time.time() - t0:.1f} 秒")

    # 3) 写入多 sheet
    t1 = time.time()
    outdir.mkdir(parents=True, exist_ok=True)

    # 只导出一个分组时，文件名带上工段名，避免与全量报表互相覆盖
    if only_groups and len(groups) == 1 and not single_sheet:
        gtag = "_".join(groups[0][0].split())
        auto_suffix = f"{suffix}_{gtag}"
    else:
        auto_suffix = suffix
    output_file = outdir / f"opcua_monthly_{month_str}{auto_suffix}.xlsx"

    # 防覆盖：默认带 _分组版 后缀；若明确要覆盖（--overwrite）则允许
    if output_file.exists() and not suffix:
        print(f"[提示] {output_file.name} 已存在，将被覆盖"
              f"（如需保留旧版请加 --suffix _分组版）")

    wb = openpyxl.Workbook(write_only=True)
    # write_only 模式下不存在默认 sheet，无需 remove

    minutes = list(gen_minutes(start_dt, effective_end, interval))
    row_count = 0

    for gname, shorts in groups:
        ws = wb.create_sheet(gname[:31])    # sheet 名上限 31 字符
        head = WriteOnlyCell(ws, value="时间")
        head.font = Font(bold=True, color=COLOR_HEADER_FONT, size=11)
        head.fill = PatternFill("solid", fgColor=COLOR_HEADER_BG)
        cells = [head]
        for sn in shorts:
            c = WriteOnlyCell(ws, value=sn)
            c.font = Font(bold=True, color=COLOR_HEADER_FONT, size=11)
            c.fill = PatternFill("solid", fgColor=COLOR_HEADER_BG)
            cells.append(c)
        ws.append(cells)
        ws.freeze_panes = "A2"
        ws.column_dimensions["A"].width = 20
        for col_i in range(2, len(shorts) + 2):
            ws.column_dimensions[get_column_letter(col_i)].width = 22

        # 短名 → 完整节点名，避免每行再转换
        full_by_short = {}
        for n in all_nodes:
            if node_short[n] in shorts:
                full_by_short[node_short[n]] = n

        for minute in minutes:
            key = minute.strftime("%Y-%m-%d %H:%M")
            row = [minute.strftime("%Y-%m-%d %H:%M:%S")]
            for sn in shorts:
                d = data.get(full_by_short[sn])
                row.append(d.get(key, "") if d else "")
            ws.append(row)
        row_count = len(minutes)
        print(f"    sheet [{gname}] {len(shorts)} 列 × {row_count} 行")

    wb.save(str(output_file))
    print(f"  写入耗时: {time.time() - t1:.1f} 秒")
    print(f"[OK] 分组版月报表已生成: {output_file}")
    print(f"     sheet 数: {len(groups)} | 每行: {row_count} 行 × {total_cols} 节点列")
    return str(output_file)


def _all_nodes():
    from reporter.config import REPORT_CONFIG
    return REPORT_CONFIG["fixed_nodes"]


def main():
    ap = argparse.ArgumentParser(description="月度报表生成器 V2（每工段分组一个 sheet）")
    ap.add_argument("--month", default=datetime.now().strftime("%Y-%m"))
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--outdir", default=str(HERE / "output" / "monthly"))
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--suffix", default="_分组版",
                help="文件名后缀，默认 _分组版（避免覆盖 V1 单表版）")
    ap.add_argument("--single-sheet", action="store_true", help="退回单表模式（便于对比）")
    ap.add_argument("--overwrite", action="store_true",
                    help="不加后缀，直接写 V1 同名文件（会覆盖，慎用）")
    ap.add_argument("--groups", default="",
                    help="只导出指定工段分组，逗号分隔（如 酸化）；不填=全部分组")
    args = ap.parse_args()

    db_path = Path(args.db).resolve()
    if not db_path.exists():
        print(f"[错误] SQLite 数据库不存在: {db_path}")
        sys.exit(1)

    groups = [x.strip() for x in args.groups.split(',') if x.strip()] or None

    generate(
        month_str=args.month,
        interval=args.interval,
        outdir=Path(args.outdir).resolve(),
        db_path=db_path,
        suffix="" if args.overwrite else args.suffix,
        single_sheet=args.single_sheet,
        only_groups=groups,
    )


if __name__ == "__main__":
    main()