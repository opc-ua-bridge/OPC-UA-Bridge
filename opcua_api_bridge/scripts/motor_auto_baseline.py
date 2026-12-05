#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""电机基线「自动固化」脚本（2026-12-05 用户确认口径）。

与旧 motor_baseline_tool.py 的区别：
  - 旧工具：v2 格式、只固化电流、手工指定月份、会覆盖 v3 多测点基线（弃用）。
  - 本脚本：v3 电机×测点，遍历所有电机所有测点自动判定，满足条件即固化，
    不依赖周报；已是 fixed 的跳过（--force 可重新评估）。

固化口径（用户 2026-12-05 拍板）：
  1. 稳态数据：只认电机运行态，停机段剔除。心跳值算有效（稳定即稳态），
     停机值不算。开停机判定 = 有 YL 表用 YL 0/1，无 YL 用电流表 value>1
     反推，都无则 value>0 兜底（电机级，应用到该电机所有测点）。
  2. 门槛：电流/振动 ≥500000 点、频率/转速/温度 ≥50000 点，且该期
     稳态自然日 ≥10 天（可断续）。
  3. 固化取值：跨月 ≥2 → 最早两个月均值（相对切分路径）；跨月 <2 但
     样本达标 → 累积期均值（可能第 10 天就锁）。
  4. 触发：独立脚本 + 每天定时任务，不依赖周报；已 fixed 跳过。
  5. 漂移（报告侧）：现值只取基线窗口外数据，≤2 月取全部均值、>2 月取
     最近 2 月均值；无窗口外数据标注"基线已建立，下期起判"。

用法：
  python scripts/motor_auto_baseline.py --dry-run   # 只判定不写盘（默认）
  python scripts/motor_auto_baseline.py --apply     # 实际固化写盘
  python scripts/motor_auto_baseline.py --show      # 查看当前基线
  python scripts/motor_auto_baseline.py --apply --force  # 连已 fixed 一起重新评估
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import motor_health_weekly as weekly      # noqa: E402
import motor_health_service as service    # noqa: E402 复用 _save_baseline_doc 原子写
import motor_config                       # noqa: E402

PROJECT_DIR = HERE.parent
BASELINE_PATH = weekly.BASELINE_PATH
STOP_MAX = weekly.STOP_MAX

# 固化门槛：测点 code -> 最低稳态样本数
POINT_MIN_SAMPLES = {
    "current": 500_000,
    "vibration": 500_000,
    "speed": 50_000,
    "frequency": 50_000,
    "temperature": 50_000,
}
MIN_STEADY_DAYS = 10          # 稳态自然日下限（可断续）
FIELDS = ("current", "speed", "frequency", "vibration", "temperature")


def _tables(cur) -> set[str]:
    return {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _confirm_runs(minutes: set[str], confirm_min: int = 5) -> set[str]:
    """运行确认去抖（用户 2026-12-05 口径）：连续运行 ≥5 分钟才确认进入稳态。

    运行证据分钟序列切成连续段（相邻差恰好 1 分钟算同段）：每段【前 5 分钟】
    是确认期（加速/过渡段，宁可丢失这部分数据也要保证稳态），段长不足
    5 分钟的整段丢弃（没等到确认就停了，重新计时）。返回确认后的稳态分钟集合，
    所有测点（含电流自身）只认这个集合里的分钟。
    """
    out: set[str] = set()
    prev_dt: datetime | None = None
    in_seg = 0
    for s in sorted(minutes):
        try:
            dt = datetime.strptime(s, "%Y-%m-%dT%H:%M")
        except ValueError:
            continue
        if prev_dt is not None and (dt - prev_dt) == timedelta(minutes=1):
            in_seg += 1
        else:
            in_seg = 1                      # 断档/跳变 → 重新计时
        if in_seg > confirm_min:            # 第 6 个分钟起才算确认后的稳态
            out.add(s)
        prev_dt = dt
    return out


def _run_bucket_set(cur, motor: dict, tables: set[str]):
    """电机级稳态分钟集合（YYYY-MM-DDTHH:MM，已做 5 分钟运行确认去抖）。

    返回 (set|None, source)。set=None 表示无法判定开停机，退化到 value>0
    兜底（不加时间过滤）。
    """
    # ① YL 运行信号：YL=1 后连续 5 分钟才确认，YL 变 0 再变 1 重新计时
    run_short = motor.get("run_short_name") or ""
    if run_short:
        t = weekly.find_table(cur, run_short)
        if t:
            rows = cur.execute(
                f"SELECT DISTINCT substr(timestamp,1,16) FROM \"{t}\" WHERE value=1").fetchall()
            s = {r[0] for r in rows}
            if s:
                return _confirm_runs(s), "YL确认"
    # ② 电流反推：电流>STOP_MAX 后连续 5 分钟才确认，中断重新计时
    cur_t = weekly.find_table(cur, motor.get("short_name") or "")
    if cur_t:
        rows = cur.execute(
            f"SELECT DISTINCT substr(timestamp,1,16) FROM \"{cur_t}\" "
            f"WHERE value>{STOP_MAX}").fetchall()
        s = {r[0] for r in rows}
        if s:
            return _confirm_runs(s), "电流反推确认"
    # ③ 兜底
    return None, "value>0兜底"


def _monthly_steady_fast(cur, table: str, where: list[str], args: list,
                         run_buckets):
    """SQL 侧按月聚合 + 运行掩码过滤（分钟桶 IN 用临时表避免超长 SQL）。"""
    need_mask = run_buckets is not None
    tmp = "_auto_run_buckets"
    if need_mask:
        cur.execute(f"DROP TABLE IF EXISTS {tmp}")
        cur.execute(f"CREATE TEMP TABLE {tmp} (b TEXT PRIMARY KEY)")
        cur.executemany(f"INSERT OR IGNORE INTO {tmp}(b) VALUES (?)",
                        ((b,) for b in run_buckets))
        sql = (f"SELECT substr(s.timestamp,1,7) mm, "
               f"COUNT(*) n, COUNT(DISTINCT substr(s.timestamp,1,10)) days, "
               f"MAX(substr(s.timestamp,1,10)) max_day, "
               f"SUM(s.value) s1, SUM(s.value*s.value) s2 "
               f"FROM \"{table}\" s JOIN {tmp} r "
               f"ON substr(s.timestamp,1,16)=r.b "
               f"WHERE " + " AND ".join(where) + " GROUP BY substr(s.timestamp,1,7)")
    else:
        sql = (f"SELECT substr(timestamp,1,7) mm, "
               f"COUNT(*) n, COUNT(DISTINCT substr(timestamp,1,10)) days, "
               f"MAX(substr(timestamp,1,10)) max_day, "
               f"SUM(value) s1, SUM(value*value) s2 "
               f"FROM \"{table}\" WHERE " + " AND ".join(where) +
               " GROUP BY substr(timestamp,1,7)")
    out = []
    for mm, n, days, max_day, s1, s2 in cur.execute(sql, args):
        if not n:
            continue
        mean = (s1 or 0.0) / n
        sd = max((s2 or 0.0) / n - mean * mean, 0.0) ** 0.5
        out.append({"month": mm, "n": int(n), "days": int(days),
                    "max_day": max_day, "mean": round(mean, 4), "sd": round(sd, 4)})
    return sorted(out, key=lambda x: x["month"])


def analyze_point(cur, motor: dict, code: str, row_buckets, from_date: str | None):
    """单电机单测点的稳态月度序列 + 来源标注。"""
    points = motor_points_map(motor)
    p = points.get(code) or {}
    short = p.get("short_name") or ""
    if code == "current":
        # 电流用电流表自身 + 运行段下限
        where = [f"value>{STOP_MAX}"]
        t = weekly.find_table(cur, motor.get("short_name") or "")
        if not t:
            return [], "-"
        return _monthly_steady_fast(cur, t, where,
                                    [from_date] if from_date else [], row_buckets), "电流表"
    if not short:
        return [], "-"
    t = weekly.find_table(cur, short)
    if not t:
        return [], "-"
    return _monthly_steady_fast(cur, t, ["value>0"],
                                [from_date] if from_date else [], row_buckets), "测点表"


def motor_points_map(motor: dict) -> dict:
    pts = motor.get("points") or {}
    if isinstance(pts, dict):
        return pts
    return {p.get("code"): p for p in pts if isinstance(p, dict) and p.get("code")}


def decide_fixed(monthly: list[dict], code: str):
    """按门槛判定是否固化，返回 (entry|None, reason)。

    entry 形态（v3）：
      {type:fixed, base_mean, base_sd, months:{mm:mean}, window_end, n_total, n_days,
       source:auto, auto_at:iso}
    """
    need = POINT_MIN_SAMPLES.get(code)
    if need is None or not monthly:
        return None, "无有效数据"
    total_n = sum(x["n"] for x in monthly)
    all_days = set()
    # days 是整数无法还原具体日期，用每月 days 之和上界近似；精确天数在 _monthly 里可按 mm 聚合
    day_sum = sum(x["days"] for x in monthly)
    if total_n < need or day_sum < MIN_STEADY_DAYS:
        return None, f"样本 {total_n}/{need} 点、稳态 {day_sum}/{MIN_STEADY_DAYS} 天，未达标"

    valid_months = [x for x in monthly if x["n"] > 0]
    # 跨月 ≥2 → 最早两个月；否则用全部累积期
    if len(valid_months) >= 2:
        picked = valid_months[:2]
        label = "最早两月"
    else:
        picked = valid_months
        label = "累积期"
    k = len(picked)
    base_mean = round(sum(x["mean"] for x in picked) / k, 4)
    base_sd = round(sum(x["sd"] for x in picked) / k, 4)
    # 窗口精确到日（用户 2026-12-05 确认）：窗口外 = 锁定日之后的新数据，
    # 同月剩余天数也参与漂移判定；旧口径存月（月粒度 fallback 兜底）
    wend = picked[-1].get("max_day") or picked[-1]["month"]
    entry = {
        "type": "fixed",
        "base_mean": base_mean,
        "base_sd": base_sd,
        "months": {x["month"]: x["mean"] for x in picked},
        "window_end": wend,
        "n_total": total_n,
        "n_days": day_sum,
        "source": "auto",
        "auto_at": datetime.now().isoformat(timespec="seconds"),
    }
    return entry, (f"{label}固化：均值 {base_mean}（{label} {k} 月，共 {total_n} 点/"
                   f"{day_sum} 天，窗口止 {wend}）")


def run(dry_run: bool, force: bool):
    doc = json.loads(BASELINE_PATH.read_text(encoding="utf-8")) if BASELINE_PATH.exists() else {}
    doc.setdefault("version", 3)
    motors_doc = doc.setdefault("motors", {})
    initial = doc.setdefault("initial", {})

    con = sqlite3.connect(f"file:{weekly.DB_PATH}?mode=ro", uri=True)
    cur = con.cursor()
    tables = _tables(cur)
    cfg = json.loads((weekly.BASE_DIR / "config" / "motors.json").read_text(encoding="utf-8"))
    motors = cfg.get("motors") or []

    fixed_cnt = skip_cnt = newly_cnt = 0
    for motor in motors:
        mid = motor["id"]
        entry = motors_doc.setdefault(mid, {"points": {}})
        pts = entry.setdefault("points", {})
        run_buckets, run_source = _run_bucket_set(cur, motor, tables)
        for code in FIELDS:
            pt = pts.get(code) or {}
            if pt.get("type") == "fixed" and not force:
                fixed_cnt += 1
                continue
            from_date = pt.get("baseline_start")  # 重置后从起点重新累积
            monthly, _ = analyze_point(cur, motor, code, run_buckets, from_date)
            entry_fixed, reason = decide_fixed(monthly, code)
            if entry_fixed is None:
                skip_cnt += 1
                if run_source != "-":
                    print(f"[SKIP] {mid}/{code}: {reason}（停机判据 {run_source}）")
                continue
            # 固化：旧条目压 history（撤销栈），新条目上位
            hist = list(pt.get("history") or [])
            if pt:
                hist.append({**{k: v for k, v in pt.items() if k != "history"},
                             "action": "自动固化前", "at": datetime.now().isoformat(timespec="seconds")})
            entry_fixed["history"] = hist
            pts[code] = entry_fixed
            initial.setdefault(mid, {}).setdefault(code, {
                "base_mean": entry_fixed["base_mean"], "base_sd": entry_fixed["base_sd"],
                "months": entry_fixed["months"]})
            newly_cnt += 1
            print(f"[FIX ] {mid}/{code}: {reason}（停机判据 {run_source}）")
    con.close()

    doc["generated_at"] = datetime.now().isoformat(timespec="seconds")
    doc["note"] = ("固定基线快照（v3 电机×测点，自动固化）：5 个测点全部固化，"
                   "相对漂移看走势、绝对阈值守底线，双判据并存。单台重置/撤销走看板。")
    print(f"\n汇总：已固化跳过 {fixed_cnt}，新固化 {newly_cnt}，未达标 {skip_cnt}")
    if dry_run:
        print("[DRY-RUN] 未写入任何文件。")
        return 0
    service._save_baseline_doc(doc)
    weekly.load_baseline(force=True)
    print(f"[OK] 已写入 {BASELINE_PATH.relative_to(PROJECT_DIR)}")
    return 0


def show():
    if not BASELINE_PATH.exists():
        print("（尚无基线文件）")
        return 0
    doc = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    print(f"生成于 {doc.get('generated_at')}")
    for mid, e in (doc.get("motors") or {}).items():
        for code, pt in ((e.get("points") or {}).items()):
            if pt.get("type") == "fixed":
                print(f"  {mid}/{code}: {pt.get('base_mean')} "
                      f"（{list((pt.get('months') or {}).keys())}，源 {pt.get('source','manual')}）")
            else:
                print(f"  {mid}/{code}: {pt.get('type','?')} "
                      f"（起点 {pt.get('baseline_start')}）")
    return 0


def main():
    ap = argparse.ArgumentParser(description="电机基线自动固化（5 测点，按稳态样本门槛）")
    ap.add_argument("--dry-run", action="store_true", help="只判定不写盘（默认）")
    ap.add_argument("--apply", action="store_true", help="实际固化写盘")
    ap.add_argument("--force", action="store_true", help="连已 fixed 一起重新评估（谨慎）")
    ap.add_argument("--show", action="store_true", help="查看当前基线")
    args = ap.parse_args()
    if args.show:
        return show()
    if not args.apply:
        print("（未加 --apply，默认 dry-run，只判定不写盘）")
    return run(dry_run=not args.apply, force=args.force)


if __name__ == "__main__":
    sys.exit(main())
