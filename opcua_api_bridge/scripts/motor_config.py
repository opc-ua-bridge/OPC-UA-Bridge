# -*- coding: utf-8 -*-
"""电机清单统一加载器（P2-17 → 表格驱动 v2）。

所有电机分析脚本都从这里取电机，不再各自硬编码 10 台磺化釜电机。

配置源两种形态：
  - v2（当前）：``config/motors.json`` 由 ``config/电机测点表.xlsx`` 导入生成，
    每台电机可挂任意测点 ``points``（电流/搅拌转速/频率/振动/温度…）。
    表格是真相源：表内没有的电机被删除，空单元格 = 该测点不存在。
  - v1（兼容）：旧结构每台只有一个电流 node_id + 派生 ERR/搅拌转速，仍可正常读取。

兼容性保证：v2 每台仍派生出旧字段 ``node_id/short_name/err_short_name/
speed_short_name/rated_current_a/stopped_threshold_a``，因此原有 5 个电机脚本
（其中 4 个只读 motor_nodes()/default_rated_current()）无需改动即可继续运行。

新增通用取数函数：motor_points / points_by_kind / nodes_by_kind / nameplate。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_MOTORS_PATH = PROJECT_DIR / "config" / "motors.json"


def _positive_number(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字，收到 %r" % (name, value))
    if not math.isfinite(number) or number <= 0:
        raise ValueError("%s 必须大于 0，收到 %r" % (name, value))
    return number


def _short_name(node_id: str) -> str:
    """ns=1;s=IIAS_05A102.PV → IIAS_05A102.PV（与历史 SQLite 表名口径一致）。"""
    if ";s=" in node_id:
        return node_id.split(";s=", 1)[1]
    if "s=" in node_id:
        return node_id.rsplit("s=", 1)[1]
    return node_id


def _format(template: Optional[str], **values: Any) -> Optional[str]:
    if not template:
        return None
    try:
        return str(template).format(**values)
    except (KeyError, IndexError, ValueError):
        return None


def load_motor_config(path: Optional[str | Path] = None) -> Dict[str, Any]:
    """读取并校验电机配置，返回标准化后的配置字典。"""
    config_path = Path(path) if path else DEFAULT_MOTORS_PATH
    if not config_path.exists():
        raise FileNotFoundError("找不到电机配置：%s" % config_path)

    with config_path.open(encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("电机配置根节点必须是 JSON 对象")

    node_rule = raw.get("node") or {}
    defaults = dict(raw.get("defaults") or {})
    items = raw.get("motors")
    if not isinstance(items, list):
        raise ValueError("电机配置缺少 motors 数组")

    # 默认额定电流：优先直接配置；否则按铭牌推算。
    rated_current = defaults.get("rated_current_a")
    if rated_current in (None, ""):
        try:
            rated_current = (
                _positive_number(defaults.get("rated_kw"), "defaults.rated_kw") * 1000
                / (3 ** 0.5
                   * _positive_number(defaults.get("rated_voltage_v"), "defaults.rated_voltage_v")
                   * _positive_number(defaults.get("power_factor"), "defaults.power_factor")
                   * _positive_number(defaults.get("efficiency"), "defaults.efficiency"))
            )
        except ValueError:
            rated_current = None
    else:
        rated_current = _positive_number(rated_current, "defaults.rated_current_a")

    stop_max = defaults.get("stopped_threshold_a", 1.0)
    try:
        stop_max = float(stop_max)
    except (TypeError, ValueError):
        raise ValueError("defaults.stopped_threshold_a 必须是数字")

    motors: List[Dict[str, Any]] = []
    seen_ids = set()
    seen_nodes = set()
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError("motors[%d] 必须是 JSON 对象" % index)
        if item.get("enabled", True) is False:
            continue

        motor_id = str(item.get("id") or "").strip()
        if not motor_id:
            raise ValueError("motors[%d] 缺少 id" % index)
        if motor_id in seen_ids:
            raise ValueError("电机 id 重复：%s" % motor_id)
        seen_ids.add(motor_id)

        # v2 表格驱动：每台电机可挂任意测点（电流/搅拌转速/频率/振动/温度…）。
        # 标准化为 {code: {code,label,node_id,short_name,unit}}；v1 没有 points 时为空。
        raw_points = item.get("points")
        points: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_points, dict):
            for code, p in raw_points.items():
                if not isinstance(p, dict):
                    continue
                p_node = str(p.get("node_id") or "").strip()
                p_short = str(p.get("short_name") or "").strip()
                if not p_short and p_node:
                    p_short = _short_name(p_node)
                if not p_node and p_short:
                    p_node = p_short
                points[str(code)] = {
                    "code": str(code),
                    "label": p.get("label") or str(code),
                    "node_id": p_node,
                    "short_name": p_short,
                    "unit": str(p.get("unit") or ""),
                }

        values = {
            "id": motor_id,
            "label": item.get("label") or motor_id,
            "group": item.get("group") or "",
            "ns": node_rule.get("ns", 1),
            "prefix": node_rule.get("prefix", ""),
            "suffix": node_rule.get("suffix", ".PV"),
        }
        node_id = str(item.get("node_id") or "").strip()
        if not node_id and points:
            # 兼容：v2 未显式给 node_id 时，用电流点（或第一个测点）兜底
            primary = points.get("current") or next(iter(points.values()))
            node_id = primary["node_id"]
        if not node_id:
            template = node_rule.get("template") or "ns={ns};s={prefix}{id}{suffix}"
            node_id = _format(template, **values)
        if not node_id:
            raise ValueError("电机 %s 无法确定 node_id，请填写 node_id 或修正 node.template" % motor_id)
        if node_id in seen_nodes:
            raise ValueError("电机 node_id 重复：%s" % node_id)
        seen_nodes.add(node_id)

        short_name = str(item.get("short_name") or _short_name(node_id)).strip()
        err_short_name = str(item.get("err_short_name") or "").strip()
        if not err_short_name:
            err_node_id = str(item.get("err_node_id") or "").strip()
            err_short_name = _short_name(err_node_id) if err_node_id else ""
        if not err_short_name:
            err_suffix = str(node_rule.get("err_suffix") or ".ERR")
            pv_suffix = str(node_rule.get("suffix") or ".PV")
            if pv_suffix and short_name.endswith(pv_suffix):
                err_short_name = short_name[:-len(pv_suffix)] + err_suffix
            else:
                err_short_name = short_name + err_suffix

        speed_short_name = str(item.get("speed_short_name") or "").strip()
        if not speed_short_name and "speed" in points:
            speed_short_name = points["speed"]["short_name"]
        if not speed_short_name:
            speed_node_id = str(item.get("speed_node_id") or "").strip()
            speed_short_name = _short_name(speed_node_id) if speed_node_id else ""
        if not speed_short_name:
            speed_short_name = _format(node_rule.get("speed_template"), **values) or ""

        this_current = item.get("rated_current_a", rated_current)
        this_current = _positive_number(this_current, "电机 %s 的 rated_current_a" % motor_id)
        this_stop = item.get("stopped_threshold_a", stop_max)
        try:
            this_stop = float(this_stop)
        except (TypeError, ValueError):
            raise ValueError("电机 %s 的 stopped_threshold_a 必须是数字" % motor_id)

        motors.append({
            "id": motor_id,
            "label": str(item.get("label") or motor_id),
            "group": str(item.get("group") or ""),
            "node_id": node_id,
            "short_name": short_name,
            "err_short_name": err_short_name,
            "speed_short_name": speed_short_name,
            "rated_current_a": this_current,
            "stopped_threshold_a": this_stop,
            # v2 新增：测点集合与铭牌（v1 时 points 为空、nameplate 字段为 None）
            "points": points,
            "has_current": ("current" in points) if points else True,
            "rated_speed_rpm": item.get("rated_speed_rpm"),
            "pole_count": item.get("pole_count"),
            "rated_frequency_hz": item.get("rated_frequency_hz"),
            "rated_kw": item.get("rated_kw"),
            "rated_voltage_v": item.get("rated_voltage_v"),
            "raw": item,
        })

    return {
        "path": str(config_path),
        "schema_version": raw.get("schema_version", 1),
        "node": node_rule,
        "defaults": defaults,
        "kinds": dict(raw.get("kinds") or {}),
        "rated_current_a": rated_current,
        "stopped_threshold_a": stop_max,
        "motors": motors,
    }


def get_motors(path: Optional[str | Path] = None) -> List[Dict[str, Any]]:
    return load_motor_config(path)["motors"]


def motor_ids(path: Optional[str | Path] = None) -> List[str]:
    return [m["id"] for m in get_motors(path)]


def motor_nodes(path: Optional[str | Path] = None) -> List[str]:
    return [m["node_id"] for m in get_motors(path)]


def default_rated_current(path: Optional[str | Path] = None) -> float:
    value = load_motor_config(path)["rated_current_a"]
    if value is None:
        raise ValueError("电机配置未给出 rated_current_a，也无法按铭牌推算")
    return float(value)


def default_stopped_threshold(path: Optional[str | Path] = None, key: str = "stopped_threshold_a") -> float:
    """读取停机阈值。不同历史脚本口径不同，可用 key 取各自字段。"""
    defaults = load_motor_config(path)["defaults"]
    return float(defaults.get(key, defaults.get("stopped_threshold_a", 1.0)))


# ── v2 通用取数（测点表驱动）────────────────────────────────────────

def motor_points(motor: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """取单台电机的测点字典 {code: {...}}；v1 结构返回空字典。"""
    return motor.get("points") or {}


def points_by_kind(kind: str, path: Optional[str | Path] = None) -> List[Dict[str, Any]]:
    """按测点类型跨电机取所有该类型测点。

    返回 [{motor_id, label, group, code, short_name, node_id, unit}, ...]。
    kind 既接受英文 code（current/speed/temperature…）也接受中文标签（电流/转速/搅拌转速/温度…）。
    """
    cfg = load_motor_config(path)
    kinds_cfg = cfg.get("kinds") or {}
    kind_labels = {v.get("code"): k for k, v in kinds_cfg.items() if isinstance(v, dict)}
    kind_display = {v.get("code"): (v.get("label") or k)
                    for k, v in kinds_cfg.items() if isinstance(v, dict)}
    wanted_code = kind
    if kind not in kind_labels:
        for code, label in kind_display.items():
            if label == kind:
                wanted_code = code
                break
        else:
            for code, label in kind_labels.items():
                if label == kind:
                    wanted_code = code
                    break
    out: List[Dict[str, Any]] = []
    for m in cfg["motors"]:
        p = (m.get("points") or {}).get(wanted_code)
        if not p:
            continue
        out.append({"motor_id": m["id"], "label": m["label"], "group": m["group"],
                    "code": wanted_code, "short_name": p["short_name"],
                    "node_id": p["node_id"], "unit": p.get("unit", "")})
    return out


def nodes_by_kind(kind: str, path: Optional[str | Path] = None) -> List[str]:
    """按测点类型取所有 node_id（供订阅/批量取数使用）。"""
    return [p["node_id"] for p in points_by_kind(kind, path)]


def nameplate(motor: Dict[str, Any], frequency_hz: float = 50.0) -> Dict[str, Any]:
    """返回电机铭牌展示信息，含『极数→同步转速』换算（仅展示，不参与评级）。

    同步转速 n = 120 * f / 极数。极数缺失时为 None。
    额定转速优先取表格直接给出的 rated_speed_rpm；否则用极数换算值。
    """
    poles = motor.get("pole_count")
    sync_rpm = None
    try:
        if poles not in (None, ""):
            sync_rpm = round(120.0 * float(frequency_hz) / float(poles))
    except (TypeError, ValueError, ZeroDivisionError):
        sync_rpm = None
    rated_speed = motor.get("rated_speed_rpm")
    if rated_speed in (None, ""):
        rated_speed = sync_rpm
    return {
        "rated_current_a": motor.get("rated_current_a"),
        "rated_speed_rpm": rated_speed,
        "sync_speed_rpm": sync_rpm,
        "pole_count": poles,
        "rated_frequency_hz": motor.get("rated_frequency_hz") or frequency_hz,
        "rated_kw": motor.get("rated_kw"),
        "rated_voltage_v": motor.get("rated_voltage_v"),
    }
