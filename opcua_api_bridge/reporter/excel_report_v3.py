"""
Excel 报表生成器 V3（整分钟分桶版）

相对 V2 的关键改动：
1. 时间列由调用方传入（整分钟标签，如 2026-10-09 15:40:00），
   不再用 datetime.now()（V2 记的是"写入时刻"，比数据真实时刻晚 0~11 秒）。
2. 支持批量追加 append_rows()：补历史缺口时一次 load/save 写完 N 行，
   避免逐行全量重写（V2 每分钟一次 load+save，文件越大越慢）。
3. 断连整行留空：值为 None 或 quality 为 Bad/Error 时写空字符串，
   不再拿旧值充数（V2 的 ORDER BY id DESC 无任何新鲜度判断）。

列结构与 V2 完全一致（时间 + 50 个节点位号），数值保留 2 位小数。
"""

import openpyxl
import os
import shutil
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from datetime import datetime
from pathlib import Path
from typing import Optional
import logging

logger = logging.getLogger(__name__)


# ── 按月分文件 ─────────────────────────────────────

def monthly_output_path(output_dir: Path, stem: str = "opcua_report") -> Path:
    """返回当月报表路径，如 opcua_report_2026-10.xlsx（跨月自动切新文件）"""
    return Path(output_dir) / f"{stem}_{datetime.now().strftime('%Y-%m')}.xlsx"


# ── 损坏文件兜底 ───────────────────────────────────

def _backup_corrupted(path: Path) -> str:
    """把损坏的 xlsx 移到 corrupted/ 子目录，返回备份路径（空串表示失败）"""
    corrupted_dir = path.parent / "corrupted"
    try:
        corrupted_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = corrupted_dir / f"{path.stem}-corrupted-{stamp}{path.suffix}"
    try:
        shutil.move(str(path), str(dst))
        logger.warning(f"报表文件损坏，已备份至: {dst}")
        return str(dst)
    except Exception as e:
        logger.error(f"备份损坏报表失败({e})，尝试直接删除以便重建")
        try:
            path.unlink()
            return "(已删除)"
        except Exception as e2:
            logger.error(f"删除损坏报表也失败: {e2}")
            return ""


# ── 辅助函数 ───────────────────────────────────────

def _short_node(node_id: str) -> str:
    """ns=1;s=FIT_05R301F01.PV -> FIT_05R301F01.PV"""
    if ";" in node_id:
        node_id = node_id.split(";", 1)[1]
    for prefix in ("s=", "i=", "g=", "b="):
        if node_id.startswith(prefix):
            node_id = node_id[len(prefix):]
            break
    return node_id


def _fmt_val(val):
    """
    数值保留两位小数，返回 float（数据格为纯数值，与月报表一致）。
    无法转换时返回 None（写入后为空单元格）。
    """
    if val is None:
        return None
    try:
        return round(float(val), 2)
    except (ValueError, TypeError):
        return None


def _cell_value(raw_val, quality: str = ""):
    """Bad 质量或 None 值留空（断连不拿旧值充数）"""
    if quality in ("Bad", "Error") or raw_val is None:
        return None
    return _fmt_val(raw_val)


# ── 样式常量 ───────────────────────────────────────

COLOR_HEADER_BG   = "1F4E79"
COLOR_HEADER_FONT = "FFFFFF"
COLOR_ALT_ROW     = "EBF3FB"

THIN_BORDER = Border(
    left=Side(style="thin"),
    right=Side(style="thin"),
    top=Side(style="thin"),
    bottom=Side(style="thin"),
)


def _header_style(cell):
    cell.font = Font(bold=True, color=COLOR_HEADER_FONT, size=11)
    cell.fill = PatternFill("solid", fgColor=COLOR_HEADER_BG)
    cell.alignment = Alignment(horizontal="center", vertical="center")
    cell.border = THIN_BORDER


# ── 读取现有报表的最后一行时间（补缺口用） ──────────

def get_last_row_time(output_path) -> Optional[datetime]:
    """
    返回报表最后一行的时间（datetime），文件不存在或无数据行则返回 None。
    只读取 A 列，用 read_only 模式避免全量加载大文件。
    """
    output_path = Path(output_path)
    if not output_path.exists():
        return None
    try:
        wb = openpyxl.load_workbook(output_path, read_only=True)
    except Exception as e:
        logger.warning(f"读取报表最后一行失败（视为无历史）: {type(e).__name__}: {e}")
        return None
    try:
        ws = wb.active
        last = None
        for row in ws.iter_rows(min_row=2, max_col=1, values_only=True):
            v = row[0]
            if v is None:
                continue
            if isinstance(v, datetime):
                last = v
            else:
                try:
                    last = datetime.strptime(str(v), "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
        return last
    finally:
        try:
            wb.close()
        except Exception:
            pass


# ── 列头读取 / 结构检测（供调度器判断是否需要重建） ──

def read_headers(path) -> list:
    """
    只读报表第一行的列头（read_only 模式，开销小）。
    文件不存在或无法打开时返回 []（调用方按"需重建"处理）。
    """
    p = Path(path)
    if not p.exists():
        return []
    try:
        wb = openpyxl.load_workbook(p, read_only=True)
        ws = wb.active
        hdr = list(next(ws.iter_rows(min_row=1, max_row=1, values_only=True)))
        wb.close()
        return hdr
    except Exception as e:
        logger.error(f"读取报表列头失败: {type(e).__name__}: {e}")
        return []


def expected_headers_of(nodes: list) -> list:
    """由节点 ID 列表算出期望列头（时间 + 节点短名）"""
    return ["时间"] + [_short_node(n) for n in nodes]


# ── 原子写入 ───────────────────────────────────────

def _cleanup_tmp(tmp: Path):
    try:
        if tmp.exists():
            tmp.unlink()
    except Exception:
        pass


def _atomic_save(wb, output_path: str) -> bool:
    """
    原子写入：先存到同目录临时文件，写完自检确认完整，再 os.replace 替换目标文件。

    为什么这么做：
    openpyxl 的 wb.save() 是原地重写目标文件，重写期间目标处于半截状态
    （本月报表 307 列 × 1.6 万行 × 15MB，实测重写的 5~15 秒内文件只有 2KB），
    此时用 Excel 打开会报"文件已损坏"。改成原子写后，目标文件在任何时刻
    要么是完整的旧版、要么是完整的新版，绝不存在中间状态。

    返回 True=替换成功 / False=失败（目标文件保持原样，数据下轮从 SQLite 自动补）
    """
    target = Path(output_path)
    tmp = target.with_name(target.stem + ".tmp" + target.suffix)

    try:
        wb.save(str(tmp))
    except Exception as e:
        logger.error(f"报表写入临时文件失败: {type(e).__name__}: {e}")
        _cleanup_tmp(tmp)
        return False

    # 写完先自检：确保临时文件确实是完整可解析的 xlsx，再动目标文件
    try:
        chk = openpyxl.load_workbook(str(tmp), read_only=True)
        chk.close()
    except Exception as e:
        logger.error(f"临时文件自检失败，放弃替换（目标文件未受影响）: {type(e).__name__}: {e}")
        _cleanup_tmp(tmp)
        return False

    try:
        os.replace(str(tmp), str(output_path))  # 同卷 → 瞬间原子替换
    except PermissionError:
        # Excel 正打开目标文件：保留完整旧版，本轮数据下轮从 SQLite 自动补
        logger.warning(
            f"目标报表被占用（Excel 打开中），本轮写入暂缓，关闭后自动补齐: {target.name}"
        )
        _cleanup_tmp(tmp)
        return False
    except Exception as e:
        logger.error(f"替换报表失败（目标文件未受影响）: {type(e).__name__}: {e}")
        _cleanup_tmp(tmp)
        return False

    return True


# ── 主入口 ────────────────────────────────────────

def append_rows(
    nodes: list[str],
    rows: list[tuple],
    output_path: Optional[str] = None,
) -> int:
    """
    批量追加多行到 Excel（一次 load/save）。

    参数:
        nodes       - 节点 ID 列表（决定列头）
        rows        - [(timestamp_str, {node_id: value_or_None}), ...]
                      时间戳格式 "YYYY-MM-DD HH:MM:SS"（整分钟标签）
        output_path - 输出文件路径

    返回:
        实际写入的行数
    """
    if output_path is None:
        output_path = "opcua_report.xlsx"
    output_path = str(Path(output_path).resolve())
    if not rows:
        return 0

    short_names = [_short_node(n) for n in nodes]
    expected_headers = ["时间"] + short_names

    # ── 追加模式：先尝试打开已有文件；打不开说明损坏，备份后重建 ──
    wb = None
    if Path(output_path).exists():
        try:
            wb = openpyxl.load_workbook(output_path)
        except Exception as e:
            logger.error(f"报表文件损坏无法打开: {type(e).__name__}: {e}")
            _backup_corrupted(Path(output_path))
            wb = None

    if wb is not None:
        ws = wb.active
        next_row = ws.max_row + 1

        # 列头不匹配则补齐
        # 注意：只比较 expected_headers 覆盖的前 N 列。
        # 历史文件可能残留已下线节点的多余列（内含历史数据，不能删），
        # 若用全等比较会永远不相等，导致每轮都重复重写列头。
        existing_headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
        if existing_headers[:len(expected_headers)] != expected_headers:
            for col_i, header in enumerate(expected_headers, start=1):
                if col_i > len(existing_headers) or existing_headers[col_i - 1] != header:
                    cell = ws.cell(row=1, column=col_i, value=header)
                    _header_style(cell)
                    ws.column_dimensions[get_column_letter(col_i)].width = 20
            logger.info(f"列头已更新: {len(existing_headers)} → {len(expected_headers)} 列")
    else:
        # ── 新建模式 ──
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "实时数据"
        col_widths = [20] + [22] * len(short_names)
        for col_i, (header, width) in enumerate(zip(expected_headers, col_widths), start=1):
            cell = ws.cell(row=1, column=col_i, value=header)
            _header_style(cell)
            ws.column_dimensions[get_column_letter(col_i)].width = width
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(len(expected_headers))}1"
        next_row = 2

    # ── 逐行写入 ──
    for ts_str, value_map in rows:
        # A 列：时间（整分钟标签）
        c = ws.cell(row=next_row, column=1, value=ts_str)
        c.border = THIN_BORDER
        c.alignment = Alignment(horizontal="center")

        # B~ 列：各节点值
        for col_i, node_id in enumerate(nodes, start=2):
            raw_val = value_map.get(node_id)
            cell_val = _cell_value(raw_val)

            cell = ws.cell(row=next_row, column=col_i, value=cell_val)
            cell.border = THIN_BORDER
            cell.alignment = Alignment(horizontal="center")

            # 隔行着色
            if next_row % 2 == 0:
                ws.cell(row=next_row, column=1).fill = PatternFill("solid", fgColor=COLOR_ALT_ROW)
                cell.fill = PatternFill("solid", fgColor=COLOR_ALT_ROW)

        next_row += 1

    if not _atomic_save(wb, output_path):
        # 写入失败（目标被 Excel 占用等）：目标文件保持原样，
        # 数据仍在 SQLite 里，下一轮会从上次写入的分钟自动补齐，不会丢。
        return 0

    written = len(rows)
    logger.info(f"追加 {written} 行: {output_path} (末行 {rows[-1][0]})")
    return written


def generate_excel(
    nodes: list[str],
    values: list[dict],
    output_path: Optional[str] = None,
    row_timestamp: Optional[str] = None,
) -> str:
    """
    追加一行数据到 Excel（单行包装，兼容 V2 调用方式）。

    参数:
        nodes         - 节点 ID 列表
        values        - [{"node_id":..., "value":..., "quality":...}, ...]
        output_path   - 输出文件路径
        row_timestamp - 时间列内容（整分钟标签）。
                        为 None 时回落到 datetime.now()（不推荐，仅兼容用）
    """
    if row_timestamp is None:
        row_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    value_map = {}
    for v in values:
        node_id = v.get("node_id", "")
        quality = v.get("quality", "")
        raw_val = v.get("value")
        value_map[node_id] = None if quality in ("Bad", "Error") else raw_val

    append_rows(nodes, [(row_timestamp, value_map)], output_path)
    return str(Path(output_path).resolve())
