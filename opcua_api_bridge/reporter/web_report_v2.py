# -*- coding: utf-8 -*-
"""
看板「报表导出」后端引擎（V1.6 / dashboard_v3）
==================================================
替代 生成月报表.bat 的交互式导出，供 FastAPI 后台任务调用。

设计要点
--------
1) 取值口径与 生成月报表.bat（monthly_report_v2.py 分组版）**严格一致**：
   - query_node() 的 SQL 与 reporter/monthly_report.py **逐字相同**
     （V2 分组版直接复用 V1 的该函数，SQL 不在 V2 文件里）；
     按「分钟」分桶 substr(timestamp,1,16)，每桶取 MIN(timestamp) 那一行的值；
   - 过滤 val is None / quality in (Bad, Error)，round 2 位小数；
   - 时间轴从区间起点按 interval 秒步进，每行只取落在刻度那一分钟的桶值
     （即「抽稀」而非区间聚合），因此新旧报表逐格可比对。
2) 内存可控：不缓存 43,200×309 个 Python 字典条目，而是把每个点位的结果
   转成按时间轴索引的 array('d')，缺失用 NaN 占位，峰值约 100 MB。
3) 独立只读连接 file:...?mode=ro，由调用方放进线程池执行，
   不触碰采集进程的写入连接，也不占用 uvicorn 事件循环。
4) openpyxl write_only 流式写，表头带单位、数据格只放纯数值。
5) sheet 清单由 build_sheet_specs() 从 config/nodes.py 动态生成，每次导出重新读盘：
   - 工段分组型：在「点位清单.xlsx」加一个 sheet 并在看板前端「点位同步」导入即自动出现；
     点位增减、单位变化、分组增删同样自动同步，无需改代码、无需重启报表侧。
   - 全新类型（如统计汇总）：新增 builder 注册到 BUILDERS，再在
     build_sheet_specs() 的 return 前 append 一个 SheetSpec；
     主流程、取数逻辑、前端都不用改。

用法（同步阻塞，需在线程/进程池中调用）
----------------------------------------
    path = generate(
        year=2026, month=10, day=None, interval_minutes=60,
        on_progress=lambda pct, msg: print(pct, msg),
    )
"""
from __future__ import annotations

import calendar
import importlib.util
import math
import os
import sqlite3
import time
from array import array
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import openpyxl
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "history.db"
DEFAULT_OUTDIR = ROOT / "reporter" / "output" / "web"

COLOR_HEADER_BG = "1F4E79"
COLOR_HEADER_FONT = "FFFFFF"
NAN = float("nan")

# 单点位行数护栏（2026-12-07 用户定版）：每列 ≤30 万行，与历史查询
# QUERY_MAX_BUCKETS_PER_SERIES=30 万对齐；总单元格数不再设限（用户明确要求去掉）。
# 整月 1min = 44640 行，远低于此护栏；该值同时保证低于 Excel 单 sheet 104 万行上限。
MAX_ROWS_PER_SERIES = 300_000


# --------------------------------------------------------------------------- #
# 与 monthly_report.py 完全一致的工具函数
# --------------------------------------------------------------------------- #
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
    """与 src/storage 的 _safe_table_name、monthly_report.py 保持一致"""
    safe = node_id.replace("=", "_eq_").replace(";", "_sc_").replace(".", "_dot_")
    return f"h_{safe}"


def query_node(conn, table: str, start_iso: str, end_iso: str) -> Dict[str, float]:
    """
    查询单个节点：按分钟分桶，每桶取该分钟内最早的一条有效值。
    返回 {'YYYY-MM-DD HH:MM': value(2位小数)}。

    ⚠️ 口径与 reporter/monthly_report.py:query_node 逐字对齐，改动前请先对照，
       否则看板报表与 bat 历史报表数值会对不上。
    """
    cursor = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    )
    if not cursor.fetchone():
        return {}

    sql = f"""
        SELECT substr(timestamp,1,16) AS mb, MIN(timestamp), value, quality
        FROM [{table}]
        WHERE timestamp >= ? AND timestamp < ?
        GROUP BY mb
        ORDER BY mb
    """
    result: Dict[str, float] = {}
    for mb, _ts, val, quality in conn.execute(sql, (start_iso, end_iso)):
        if val is None or quality in ("Bad", "Error"):
            continue
        try:
            result[mb.replace("T", " ")] = round(float(val), 2)
        except (ValueError, TypeError):
            continue
    return result


# --------------------------------------------------------------------------- #
# 参数解析与校验
# --------------------------------------------------------------------------- #
@dataclass
class ReportParams:
    year: int
    month: int
    day: Optional[int]
    interval_minutes: int
    interval_seconds: int
    start: datetime
    end: datetime                 # 已截断到当前时刻的有效结束
    label: str                    # 2026-10 或 2026-10-05
    axis: List[Tuple[str, str]]   # [(桶键 'YYYY-MM-DD HH:MM', 显示 'YYYY-MM-DD HH:MM:SS')]
    rows: int


def resolve_params(year: int, month: int, day: Optional[int],
                   interval_minutes: int, now: Optional[datetime] = None) -> ReportParams:
    """校验年月(必填)/日(可选)/间隔(1-120min)，并返回对齐后的时间轴。

    时间一律用本地时间、无时区的 ISO 字符串（与库内 timestamp 一致），
    调用方不要转 UTC，也不要在字符串尾部加 Z，否则会差 8 小时。
    """
    now = now or datetime.now()

    if not isinstance(year, int) or not (2000 <= year <= now.year):
        raise ValueError(f"年份无效：{year}（应在 2000~{now.year} 之间）")
    if not isinstance(month, int) or not (1 <= month <= 12):
        raise ValueError("月份无效：应在 1~12 之间")
    if (year, month) > (now.year, now.month):
        raise ValueError(f"所选月份 {year}-{month:02d} 晚于当前月份，尚无数据")

    days_in_month = calendar.monthrange(year, month)[1]
    if day is not None:
        if not isinstance(day, int) or not (1 <= day <= days_in_month):
            raise ValueError(f"日期无效：{year}-{month:02d} 只有 {days_in_month} 天")

    if not isinstance(interval_minutes, int) or not (1 <= interval_minutes <= 120):
        raise ValueError("数据时间间隔无效：只允许输入 1~120 分钟的整数")

    if day:
        start = datetime(year, month, day)
        end = start + timedelta(days=1)
        label = f"{year:04d}-{month:02d}-{day:02d}"
    else:
        start = datetime(year, month, 1)
        end = (datetime(year + 1, 1, 1) if month == 12
               else datetime(year, month + 1, 1))
        label = f"{year:04d}-{month:02d}"

    # 与 monthly_report.py 一致：当月/当日不导出未来的空行
    effective_end = min(end, now.replace(second=0, microsecond=0))
    if effective_end <= start:
        raise ValueError(f"{label} 尚无数据（可选范围截止到当前时刻 {now:%Y-%m-%d %H:%M}）")

    interval_seconds = interval_minutes * 60
    axis: List[Tuple[str, str]] = []
    cur = start.replace(second=0, microsecond=0)
    step = timedelta(seconds=interval_seconds)
    while cur < effective_end:
        axis.append((cur.strftime("%Y-%m-%d %H:%M"),
                     cur.strftime("%Y-%m-%d %H:%M:%S")))
        cur += step

    return ReportParams(
        year=year, month=month, day=day,
        interval_minutes=interval_minutes, interval_seconds=interval_seconds,
        start=start, end=effective_end, label=label,
        axis=axis, rows=len(axis),
    )


# --------------------------------------------------------------------------- #
# Sheet 数据结构（sheet 清单由下方 build_sheet_specs() 动态生成）
# --------------------------------------------------------------------------- #
@dataclass
class Column:
    short: str        # 点位短名，用作列名
    node_id: str      # 完整 ns 引用，用于推导表名
    unit: str         # 表头单位（数据格不含单位）


@dataclass
class SheetSpec:
    name: str
    columns: List[Column]
    builder: str = "timeseries"


def _load_nodes_module():
    """从 config/nodes.py 独立加载，避免污染 sys.path / 与 config 包冲突。

    每次生成时重新加载：点位清单 Excel 变更后通过前端「点位同步」即可生效，
    无需重启服务。
    """
    path = ROOT / "config" / "nodes.py"
    spec = importlib.util.spec_from_file_location("opcua_nodes_for_web_report", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载位点配置: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_column(N, short: str, is_err: bool = False) -> Column:
    """建列：语义由调用方从 GROUPS 的 pv/err 结构直接传入，不靠点位后缀推断。

    换厂时故障信号可能叫 .ALM/.FAIL/任意写法，endswith('.ERR') 会静默错判表头单位。
    NS 从生成的 nodes.py 读取（换厂 ns 号可能变），旧版 nodes.py 用兜底值兼容。
    """
    unit = "0/1" if is_err else (N.unit_of(short) or "")
    ns = getattr(N, "NS", "ns=1;s=")
    return Column(short=short, node_id=ns + short, unit=unit)


def build_sheet_specs() -> List[SheetSpec]:
    """按 ACTIVE_GROUPS 动态生成 sheet（数量与名字跟随 config/nodes.py）。

    每次导出都通过 _load_nodes_module() 从磁盘重新加载点位清单，
    因此点位/单位/分组变更后通过前端「点位同步」即生效，无需重启报表侧服务。
    只导出当前真正订阅的点位（active_nodes()），PV 后紧跟其配对 ERR；
    订阅清单里但不在分组结构中的（如 EXTRA_KEEP）归入「其他」sheet，
    保证「所有订阅点位」不漏项。
    """
    N = _load_nodes_module()
    subscribed = {short_node(n) for n in N.active_nodes()}
    specs: List[SheetSpec] = []
    used = set()

    for gname in N.active_groups():
        d = N.GROUPS[gname]
        cols: List[Column] = []
        for pv in d.get("pv", []):
            if pv in subscribed:
                cols.append(_make_column(N, pv, is_err=False))
                used.add(pv)
            err = d.get("err", {}).get(pv)
            if err and err in subscribed:
                cols.append(_make_column(N, err, is_err=True))
                used.add(err)
        if cols:
            specs.append(SheetSpec(name=gname[:31], columns=cols))

    leftover = [s for s in N.all_nodes() if s in subscribed and s not in used]
    if leftover:
        # 额外保留点（EXTRA_KEEP 等）不在 GROUPS 结构里，用生成物的 is_err() 查集合
        is_err_fn = getattr(N, "is_err", lambda s: False)
        specs.append(SheetSpec(name="其他", columns=[
            _make_column(N, s, is_err=bool(is_err_fn(s))) for s in leftover]))

    if not specs:
        raise RuntimeError("订阅点位清单为空，无法生成报表")
    return specs


# --------------------------------------------------------------------------- #
# 生成上下文与 builder
# --------------------------------------------------------------------------- #
@dataclass
class ReportContext:
    params: ReportParams
    specs: List[SheetSpec]
    columns: Dict[str, Column]              # short -> Column（全量）
    col_data: Dict[str, array]              # short -> 按 axis 索引的 float 数组
    conn: sqlite3.Connection
    on_progress: Callable[[int, str], None]
    # ERR 剔值（2026-12-07 需求3）：pv_short -> 故障分钟集合（'YYYY-MM-DD HH:MM'）。
    # 口径与主面板导出一致：ERR=1 期间聚合值不可信 → 单元格留空，行保留不删。
    err_fault_minutes: Optional[Dict[str, set]] = None


BUILDERS: Dict[str, Callable] = {}


def _header_cell(ws, value: str) -> WriteOnlyCell:
    c = WriteOnlyCell(ws, value=_safe_text(value))
    c.font = Font(bold=True, color=COLOR_HEADER_FONT, size=11)
    c.fill = PatternFill("solid", fgColor=COLOR_HEADER_BG)
    return c


def _safe_text(v):
    """公式注入防护（CSV Injection）：openpyxl 把 '=' 开头的字符串识别为公式，
    Excel 打开时会被执行。文本单元格若以 =+-@ 或制表符开头，前置单引号强制文本化。
    数值类型不受影响。"""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t"):
        return "'" + v
    return v


def _safe_row(row):
    """整行公式注入防护：ws.append 前统一过 _safe_text。"""
    return [_safe_text(v) for v in row]


def build_timeseries(wb, spec: SheetSpec, ctx: ReportContext):
    """标准时序 sheet：第一列时间，其余每列一个点位，行按 interval 抽稀。"""
    ws = wb.create_sheet(spec.name[:31])       # Excel sheet 名上限 31 字符
    cells = [_header_cell(ws, "时间")]
    for col in spec.columns:
        # 表头备注单位，数据格只放纯数值
        title = f"{col.short} ({col.unit})" if col.unit else col.short
        cells.append(_header_cell(ws, title))
    ws.append(_safe_row(cells))
    ws.freeze_panes = "A2"
    ws.column_dimensions["A"].width = 20
    for i in range(2, len(spec.columns) + 2):
        ws.column_dimensions[get_column_letter(i)].width = 22

    arrays = [ctx.col_data[c.short] for c in spec.columns]
    efm = ctx.err_fault_minutes or {}
    step_min = ctx.params.interval_minutes
    for row_i, (key, label) in enumerate(ctx.params.axis):
        row = [label]
        # 该桶覆盖的分钟集合（key='YYYY-MM-DD HH:MM' 为桶起点），懒生成
        row_fault = None
        base_dt = None
        try:
            base_dt = datetime.strptime(key, "%Y-%m-%d %H:%M")
        except ValueError:
            pass
        for c in spec.columns:
            v = arrays[spec.columns.index(c)][row_i]
            bad = False
            if efm and c.short in efm and base_dt is not None:
                if row_fault is None:
                    row_fault = {(base_dt + timedelta(minutes=m)).strftime("%Y-%m-%d %H:%M")
                                 for m in range(step_min)}
                bad = bool(row_fault & efm[c.short])
            # ERR=1 覆盖的桶 → 值空白（行保留不删，2026-12-07 需求3）
            row.append("" if (math.isnan(v) or bad) else v)
        ws.append(_safe_row(row))


BUILDERS["timeseries"] = build_timeseries
# 以后新增「非工段分组」sheet 的正确做法（工段分组型直接改 Excel，不用动代码）：
#   1) 写生成器并注册：
#        def build_summary(wb, spec, ctx): ...
#        BUILDERS["summary"] = build_summary
#   2) 在 build_sheet_specs() 的 return 前追加：
#        specs.append(SheetSpec(name="统计汇总", columns=[], builder="summary"))
# 注意：本模块没有全局 SHEET_SPECS 变量，specs 是 build_sheet_specs() 的局部返回值。


# --------------------------------------------------------------------------- #
# 主流程（同步阻塞，由调用方放进线程池）
# --------------------------------------------------------------------------- #
def _noop_progress(_pct: int, _msg: str) -> None:
    pass


def _has_any_data(conn, columns: Dict[str, Column], start_iso: str, end_iso: str) -> bool:
    """与 bat 一致：区间内一条数据都没有就不生成空文件。"""
    for col in columns.values():
        try:
            row = conn.execute(
                f"SELECT 1 FROM [{safe_table_name(col.node_id)}] "
                f"WHERE timestamp >= ? AND timestamp < ? LIMIT 1",
                (start_iso, end_iso),
            ).fetchone()
            if row:
                return True
        except sqlite3.Error:
            continue
    return False


def generate(year: int, month: int, day: Optional[int], interval_minutes: int,
             db_path: Path = DEFAULT_DB, outdir: Path = DEFAULT_OUTDIR,
             on_progress: Optional[Callable[[int, str], None]] = None) -> Path:
    """生成报表并返回 xlsx 路径。异常直接抛出，由 API 层转成任务失败状态。"""
    progress = on_progress or _noop_progress
    params = resolve_params(year, month, day, interval_minutes)
    specs = build_sheet_specs()

    all_columns: Dict[str, Column] = {}
    for spec in specs:
        for col in spec.columns:
            all_columns[col.short] = col
    total_cols = len(all_columns)
    # 单点位行数护栏（2026-12-07 用户定版）：每列 ≤30 万行（与历史查询
    # QUERY_MAX_BUCKETS_PER_SERIES=30万 对齐），同时保证低于 Excel 单 sheet
    # 104 万行上限。总单元格数不设限（用户明确要求去掉总量限制），
    # 生成耗时/文件大小由用户自选参数决定，报表在后台线程执行不阻塞 API。
    if params.rows > MAX_ROWS_PER_SERIES:
        raise ValueError(
            f"单点位行数超限（{params.rows:,} > {MAX_ROWS_PER_SERIES:,}），"
            f"请增大时间间隔或改为按日导出"
        )

    db_path = Path(db_path)
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite 历史库不存在: {db_path}")

    progress(1, f"准备数据：{params.label}，间隔 {interval_minutes} 分钟")
    start_iso = params.start.strftime("%Y-%m-%dT%H:%M:%S")
    end_iso = params.end.strftime("%Y-%m-%dT%H:%M:%S")
    t0 = time.time()

    # 独立只读连接：WAL 下不阻塞采集写入，也不复用服务的写入连接
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")   # 双保险：报表只读，绝不写入历史库
        if not _has_any_data(conn, all_columns, start_iso, end_iso):
            raise ValueError(f"{params.label} 在历史库中无任何数据，未生成空报表")

        idx_of_key = {key: i for i, (key, _label) in enumerate(params.axis)}
        col_data: Dict[str, array] = {}
        for i, (short, col) in enumerate(all_columns.items(), start=1):
            raw = query_node(conn, safe_table_name(col.node_id), start_iso, end_iso)
            # 转成按时间轴索引的定长数组，随即释放原始 dict
            arr = array("d", [NAN]) * params.rows
            for key, value in raw.items():
                pos = idx_of_key.get(key)
                if pos is not None:
                    arr[pos] = value
            col_data[short] = arr
            if i % 10 == 0 or i == total_cols:
                progress(1 + int(69 * i / total_cols),
                         f"读取点位数据 {i}/{total_cols}")

        # ERR 剔值映射（2026-12-07 需求3）：pv_short -> 故障分钟集合。
        # 从 GROUPS 的 pv/err 配对找 PV 对应 ERR 点，按分钟桶读 ERR 值；
        # 前向填充：断链期间 ERR 点无数据，沿用最后一次已知值（故障状态跨断链保持）。
        try:
            N2 = _load_nodes_module()
            ns_prefix = getattr(N2, "NS", "ns=1;s=")
            pv_err_map: Dict[str, str] = {}
            for gname in N2.active_groups():
                gd = N2.GROUPS.get(gname, {})
                for pv, err in (gd.get("err", {}) or {}).items():
                    if pv in all_columns and err:
                        pv_err_map[pv] = err
            err_fault_minutes: Dict[str, set] = {}
            start_mb_dt = params.start.replace(second=0, microsecond=0)
            end_mb_dt = (params.end - timedelta(minutes=1)).replace(second=0, microsecond=0)
            for ei, (pv, err) in enumerate(pv_err_map.items(), start=1):
                raw_err = query_node(conn, safe_table_name(ns_prefix + err), start_iso, end_iso)
                if raw_err:
                    keys = sorted(raw_err.keys())
                    fault: set = set()
                    last_bad = False
                    ki, n_keys = 0, len(keys)
                    cur_dt = start_mb_dt
                    while cur_dt <= end_mb_dt:
                        mb = cur_dt.strftime("%Y-%m-%d %H:%M")
                        if ki < n_keys and keys[ki] == mb:
                            try:
                                last_bad = float(raw_err[mb]) != 0
                            except (TypeError, ValueError):
                                pass
                            ki += 1
                        if last_bad:
                            fault.add(mb)
                        cur_dt += timedelta(minutes=1)
                    if fault:
                        err_fault_minutes[pv] = fault
                if ei % 10 == 0 or ei == len(pv_err_map):
                    progress(70, f"读取 ERR 故障区间 {ei}/{len(pv_err_map)}")
        except Exception as exc:
            # ERR 剔值失败不阻塞报表生成，只是不剔值
            progress(70, f"ERR 区间读取失败，跳过剔值: {exc}")
            err_fault_minutes = {}

        ctx = ReportContext(
            params=params, specs=specs, columns=all_columns,
            col_data=col_data, conn=conn, on_progress=progress,
            err_fault_minutes=err_fault_minutes,
        )

        outdir = Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"opcua_report_{params.label}_{interval_minutes}min_{stamp}.xlsx"
        output_file = outdir / filename

        wb = openpyxl.Workbook(write_only=True)
        for si, spec in enumerate(specs, start=1):
            builder = BUILDERS.get(spec.builder)
            if builder is None:
                raise RuntimeError(f"未注册的 sheet 生成器: {spec.builder}")
            builder(wb, spec, ctx)
            progress(70 + int(29 * si / len(specs)),
                     f"写入工作表 {si}/{len(specs)}：{spec.name}")

        wb.save(str(output_file))
        progress(100, "生成完成")
        return output_file
    finally:
        conn.close()
