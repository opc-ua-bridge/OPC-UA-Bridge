# -*- coding: utf-8 -*-
"""
仪表故障周报生成脚本（Windows 计划任务可跑，不依赖看板/WorkBuddy）。

与看板「导出全部 ERR 报表」完全同源的口径：
  - 默认口径：ERR 0→1→0 记 1 次故障；恢复后 merge_seconds(60) 秒内又变 1 判定为抖动并整段丢弃
  - 严格口径：非抖动且单段持续 > strict_min_seconds(5) 秒
  复用 src/storage.HistoryDB.read_fault_summary_many（与 /api/v1/history/faults 同一实现），
  不重写统计逻辑，保证口径永不漂移。

用法：
  python scripts/instrument_fault_weekly.py                # 默认分析「上一个完整自然周」（周一~周日）
  python scripts/instrument_fault_weekly.py --start 2026-12-14 --end 2026-12-20
  python scripts/instrument_fault_weekly.py --dry-run      # 只输出摘要，不写文件
  python scripts/instrument_fault_weekly.py --push         # 生成后自动推企业微信
  python scripts/instrument_fault_weekly.py --recheck      # 同周期重跑：文件名加 _recheck 后缀，不覆盖

推送失败降级（脚本不自动轰炸重试，退出码非 0 由计划任务日志留痕）：
  1) errcode 93000 限流 → 等 60 秒后人工/计划任务重试一次
  2) 重试仍失败 → 报告已在本地 reports/，按 reports/instrument_fault_weekly_pending.txt 待推清单人工补推
  3) 人工补推命令：python scripts/wecom_webhook_push.py --report reports/<文件名>
"""

import argparse
import asyncio
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.storage import HistoryDB  # noqa: E402

REPORTS_DIR = PROJECT_ROOT / "reports"
PENDING_FILE = REPORTS_DIR / "instrument_fault_weekly_pending.txt"
MERGE_SECONDS = 60        # 与看板默认口径一致：60 秒内回落视为抖动
STRICT_MIN_SECONDS = 5.0  # 严格口径门槛：>5 秒
MAX_DETAIL_ROWS = 200     # HTML 明细区最多列出的严格口径事件条数


def week_window(today: datetime | None = None):
    """上一个完整自然周：上周一 00:00:00 ~ 本周一 00:00:00（即上周日结束）。"""
    today = today or datetime.now()
    this_monday = (today - timedelta(days=today.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start = this_monday - timedelta(days=7)
    end = this_monday
    return start, end


def discover_err_tables(db_path: str):
    """发现全部 ERR 历史表并反推 node_id（ns 从表名解析，不写死）。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%_dot_ERR'"
        ).fetchall()
    finally:
        conn.close()
    node_ids = []
    prefix = "h_ns_eq_"
    for (name,) in rows:
        # h_ns_eq_{ns}_sc_s_eq_{TAG}_dot_ERR  →  ns={ns};s={TAG}.ERR
        if not name.startswith(prefix):
            continue
        rest = name[len(prefix):]
        ns, sep, tag_part = rest.partition("_sc_s_eq_")
        if not sep:
            continue
        tag = tag_part.rsplit("_dot_", 1)[0]
        node_ids.append(f"ns={ns};s={tag}.ERR")
    return sorted(node_ids)


def fmt_dur(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60} 分 {sec % 60} 秒"
    return f"{sec // 3600} 时 {sec % 3600 // 60} 分"


async def collect(node_ids, start, end):
    db = HistoryDB(db_path=str(PROJECT_ROOT / "data" / "history.db"))
    await db.connect()  # 必须显式连接：read_fault_summary_many 在未连接时返回全空假结果
    try:
        return await db.read_fault_summary_many(
            node_ids, start.isoformat(), end.isoformat(),
            merge_seconds=MERGE_SECONDS,
            include_events=True,
            strict_min_seconds=STRICT_MIN_SECONDS,
        )
    finally:
        await db.close()


def build_html(win_s: datetime, win_e: datetime, results, data_ok: bool):
    faulted = [r for r in results if r.get("has_fault")]
    total_events = sum(r.get("event_count", 0) for r in results)
    total_seconds = sum(r.get("fault_seconds", 0) for r in results)
    strict_events = sum(r.get("strict_event_count", 0) for r in results)
    strict_seconds = sum(r.get("strict_fault_seconds", 0) for r in results)
    worst = max(results, key=lambda r: r.get("strict_longest_seconds", 0) or 0) \
        if faulted else None

    if not data_ok:
        one_line = (f"⚠️ 本期窗口（{win_s:%Y-%m-%d} ~ {win_e:%Y-%m-%d}）历史库无有效数据："
                    f"数据缺失 ≠ 零故障，本期不构成任何\"无故障\"结论。")
    elif not faulted:
        one_line = (f"✅ {win_s:%Y-%m-%d} ~ {win_e:%Y-%m-%d} 周期内 {len(results)} 个故障信号位号"
                    f"均无故障记录。")
    else:
        one_line = (f"📊 {win_s:%Y-%m-%d} ~ {win_e:%Y-%m-%d}：{len(results)} 个位号中 "
                    f"{len(faulted)} 个出现过故障；默认口径 {total_events} 次 / 累计 "
                    f"{fmt_dur(total_seconds)}，严格口径 {strict_events} 次 / 累计 "
                    f"{fmt_dur(strict_seconds)}；最严重为 {worst['display_name']} "
                    f"单段 {fmt_dur(worst.get('strict_longest_seconds', 0) or 0)}。")

    rows_html = ""
    detail_html = ""
    for r in sorted(faulted, key=lambda x: -(x.get("strict_fault_seconds", 0) or 0)):
        rows_html += (
            f"<tr><td>{r['display_name']}</td><td>{r.get('event_count', 0)}</td>"
            f"<td>{fmt_dur(r.get('fault_seconds', 0))}</td>"
            f"<td>{r.get('strict_event_count', 0)}</td>"
            f"<td>{fmt_dur(r.get('strict_fault_seconds', 0))}</td>"
            f"<td>{(r.get('first_fault') or '—')[:19]}</td>"
            f"<td>{(r.get('last_fault') or '—')[:19]}</td></tr>")
        for ev in (r.get("events") or [])[:MAX_DETAIL_ROWS]:
            if not ev.get("strict"):
                continue
            detail_html += (
                f"<tr><td>{r['display_name']}</td><td>{(ev.get('start') or '')[:19]}</td>"
                f"<td>{(ev.get('end') or '')[:19]}</td>"
                f"<td>{fmt_dur(ev.get('seconds', 0))}</td></tr>")

    data_note = "" if data_ok else (
        "<p style='color:#c0392b'>⚠️ 窗口内无有效采样数据：数据缺失 ≠ 零故障，"
        "本报告不构成\"无故障\"结论。</p>")

    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<title>仪表故障周报 {win_s:%Y-%m-%d} ~ {win_e:%Y-%m-%d}</title>
<style>body{{font-family:"Microsoft YaHei",sans-serif;margin:24px;color:#1d2735}}
h1{{font-size:20px}} h2{{font-size:16px;border-left:4px solid #1F4E79;padding-left:8px}}
.plain{{background:#f2f7fc;border:1px solid #d9e4f0;border-radius:6px;padding:10px 14px;font-size:15px}}
table{{border-collapse:collapse;font-size:12px;width:100%}}
th{{background:#1F4E79;color:#fff;padding:6px 8px;text-align:left}}
td{{border:1px solid #d9d9d9;padding:5px 8px}}
tr:nth-child(even){{background:#f2f7fc}}</style></head><body>
<h1>仪表故障周报（{win_s:%Y-%m-%d} ~ {win_e:%Y-%m-%d}）</h1>
<div class="plain"><b>一句话结论：</b>{one_line}</div>
{data_note}
<p style="font-size:12px;color:#666">口径：默认=0→1→0 记 1 次（恢复后 {MERGE_SECONDS} 秒内抖动丢弃）；
严格=非抖动且单次持续 &gt;{STRICT_MIN_SECONDS:g} 秒。生成时间 {datetime.now():%Y-%m-%d %H:%M:%S}</p>
<h2>一、故障位号汇总（按严格累计时长降序）</h2>
<table><tr><th>位号</th><th>故障次数(默认)</th><th>累计时长(默认)</th><th>故障次数(严格)</th><th>累计时长(严格)</th><th>首次异常</th><th>最近异常</th></tr>
{rows_html or '<tr><td colspan="7">无故障位号</td></tr>'}</table>
<h2>二、严格口径故障事件明细（每段一行，最多 {MAX_DETAIL_ROWS} 条）</h2>
<table><tr><th>位号</th><th>开始</th><th>结束</th><th>持续</th></tr>
{detail_html or '<tr><td colspan="4">无严格口径事件</td></tr>'}</table>
</body></html>"""


def main() -> int:
    ap = argparse.ArgumentParser(description="仪表故障周报生成（口径与看板同源）")
    ap.add_argument("--start", help="起始日期 YYYY-MM-DD（默认上周一）")
    ap.add_argument("--end", help="结束日期 YYYY-MM-DD（默认上周日）")
    ap.add_argument("--dry-run", action="store_true", help="只输出摘要，不写文件")
    ap.add_argument("--push", action="store_true", help="生成后推送企业微信")
    ap.add_argument("--recheck", action="store_true", help="同周期重跑：文件名加后缀不覆盖")
    args = ap.parse_args()

    if args.start and args.end:
        win_s = datetime.fromisoformat(args.start)
        win_e = datetime.fromisoformat(args.end) + timedelta(days=1) - timedelta(seconds=1)
    else:
        win_s, win_e = week_window()

    db_path = str(PROJECT_ROOT / "data" / "history.db")
    node_ids = discover_err_tables(db_path)
    if not node_ids:
        print("[ERR] history.db 中没有 ERR 表"); return 2

    summaries = asyncio.run(collect(node_ids, win_s, win_e))
    results = []
    for nid in node_ids:
        s = summaries.get(nid) or {}
        results.append({
            "display_name": nid.split("s=")[-1],
            "has_fault": s.get("has_fault", False),
            "event_count": s.get("event_count", 0),
            "fault_seconds": s.get("fault_seconds", 0),
            "strict_event_count": s.get("strict_event_count", 0),
            "strict_fault_seconds": s.get("strict_fault_seconds", 0),
            "strict_longest_seconds": s.get("strict_longest_seconds", 0),
            "first_fault": s.get("first_fault"),
            "last_fault": s.get("last_fault"),
            "events": s.get("events") or [],
        })

    data_ok = any(r["has_fault"] or r["event_count"] for r in results) or \
        _window_has_data(db_path, win_s, win_e)
    html = build_html(win_s, win_e, results, data_ok)

    if args.dry_run:
        print(html.split('</div>')[0].split('<div class="plain">')[1])
        return 0

    REPORTS_DIR.mkdir(exist_ok=True)
    fname = f"instrument_fault_weekly_{win_s:%Y%m%d}_{win_e:%Y%m%d}"
    if args.recheck:
        fname += f"_recheck_{datetime.now():%Y%m%d_%H%M}"
    out = REPORTS_DIR / f"{fname}.html"
    if out.exists() and not args.recheck:
        out = REPORTS_DIR / f"{fname}.html.bak_{datetime.now():%H%M%S}"
    out.write_text(html, encoding="utf-8")
    print(f"[OK] 报告已生成：{out}")

    if args.push:
        rc = subprocess.call([sys.executable,
                              str(PROJECT_ROOT / "scripts" / "wecom_webhook_push.py"),
                              "--report", str(out)])
        if rc == 0:
            print("[OK] 企微推送成功")
        else:
            # 降级：报告本地已留存，登记待推清单，人工补推（不自动轰炸重试）
            PENDING_FILE.parent.mkdir(exist_ok=True)
            with open(PENDING_FILE, "a", encoding="utf-8") as fh:
                fh.write(f"{out}\n")
            print(f"[WARN] Webhook 推送失败（退出码 {rc}）。报告已留存本地，"
                  f"已登记待推清单 {PENDING_FILE}")
            print("       降级链：① wecom-cli message aibot sessions list 匹配群名取 chat_id →"
                  " wecom-cli message aibot send 推群；")
            print("                ② 群未命中 → wecom-cli identity whoami 推本人单聊，"
                  "摘要开头注明「Webhook 推送失败，已降级推送，请转发到群」；")
            print(f"                ③ 人工补推：python scripts/wecom_webhook_push.py --report reports/{out.name}")
            return rc
    return 0


def _window_has_data(db_path: str, win_s: datetime, win_e: datetime) -> bool:
    """抽查 3 张 ERR 表窗口内是否有采样，避免\"全零结论\"。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%_dot_ERR' "
            "LIMIT 3").fetchall()]
        for t in tables:
            n = conn.execute(
                f'SELECT COUNT(*) FROM "{t}" WHERE timestamp >= ? AND timestamp <= ?',
                (win_s.isoformat(), win_e.isoformat())).fetchone()[0]
            if n:
                return True
        return False
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
