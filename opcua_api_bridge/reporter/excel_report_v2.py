"""
Excel 报表生成器 V2（按月分文件 + 损坏自动重建）

相对 V1 的两处关键改进：
1. 按月分文件：opcua_report_2026-10.xlsx，单文件行数可控，
   避免"openpyxl 每次全量重写超大文件导致保存耗时超过调度间隔"而写坏文件。
2. 损坏兜底：打开失败（BadZipFile 等）时自动备份损坏文件并重建，
   不再出现静默中断数月无人发现的情况。
"""

import openpyxl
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


def _fmt_val(val) -> str:
    """数值保留两位小数，null/Bad 显示为空"""
    if val is None:
        return ""
    try:
        return str(round(float(val), 2))
    except (ValueError, TypeError):
        return ""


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


# ── 主入口 ────────────────────────────────────────

def generate_excel(
    nodes: list[str],
    values: list[dict],
    output_path: Optional[str] = None,
) -> str:
    """
    每分钟追加一行数据到 Excel。

    参数:
        nodes       - 节点 ID 列表（决定列头）
        values      - batch-read 返回的节点数据列表
        output_path - 输出文件路径

    返回:
        生成的文件绝对路径
    """
    if output_path is None:
        output_path = "opcua_report.xlsx"
    output_path = str(Path(output_path).resolve())

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    short_names = [_short_node(n) for n in nodes]

    # ── 追加模式：先尝试打开已有文件；打不开说明损坏，备份后重建 ──
    wb = None
    if Path(output_path).exists():
        try:
            wb = openpyxl.load_workbook(output_path)
        except Exception as e:
            # 典型 BadZipFile：上次保存中途被打断，文件是"半截 zip"
            logger.error(f"报表文件损坏无法打开: {type(e).__name__}: {e}")
            _backup_corrupted(Path(output_path))
            wb = None          # 置空 → 落到下面的新建模式重建

    if wb is not None:
        ws = wb.active
        next_row = ws.max_row + 1

        # ── 检测列头是否匹配当前节点列表，不匹配则补列头 ──
        existing_headers = [ws.cell(row=1, column=c).value for c in range(1, ws.max_column + 1)]
        expected_headers = ["时间"] + short_names
        if existing_headers != expected_headers:
            # 补齐缺失的列头（追加新列）
            for col_i, header in enumerate(expected_headers, start=1):
                if col_i > len(existing_headers) or existing_headers[col_i - 1] != header:
                    cell = ws.cell(row=1, column=col_i, value=header)
                    _header_style(cell)
                    ws.column_dimensions[get_column_letter(col_i)].width = 20
            logger.info(f"列头已更新: {len(existing_headers)} → {len(expected_headers)} 列")

        # A 列：时间
        ws.cell(row=next_row, column=1, value=timestamp)
        ws.cell(row=next_row, column=1).border = THIN_BORDER
        ws.cell(row=next_row, column=1).alignment = Alignment(horizontal="center")

        # B~F 列：各节点值
        value_lookup = {v.get("node_id", ""): v for v in values}
        for col_i, node_id in enumerate(nodes, start=2):
            node_data = value_lookup.get(node_id, {})
            raw_val = node_data.get("value")
            quality = node_data.get("quality", "")
            # Bad 质量或 None 值留空
            if quality in ("Bad", "Error") or raw_val is None:
                cell_val = ""
            else:
                cell_val = _fmt_val(raw_val)

            cell = ws.cell(row=next_row, column=col_i, value=cell_val)
            cell.border = THIN_BORDER
            cell.alignment = Alignment(horizontal="center")

            # 隔行着色
            if next_row % 2 == 0:
                ws.cell(row=next_row, column=1).fill = PatternFill("solid", fgColor=COLOR_ALT_ROW)
                cell.fill = PatternFill("solid", fgColor=COLOR_ALT_ROW)

        wb.save(output_path)
        logger.info(f"追加成功: {output_path} (第 {next_row - 1} 行)")
        return output_path

    # ── 新建模式 ──
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "实时数据"

    # 表头行
    headers = ["时间"] + short_names
    col_widths = [20] + [22] * len(short_names)
    for col_i, (header, width) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=1, column=col_i, value=header)
        _header_style(cell)
        ws.column_dimensions[get_column_letter(col_i)].width = width

    # 第一行数据
    ws.cell(row=2, column=1, value=timestamp)
    ws.cell(row=2, column=1).border = THIN_BORDER
    ws.cell(row=2, column=1).alignment = Alignment(horizontal="center")

    value_lookup = {v.get("node_id", ""): v for v in values}
    for col_i, node_id in enumerate(nodes, start=2):
        node_data = value_lookup.get(node_id, {})
        raw_val = node_data.get("value")
        quality = node_data.get("quality", "")
        if quality in ("Bad", "Error") or raw_val is None:
            cell_val = ""
        else:
            cell_val = _fmt_val(raw_val)

        cell = ws.cell(row=2, column=col_i, value=cell_val)
        cell.border = THIN_BORDER
        cell.alignment = Alignment(horizontal="center")

    # 冻结首行
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"

    wb.save(output_path)
    logger.info(f"报表已创建: {output_path}")
    print(f"[OK] 报表已创建: {output_path}")
    return output_path
