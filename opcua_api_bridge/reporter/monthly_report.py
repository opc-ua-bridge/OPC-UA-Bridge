"""
月度报表生成器 V1（直读 SQLite，一次性生成整月）

与逐分钟追加的 opcua_report_YYYY-MM.xlsx 的区别：
- 本脚本直接从 SQLite 历史库查询整月数据，一次性生成
- 每行固定 1 分钟间隔（时间轴对齐，缺失的分钟留空，不跳过）
- 可重复运行：每次运行重新生成当月报表（覆盖同名文件）

用法：
    python monthly_report.py                    # 生成当月报表
    python monthly_report.py --month 2026-09    # 生成指定月份
    python monthly_report.py --interval 300     # 每 5 分钟一行
"""

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import openpyxl
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from reporter.config import REPORT_CONFIG

# ── 配置 ───────────────────────────────────────────

DEFAULT_OUTDIR = ROOT / "reporter" / "output" / "monthly"
DEFAULT_DB = ROOT / "data" / "history.db"

COLOR_HEADER_BG = "1F4E79"
COLOR_HEADER_FONT = "FFFFFF"


# ── 辅助函数 ───────────────────────────────────────

def short_node(node_id: str) -> str:
    """ns=1;s=FIT_05R301F01.PV -> FIT_05R301F01.PV"""
    if ";" in node_id:
        node_id = node_id.split(";", 1)[1]
    for prefix in ("s=", "i=", "g=", "b="):
        if node_id.startswith(prefix):
            node_id = node_id[len(prefix):]
            break
    return node_id


def safe_table_name(node_id: str) -> str:
    """与 src/storage 的 _safe_table_name 保持一致"""
    safe = node_id.replace("=", "_eq_").replace(";", "_sc_").replace(".", "_dot_")
    return f"h_{safe}"


def parse_month(month_str: str):
    """'2026-10' -> (start_dt, end_dt, month_str)"""
    dt = datetime.strptime(month_str, "%Y-%m")
    if dt.month == 12:
        nxt = dt.replace(year=dt.year + 1, month=1, day=1)
    else:
        nxt = dt.replace(month=dt.month + 1, day=1)
    return dt, nxt, month_str


def gen_minutes(start: datetime, end: datetime, step: int = 60):
    """生成对齐的时间轴（每分钟一个刻度）"""
    cur = start.replace(second=0, microsecond=0)
    delta = timedelta(seconds=step)
    while cur < end:
        yield cur
        cur += delta


def query_node(conn, table: str, start_iso: str, end_iso: str) -> dict:
    """
    查询单个节点，按分钟分桶，每桶取该分钟内最早的一条。
    返回 {'YYYY-MM-DD HH:MM': value(保留2位小数)}
    """
    cursor = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    )
    if not cursor.fetchone():
        return {}

    # SQLite 特性：使用 MIN() 时，结果集中的裸列取 MIN 所在行的值
    sql = f"""
        SELECT substr(timestamp,1,16) AS mb, MIN(timestamp), value, quality
        FROM [{table}]
        WHERE timestamp >= ? AND timestamp < ?
        GROUP BY mb
        ORDER BY mb
    """
    result = {}
    for mb, _ts, val, quality in conn.execute(sql, (start_iso, end_iso)):
        if val is None or quality in ("Bad", "Error"):
            continue
        try:
            result[mb.replace("T", " ")] = round(float(val), 2)
        except (ValueError, TypeError):
            continue
    return result


# ── 主流程 ─────────────────────────────────────────

def generate_monthly_report(month_str: str, interval: int, outdir: Path, db_path: Path) -> str:
    start_dt, end_dt, month_str = parse_month(month_str)

    # 当月运行时，结束时间不超过当前时刻（未来还没有数据）
    now = datetime.now()
    now_trunc = now.replace(second=0, microsecond=0)
    effective_end = min(end_dt, now_trunc)

    if effective_end <= start_dt:
        print(f"[跳过] {month_str} 尚无数据（起始 {start_dt}）")
        return ""

    start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S")
    end_iso = effective_end.strftime("%Y-%m-%dT%H:%M:%S")

    nodes = REPORT_CONFIG["fixed_nodes"]
    short_names = [short_node(n) for n in nodes]

    print(f"月度报表生成 | 月份: {month_str} | 间隔: {interval}s | 节点: {len(nodes)}个")
    print(f"  时间范围: {start_iso} ~ {end_iso}")
    print(f"  数据源: {db_path}")

    # 1) 查询所有节点（按分钟分桶）
    t0 = time.time()
    conn = sqlite3.connect(str(db_path))

    # 0) 先探测该月是否真有数据
    #    否则对"过去但无采集"的月份（如 2026-01）会生成整月全空的空文件
    has_any = False
    for node in nodes:
        try:
            row = conn.execute(
                f"SELECT 1 FROM [{safe_table_name(node)}] "
                f"WHERE timestamp >= ? AND timestamp < ? LIMIT 1",
                (start_iso, end_iso),
            ).fetchone()
            if row:
                has_any = True
                break
        except sqlite3.Error:
            continue
    if not has_any:
        conn.close()
        print(f"[跳过] {month_str} 在历史库中无任何数据（未生成空文件）")
        return ""

    per_node = []
    try:
        for i, node in enumerate(nodes, start=1):
            per_node.append(query_node(conn, safe_table_name(node), start_iso, end_iso))
            if i % 10 == 0 or i == len(nodes):
                print(f"  已查询 {i}/{len(nodes)} 个节点...")
    finally:
        conn.close()
    print(f"  查询耗时: {time.time() - t0:.1f} 秒")

    # 2) 生成时间轴并写入 xlsx（流式写入，内存可控）
    t1 = time.time()
    outdir.mkdir(parents=True, exist_ok=True)
    output_file = outdir / f"opcua_monthly_{month_str}.xlsx"

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet("月数据")

    # 表头
    header_cells = []
    for name in ["时间"] + short_names:
        c = WriteOnlyCell(ws, value=name)
        c.font = Font(bold=True, color=COLOR_HEADER_FONT, size=11)
        c.fill = PatternFill("solid", fgColor=COLOR_HEADER_BG)
        header_cells.append(c)
    ws.append(header_cells)

    ws.freeze_panes = "A2"
    ws.column_dimensions["A"].width = 20
    for col_i in range(2, len(short_names) + 2):
        ws.column_dimensions[get_column_letter(col_i)].width = 22

    # 数据行
    row_count = 0
    for minute in gen_minutes(start_dt, effective_end, interval):
        key = minute.strftime("%Y-%m-%d %H:%M")
        row = [minute.strftime("%Y-%m-%d %H:%M:%S")]
        for values in per_node:
            row.append(values.get(key, ""))
        ws.append(row)
        row_count += 1

    wb.save(str(output_file))
    print(f"  写入耗时: {time.time() - t1:.1f} 秒")
    print(f"[OK] 月报表已生成: {output_file}")
    print(f"     数据行数: {row_count} | 列数: {len(short_names) + 1}")
    return str(output_file)


def main():
    parser = argparse.ArgumentParser(description="月度报表生成器（直读 SQLite，一次性生成整月）")
    parser.add_argument("--month", default=datetime.now().strftime("%Y-%m"),
                        help="月份，格式 YYYY-MM，默认当月")
    parser.add_argument("--interval", type=int, default=60,
                        help="行间隔（秒），默认 60（每 1 分钟一行）")
    parser.add_argument("--outdir", default=str(DEFAULT_OUTDIR), help="输出目录")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 历史库路径")
    args = parser.parse_args()

    db_path = Path(args.db).resolve()
    if not db_path.exists():
        print(f"[错误] SQLite 数据库不存在: {db_path}")
        sys.exit(1)

    generate_monthly_report(
        month_str=args.month,
        interval=args.interval,
        outdir=Path(args.outdir).resolve(),
        db_path=db_path,
    )


if __name__ == "__main__":
    main()
