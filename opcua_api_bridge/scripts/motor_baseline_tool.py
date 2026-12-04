#!/usr/bin/env python3
"""电机健康度「装机基线」固化工具。

背景（2026-12-04 用户确认）：
  健康度报告的电流漂移判据是"月度序列前 k 月 vs 后 k 月"的相对切分，
  基线随数据库最老数据滚动。历史数据按 365 天滚动清理后，跨年慢性劣化
  会在窗口接缝处被抹掉。本工具把指定月份的稳态月均固化到
  config/motor_baseline.json，此后报告漂移以固定基线为锚，原始数据
  被清理也不影响判漂移。

口径：与 motor_health_weekly.analyze_motor 完全同源——直接复用其
月度序列（分钟桶工况筛选 → 按日矩合并 → 月度合并 + 10000 样本月门禁），
保证固化值与报告显示值一致。

用法：
  python scripts/motor_baseline_tool.py                       # 固化 2026-06/07（装机基线）
  python scripts/motor_baseline_tool.py --from 2026-09 2026-10
  python scripts/motor_baseline_tool.py --dry-run             # 只打印不写盘
  python scripts/motor_baseline_tool.py --show                # 查看当前基线文件
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sqlite3

import import_motor_table as importer   # noqa: E402  motors.json 配置加载
import motor_health_weekly as weekly    # noqa: E402  analyze_motor 同口径月度序列

PROJECT_DIR = Path(__file__).resolve().parents[1]
BASELINE_PATH = PROJECT_DIR / "config" / "motor_baseline.json"
DEFAULT_BASELINE_MONTHS = ["2026-06", "2026-07"]   # 装机基线月份（当前库最老的两个月）


def analyze_monthly(motor: dict):
    """单台电机月度稳态序列（与报告完全同口径）。无数据返回 None。"""
    con = sqlite3.connect(f"file:{weekly.DB_PATH}?mode=ro", uri=True)
    try:
        res = weekly.analyze_motor(con.cursor(), motor)
    finally:
        con.close()
    if not res or not res.get("monthly"):
        return None
    return res["monthly"]


def pick_base(monthly: list, months: list[str]):
    """从月度序列里取目标月份，返回固定基线条目（新格式 current）或 None。"""
    want = {m[:7] for m in months}
    picked = [x for x in monthly if x["month"] in want]
    missing = sorted(want - {x["month"] for x in picked})
    if not picked:
        return None, missing
    k = len(picked)
    entry = {
        "type": "fixed",
        "base_mean": round(sum(x["run_mean"] for x in picked) / k, 4),
        "base_sd": round(sum(x["run_sd"] for x in picked) / k, 4) if all("run_sd" in x for x in picked) else None,
        "months": {x["month"]: round(x["run_mean"], 4) for x in picked},
    }
    return entry, missing


def build_baseline(from_months: list[str], dry_run: bool = False) -> int:
    cfg = json.loads(importer.DEFAULT_OUT.read_text(encoding="utf-8"))
    motors = cfg.get("motors") or []
    if not motors:
        print("[ERROR] motors.json 里没有任何电机")
        return 1

    old = {}
    if BASELINE_PATH.exists():
        try:
            old = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
    old_motors = {}
    for mid, e in (old.get("motors") or {}).items():
        old_motors[mid] = weekly._migrate_entry(e) if hasattr(weekly, "_migrate_entry") else e

    new_motors: dict = {}
    ok = miss = 0
    for motor in motors:
        mid = motor["id"]
        monthly = analyze_monthly(motor)
        if not monthly:
            print(f"[SKIP] {mid}: 无有效月度数据（表不存在或样本不足）")
            miss += 1
            continue
        entry, missing = pick_base(monthly, from_months)
        if entry is None:
            print(f"[SKIP] {mid}: 目标月份 {from_months} 全部无有效样本（门禁 10000/月），"
                  f"该电机基线缺失，报告将回退相对切分")
            miss += 1
            continue
        if missing:
            print(f"[WARN] {mid}: 月份 {missing} 无有效样本，基线只用其余 {len(entry['months'])} 个月")
        old_entry = old_motors.get(mid) or {}
        old_cur = old_entry.get("current") or {}
        # 重跑固化 = 一次基线变更：旧 current 压入 history（历史栈），新固化值成为 current
        hist = list(old_entry.get("history") or [])
        if old_cur:
            hist.append({**old_cur, "action": "重跑固化前基线",
                         "at": datetime.now().isoformat(timespec="seconds")})
        new_motors[mid] = {"current": entry, "history": hist}
        ok += 1
        ms = "、".join(entry["months"])
        print(f"[OK]   {mid}: 基线 = {ms} 月均 {entry['base_mean']} A"
              f"（sd {entry['base_sd']}，逐月 {entry['months']}）")

    doc = {
        "version": 2,
        "baseline_months": sorted({m for e in new_motors.values()
                                   for m in ((e["current"].get("months")) or {})}),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "note": ("固定基线快照（历史栈格式 v2）：健康报告的电流漂移以 current.base_mean 为锚，"
                 "不随 365 天滚动清理漂移。单台重置/撤销走看板（仅管理员，历史栈可连续回退）；"
                 "工艺改造/换电机/大修后可整体重跑本工具重置。"),
        "motors": new_motors,
    }
    print(f"\n固化 {ok} 台，缺失 {miss} 台，基线月 {doc['baseline_months']}")
    if dry_run:
        print("[DRY-RUN] 未写入任何文件。")
        return 0

    if BASELINE_PATH.exists():
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        bdir = PROJECT_DIR / "_backups" / f"baseline_reset_{stamp}"
        bdir.mkdir(parents=True, exist_ok=True)
        backup_file = bdir / BASELINE_PATH.name
        backup_file.write_text(BASELINE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"旧基线已备份：{backup_file}")
    BASELINE_PATH.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] 已写入 {BASELINE_PATH.relative_to(PROJECT_DIR)}")
    return 0


def show():
    if not BASELINE_PATH.exists():
        print("（尚无基线文件）")
        return 0
    doc = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    print(f"基线月：{doc.get('baseline_months')}   生成于：{doc.get('generated_at')}")
    for mid, e in (doc.get("motors") or {}).items():
        e = weekly._migrate_entry(e)
        cur = e.get("current") or {}
        hist = e.get("history") or []
        if cur.get("type") == "fixed":
            print(f"  {mid}: {cur['base_mean']} A（{cur.get('months')}）"
                  f" | 可撤销 {len(hist)} 步")
        elif cur.get("type") == "accumulating":
            print(f"  {mid}: 重累积中（自 {cur.get('baseline_start')}）| 可撤销 {len(hist)} 步")
    return 0


def main():
    ap = argparse.ArgumentParser(description="电机健康度装机基线固化/查看")
    ap.add_argument("--from", dest="from_months", nargs="+", default=None,
                    help="固化哪些月份（缺省 = %s）" % DEFAULT_BASELINE_MONTHS)
    ap.add_argument("--dry-run", action="store_true", help="只打印不写盘")
    ap.add_argument("--show", action="store_true", help="查看当前基线文件")
    args = ap.parse_args()
    if args.show:
        return show()
    months = args.from_months or DEFAULT_BASELINE_MONTHS
    return build_baseline(months, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
