# -*- coding: utf-8 -*-
"""从「电机测点表.xlsx」重建 config/motors.json（表格驱动，表格即真相源）。

规则（用户 2026-11-17 确认）：
  - 一行一台电机；第一列是电机名（唯一）
  - 表头决定语义，顺序可任意增删/调整；脚本按表头文字识别，不按固定列号
  - 测点单元格填 OPC 位号（可带 ns=1;s= 前缀，自动剥离）；留空 = 该电机没有该测点
  - 表格里没有的电机 -> 从 motors.json 删除；表格新增的电机/测点 -> 补入
  - 表头“转速”/“转速（搅拌）”（ZZT_*）实际是搅拌转速，不是电机轴转速；导入后展示名统一为“搅拌转速”
  - 覆盖前自动备份旧 motors.json 到 config/history/

用法：
    python scripts/import_motor_table.py                 # 导入并写盘
    python scripts/import_motor_table.py --dry-run       # 只打印 diff，不写任何文件
    python scripts/import_motor_table.py --table 路径    # 指定表格
    python scripts/import_motor_table.py --check-points  # 检查表格里是否有未登记到点位清单的新位号（只读，不改文件）

注意：新增测点必须先在 config/点位清单.xlsx 登记并完成前端点位同步，SQLite 才有
历史数据，电机周报才能显示数值。--check-points 只检查并提醒，绝不修改点位清单；
脚本不会自动写入位号，需用户自行登记后再去看板点一次「点位同步」。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_TABLE = PROJECT_DIR / "config" / "电机测点表.xlsx"
DEFAULT_OUT = PROJECT_DIR / "config" / "motors.json"
RULES_PATH = PROJECT_DIR / "config" / "naming_rules.json"
POINTS_XLSX = PROJECT_DIR / "config" / "点位清单.xlsx"
HISTORY_DIR = PROJECT_DIR / "config" / "history"

# 测点中文名 -> (code, 默认单位, 前缀提示)
KIND_MAP: Dict[str, Tuple[str, str, List[str]]] = {
    "转速": ("speed", "r/min", ["ZZT", "SI", "ST"]),
    "电流": ("current", "A", ["IIAS", "AI", "IT"]),
    "频率": ("frequency", "Hz", ["FREQ", "HZ", "FQI"]),
    "振动": ("vibration", "mm/s", ["VT", "VIT", "VBT"]),
    "温度": ("temperature", "℃", ["TIT", "TI", "TIC", "TRC"]),
    # 运行信号：0=停 1=启，用于电机启停次数统计；无单位（开关量）
    "运行信号": ("run", "", ["YL"]),
}
# 表头识别仍保留“转速”，兼容旧表；展示名按现场语义修正：ZZT_* 是搅拌转速，不是电机轴转速。
DISPLAY_LABELS: Dict[str, str] = {"speed": "搅拌转速", "run": "运行信号"}
# 反查：code -> (展示名, 单位)
CODE_TO_LABEL = {v[0]: (DISPLAY_LABELS.get(v[0], k), v[1]) for k, v in KIND_MAP.items()}

# 铭牌列关键词 -> 标准字段名
NAMEPLATE_KEYS: List[Tuple[str, str]] = [
    ("额定电流", "rated_current_a"),
    ("额定转速", "rated_speed_rpm"),
    ("极数", "pole_count"),
    ("额定频率", "rated_frequency_hz"),
    ("额定功率", "rated_kw"),
    ("额定电压", "rated_voltage_v"),
]
MOTOR_COL_KEYS = ["电机", "名称", "电机名称", "电机编号", "设备名称"]


def _norm_header(value: Any) -> str:
    return "".join(str(value or "").split()).strip()


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _short_name(node_id: str) -> str:
    if ";s=" in node_id:
        return node_id.split(";s=", 1)[1]
    if "s=" in node_id:
        return node_id.rsplit("s=", 1)[1]
    return node_id


def _full_node_id(value: str, ns_prefix: str) -> str:
    """位号短名 -> 完整 node_id；已带 ns= 的保持不变。"""
    text = _cell_text(value)
    if not text:
        return ""
    if "s=" in text and ";" in text:
        return text
    return f"{ns_prefix}{text}" if ns_prefix else text


def _load_rules() -> Dict[str, Any]:
    if not RULES_PATH.exists():
        return {}
    try:
        with RULES_PATH.open(encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _guess_kind_by_prefix(node_id: str, rules: Dict[str, Any]) -> Optional[str]:
    """按位号前缀推断测点类型（用于表头是「仪表位号N」这类通用列名时）。"""
    short = _short_name(node_id)
    head = short.split("_", 1)[0].upper() if "_" in short else "".join(
        c for c in short if c.isalpha()).upper()
    instrument_types = rules.get("instrument_types") or {}
    for label, codes in instrument_types.items():
        if label.startswith("_") or not isinstance(codes, list):
            continue
        for code in codes:
            if head == str(code).upper():
                # 中文标签命中 KIND_MAP 的直接返回 code
                entry = KIND_MAP.get(label)
                if entry:
                    return entry[0]
                # 流量 FI/FIT 与频率 FQI 冲突时按具体 code 判定
                for name, (code_name, _, hints) in KIND_MAP.items():
                    if head in {h.upper() for h in hints}:
                        return code_name
                return None
    # 规则没登记时再用内置提示兜底
    for _, (code_name, _, hints) in KIND_MAP.items():
        if head in {h.upper() for h in hints}:
            return code_name
    return None


def _classify_columns(header: List[str], sample_rows: List[List[Any]],
                      rules: Dict[str, Any]) -> Dict[str, Any]:
    """按表头文字分类：电机列 / 铭牌列 / 测点列。返回列索引映射。"""
    result: Dict[str, Any] = {"motor_col": None, "nameplate": {}, "points": {}, "unknown": []}
    ns_prefix = str(rules.get("ns") or "ns=1;s=")

    for idx, raw in enumerate(header):
        h = _norm_header(raw)
        if not h:
            continue

        # 1) 电机名列
        if result["motor_col"] is None and any(k in h for k in MOTOR_COL_KEYS):
            result["motor_col"] = idx
            continue

        # 2) 铭牌列
        matched_nameplate = None
        for key, field in NAMEPLATE_KEYS:
            if key in h:
                matched_nameplate = field
                break
        if matched_nameplate:
            result["nameplate"][matched_nameplate] = idx
            continue

        # 3) 测点列：中文名直接命中
        matched_kind = None
        for label, (code, _, _) in KIND_MAP.items():
            if label in h:
                matched_kind = code
                break

        # 4) 通用「仪表位号N」等列名 -> 按该列首个非空位号前缀推断
        if matched_kind is None and ("位号" in h or "仪表" in h or h.upper().startswith("PV")):
            for row in sample_rows:
                if idx < len(row):
                    guess = _guess_kind_by_prefix(_cell_text(row[idx]), rules)
                    if guess:
                        matched_kind = guess
                        break

        if matched_kind:
            # 同名列重复时保留第一列并告警
            if matched_kind in result["points"]:
                print(f"[WARN] 表头第 {idx + 1} 列与第 {result['points'][matched_kind] + 1} 列"
                      f"识别为同类测点，只取前者（{matched_kind}）")
            else:
                result["points"][matched_kind] = idx
            continue

        result["unknown"].append((idx, str(raw)))

    if result["motor_col"] is None:
        # 没找到电机列则默认第一列
        result["motor_col"] = 0 if header else None
    return result


def _to_number(value: Any, field: str, default: Optional[float] = None) -> Optional[float]:
    text = _cell_text(value)
    if not text:
        return default
    # 去单位后缀，如 "22.3A" / "1480rpm" / "50Hz"
    cleaned = "".join(c for c in text if c.isdigit() or c in ".-")
    if not cleaned:
        return default
    try:
        num = float(cleaned)
    except ValueError:
        if default is not None:
            return default
        raise ValueError(f"{field} 不是数字：{text!r}")
    return int(num) if num.is_integer() and field == "pole_count" else num


def read_table(table_path: Path, rules: Dict[str, Any]) -> Dict[str, Any]:
    """读 Excel -> {schema_version, node, defaults, kinds, motors, _sample_rows}"""
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise RuntimeError("缺少 openpyxl，请先安装：pip install openpyxl")

    if not table_path.exists():
        raise FileNotFoundError(f"找不到电机测点表：{table_path}")

    wb = load_workbook(table_path, read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    wb.close()
    if not rows:
        raise ValueError("电机测点表是空的")

    header = [_cell_text(x) for x in rows[0]]
    body = [r for r in rows[1:] if any(_cell_text(x) for x in r)]
    cols = _classify_columns(header, body, rules)
    if cols["motor_col"] is None:
        raise ValueError("无法定位电机名列")

    for idx, raw in cols["unknown"]:
        print(f"[WARN] 第 {idx + 1} 列『{raw}』未识别为任何字段，已忽略；"
              f"如需识别请在脚本 KIND_MAP/NAMEPLATE_KEYS 或命名规则里登记")

    ns_prefix = str(rules.get("ns") or "ns=1;s=")
    kinds_cfg: Dict[str, Any] = {}
    for label, (code, unit, _) in KIND_MAP.items():
        display, _unit = CODE_TO_LABEL[code]
        kinds_cfg[label] = {"code": code, "unit": unit, "label": display}

    motors: List[Dict[str, Any]] = []
    seen = set()
    defaults_current: List[float] = []
    for row in body:
        motor_name = _cell_text(row[cols["motor_col"]]) if cols["motor_col"] < len(row) else ""
        if not motor_name:
            continue
        if motor_name in seen:
            raise ValueError(f"电机名重复：{motor_name}")
        seen.add(motor_name)

        item: Dict[str, Any] = {"id": motor_name, "label": motor_name, "group": "电机"}
        for field, idx in cols["nameplate"].items():
            value = _to_number(row[idx] if idx < len(row) else None, field, None)
            if value is not None:
                item[field] = value

        points: Dict[str, Any] = {}
        for code, idx in cols["points"].items():
            node_id = _full_node_id(row[idx] if idx < len(row) else None, ns_prefix)
            if not node_id:
                continue  # 空单元格 = 没有该测点
            short = _short_name(node_id)
            label, unit = CODE_TO_LABEL[code]
            points[code] = {"label": label, "node_id": node_id, "short_name": short, "unit": unit}

        # 兼容字段：电流点优先；无电流点时取第一个可用测点，避免下游空指针
        primary = points.get("current") or (next(iter(points.values())) if points else None)
        if primary:
            item["node_id"] = primary["node_id"]
            item["short_name"] = primary["short_name"]
            pv_short = primary["short_name"]
            err_suffix = ".ERR"
            pv_suffix = ".PV"
            item["err_short_name"] = (
                pv_short[:-len(pv_suffix)] if pv_short.endswith(pv_suffix) else pv_short
            ) + err_suffix
        speed = points.get("speed")
        item["speed_short_name"] = speed["short_name"] if speed else ""
        run_sig = points.get("run")
        item["run_short_name"] = run_sig["short_name"] if run_sig else ""
        item["points"] = points
        item["has_current"] = "current" in points

        cur = _to_number(item.get("rated_current_a"), "rated_current_a", None)
        if cur:
            defaults_current.append(cur)
        motors.append(item)

    if not motors:
        raise ValueError("电机测点表里没有任何电机数据行")

    # defaults：沿用旧文件的停机阈值等；额定电流取表格里第一台的值
    old_defaults: Dict[str, Any] = {}
    if DEFAULT_OUT.exists():
        try:
            with DEFAULT_OUT.open(encoding="utf-8") as f:
                old_defaults = (json.load(f).get("defaults") or {})
        except (OSError, ValueError):
            pass
    defaults = dict(old_defaults)
    if defaults_current:
        defaults["rated_current_a"] = defaults_current[0]
    defaults.setdefault("stopped_threshold_a", 1.0)
    defaults.setdefault("current_report_stopped_threshold_a", 0.5)

    node_rule = {
        "ns": _to_number(rules.get("ns", "ns=1;s=").replace("ns=", "").replace(";s=", ""),
                         "ns", 1) or 1,
        "prefix": "IIAS_", "suffix": ".PV",
        "template": "ns={ns};s={prefix}{id}{suffix}",
        "err_suffix": ".ERR", "speed_template": "ZZT_{id}Z01.VALUE",
    }
    if DEFAULT_OUT.exists():
        try:
            with DEFAULT_OUT.open(encoding="utf-8") as f:
                old_node = json.load(f).get("node") or {}
            if old_node:
                node_rule.update(old_node)
        except (OSError, ValueError):
            pass

    return {
        "schema_version": 2,
        "description": "由 config/电机测点表.xlsx 导入生成。表格是真相源：表内没有的电机被删除，"
                       "空单元格 = 该测点不存在。请勿手工编辑本文件，改表格后重新运行导入脚本。",
        "source_table": str(table_path.relative_to(PROJECT_DIR)),
        "node": node_rule,
        "defaults": defaults,
        "kinds": kinds_cfg,
        "motors": motors,
    }


def diff_with_old(new_cfg: Dict[str, Any]) -> None:
    """打印电机/测点层级的 diff。"""
    old_motors: Dict[str, Dict[str, Any]] = {}
    if DEFAULT_OUT.exists():
        try:
            with DEFAULT_OUT.open(encoding="utf-8") as f:
                old_cfg = json.load(f)
            for m in old_cfg.get("motors", []):
                old_motors[str(m.get("id") or m.get("label") or "")] = m
        except (OSError, ValueError):
            pass

    new_motors = {m["id"]: m for m in new_cfg["motors"]}
    added = sorted(set(new_motors) - set(old_motors))
    removed = sorted(set(old_motors) - set(new_motors))

    print("\n===== 导入 diff（以表格为准）=====")
    print(f"电机：旧 {len(old_motors)} 台 -> 新 {len(new_motors)} 台")
    if added:
        print("  新增电机：", ", ".join(added))
    if removed:
        print("  删除电机：", ", ".join(removed))
    for mid in sorted(set(new_motors) & set(old_motors)):
        old_points = set((old_motors[mid].get("points") or {}).keys())
        new_points = set((new_motors[mid].get("points") or {}).keys())
        if not old_points and "short_name" in old_motors[mid]:
            # 旧 v1 结构：把电流视作已有点
            old_points = {"current"}
        pa, pr = sorted(new_points - old_points), sorted(old_points - new_points)
        if pa or pr:
            print(f"  {mid} 测点变化：新增 {pa or '无'} / 删除 {pr or '无'}")
    print("=================================\n")


def check_new_points(new_cfg: Dict[str, Any]) -> bool:
    """只检查表格里是否有尚未登记到点位清单的新位号，绝不修改任何文件。

    返回 True 表示发现了未登记的位号 —— 用户需自行把位号加进点位清单，
    再去前端点一次「点位同步」，SQLite 才会有历史数据。
    """
    if not POINTS_XLSX.exists():
        print(f"[WARN] 点位清单不存在，无法核对新位号：{POINTS_XLSX}")
        return False
    try:
        from openpyxl import load_workbook
    except ImportError:
        print("[WARN] 缺少 openpyxl，无法核对新位号")
        return False

    wanted = []
    for m in new_cfg["motors"]:
        for code, p in (m.get("points") or {}).items():
            wanted.append((p["short_name"], p.get("unit", ""), code))
    wb = load_workbook(POINTS_XLSX, read_only=True, data_only=True)
    known = set()
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            for cell in row:
                if cell:
                    known.add(str(cell).strip())
    wb.close()

    missing = [(s, u, c) for s, u, c in wanted if s not in known]
    if not missing:
        print("[OK] 表格里的电机位号都已登记在点位清单，无新增。")
        return False

    print(f"[提醒] 发现 {len(missing)} 个电机位号还没登记到 config/点位清单.xlsx：")
    for short, unit, code in missing:
        print(f"     {short} ({unit}) [{code}]")
    print("     请自行加进点位清单，再去前端看板执行一次「点位同步」。")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="从电机测点表重建 motors.json")
    parser.add_argument("--table", type=Path, default=DEFAULT_TABLE, help="电机测点表路径")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="motors.json 输出路径")
    parser.add_argument("--dry-run", action="store_true", help="只打印 diff，不写文件")
    parser.add_argument("--check-points", action="store_true", help="检查是否有未登记到点位清单的新位号（只读不写）")
    args = parser.parse_args()

    rules = _load_rules()
    try:
        new_cfg = read_table(args.table, rules)
    except (FileNotFoundError, ValueError, RuntimeError) as e:
        print(f"[ERROR] 读取表格失败：{e}")
        return 1

    diff_with_old(new_cfg)

    if args.dry_run:
        print("[DRY-RUN] 未写入任何文件。")
        for m in new_cfg["motors"]:
            codes = ",".join(sorted((m.get("points") or {}).keys())) or "无测点"
            print(f"  {m['id']}: 测点 [{codes}] 额定电流={m.get('rated_current_a', '—')}A")
        return 0

    # 备份旧文件
    if args.out.exists():
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = HISTORY_DIR / f"motors.json.bak_{stamp}"
        shutil.copy2(args.out, backup)
        print(f"[OK] 旧 motors.json 已备份：{backup.name}")

    args.out.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] 已生成 {args.out.relative_to(PROJECT_DIR)}：{len(new_cfg['motors'])} 台电机")

    if args.check_points:
        added = check_new_points(new_cfg)
        if added:
            print("[HAS_NEW_POINTS]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
