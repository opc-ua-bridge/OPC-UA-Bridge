# -*- coding: utf-8 -*-
"""
磺化釜电机周度健康度分析（2026-10-20 建立）
Author: WorkBuddy SRE

用途：直接从 SQLite 原始历史数据分析 IIAS_05A102~05A111 共 10 台磺化釜电机健康度，
     生成 HTML 报告。**不依赖 motor_predictive_maintenance_report_v2.py 的输出逻辑**
     （用户 2026-10-20 明确：现有预测性维护报告意义不大，不再参考）。

用法：
    D:/opcua_venv/Scripts/python.exe scripts/motor_health_weekly.py

输出：reports/motor_health_weekly_YYYYMMDD_HHMMSS.html（带时间戳，不进 git）

判据说明（透明可审）：
  - 电流漂移：|Δ稳态均值/基线| <2% 正常 / 2~5% 关注 / >5% 预警
  - 波动增长：标准差增幅 <10% 正常 / 10~30% 关注 / >30% 预警
  - 负载率  ：30~95% 正常 / >95% 超载预警 / <30% 低效关注
  - 报警趋势：后 1/3 时段 ERR 频率 > 前 1/3 的 1.5 倍 → 预警
  - 冲击趋势：峭度后段较前段 +15% 关注 / +30% 预警（峭度上升 = 冲击成分增加）
  - 冲击形状：|偏度|>1 且峭度>5 → 关注

稳态段定义（关键，踩过两次坑）：
  按「分钟桶筛工况」——整分钟内 min ≥ 0.8M 且 max ≤ 1.6M（M = 该机运行段中位数）则整桶保留。
  不用固定 12~20A（低电流机组会被切左尾 → 假性右偏）；
  也不用 中位数±3×MAD 这类幅值窗口（必然削尾 → 峭度被钳死，实测 10 台全 = 2.9）。
  峭度按日计算后取日中位数，代表典型工况；同时看前后 1/3 段的趋势。
"""

import os
import re
import sys
import time
import sqlite3
from datetime import datetime
from pathlib import Path

import numpy as np

# ── 配置 ─────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "data" / "history.db"
REPORT_DIR = BASE_DIR / "reports"

# 10 台磺化釜电机（位号段 05A102 ~ 05A111）
MOTOR_IDS = [f"05A1{n:02d}" for n in range(2, 12)]   # 05A102 ... 05A111

# 铭牌参数：11kW / 380V 三相异步，额定电流按 cosφ=0.85、η=0.88 估算
RATED_KW = 11.0
RATED_VOLT = 380.0
POWER_FACTOR = 0.85
EFFICIENCY = 0.88
RATED_CURRENT = RATED_KW * 1000 / (3 ** 0.5 * RATED_VOLT * POWER_FACTOR * EFFICIENCY)  # ≈22.3A

# 停机阈值（A）：<1A 视为停机；运行段 = value > 1A
STOP_MAX = 1.0
# 稳态窗口不再用固定区间（各电机工况不同），改为按自身分布自适应，见 analyze_motor()


def safe_table(node_id: str) -> str:
    """NodeID → SQLite 表名（与 src/storage 一致）"""
    return "h_" + node_id.replace("=", "_eq_").replace(";", "_sc_").replace(".", "_dot_")


def find_table(cur, short_name: str):
    """按位号短名匹配实际表名。

    库里表名带 ns=1;s= 前缀（如 h_ns_eq_1_sc_s_eq_IIAS_05A102_dot_PV），
    位号短名 IIAS_05A102.PV → 主体 IIAS_05A102_dot_PV，用后缀 LIKE 匹配。
    """
    body = short_name.replace(".", "_dot_")
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE ?",
                (f"%{body}",))
    for (t,) in cur.fetchall():
        if t.endswith(body):
            return t
    return None


def _merge(items, M):
    """把 [(n, s1, s2, s3, s4)] 合并成中心矩统计。

    s_k 是相对偏移 M 的 k 阶原点矩之和（在 SQL 里用 SUM((value-M)^k) 得到），
    这样量级小、避免大数相减的精度灾难。返回 mean/sd/skew/kurt。
    """
    N = sum(i[0] for i in items)
    if N <= 0:
        return None
    a1 = sum(i[1] for i in items) / N
    a2 = sum(i[2] for i in items) / N
    a3 = sum(i[3] for i in items) / N
    a4 = sum(i[4] for i in items) / N
    m2 = max(a2 - a1 * a1, 0.0)
    m3 = a3 - 3 * a1 * a2 + 2 * a1 ** 3
    m4 = a4 - 4 * a1 * a3 + 6 * a1 * a1 * a2 - 3 * a1 ** 4
    return {
        "n": N, "mean": M + a1, "sd": m2 ** 0.5,
        "skew": (m3 / m2 ** 1.5) if m2 > 1e-12 else 0.0,
        "kurt": (m4 / (m2 * m2)) if m2 > 1e-12 else 0.0,
    }


def analyze_motor(cur, motor: str):
    """分析单台电机，返回指标字典；表不存在则返回 None"""
    pv_t = find_table(cur, f"IIAS_{motor}.PV")
    if pv_t is None:
        return None

    res = {"motor": motor, "table": pv_t}

    # ── 基础：时间跨度、样本数、数据质量 ──
    cur.execute(f'SELECT MIN(timestamp), MAX(timestamp), COUNT(*) FROM "{pv_t}"')
    tmin, tmax, n = cur.fetchone()
    res.update(tmin=tmin, tmax=tmax, samples=n)

    cur.execute(f'SELECT quality, COUNT(*) FROM "{pv_t}" GROUP BY quality ORDER BY 2 DESC LIMIT 3')
    res["quality"] = cur.fetchall()

    # ── ① 运行段中位数 M（抽样估计，仅用作偏移基准与工况筛选基准）──
    cur.execute(f'SELECT COUNT(*) FROM "{pv_t}" WHERE value > {STOP_MAX}')
    run_total = cur.fetchone()[0] or 0
    stride = max(1, run_total // 400_000)
    cur.execute(f'SELECT value FROM "{pv_t}" WHERE value > {STOP_MAX} '
                f'AND (id % {stride}) = 0 LIMIT 400000')
    run_v = np.fromiter((r[0] for r in cur.fetchall()), dtype=np.float64)
    if len(run_v) < 1000:
        return None
    M = float(np.median(run_v))
    res.update(run_total=run_total, median=M)

    # ── ② 分钟桶聚合（一次全表扫描，之后全部在内存里合并，不再查库）──
    #    为什么不用「电流幅值窗口」筛稳态：幅值窗口必然削尾，而峭度的诊断价值
    #    全在尾部（轴承早期故障 = 偶发冲击脉冲撑出的重尾）。削尾后峭度会被钳死
    #    在截断分布的理论值上（实测 10 台全部 = 2.9，完全失去区分度）。
    #    改用「工况筛选」：以整分钟为单位，只要该分钟没有停机过渡（min 够高）
    #    也没有启动尖峰（max 不过分高），就整桶保留 —— 保留真实波动与冲击。
    #    桶范围 [0.8M, 1.6M] 只切掉启停斜坡与启动浪涌，不碰正常尾部。
    b_lo, b_hi = 0.8 * M, 1.6 * M
    res.update(bucket_lo=b_lo, bucket_hi=b_hi)
    # 注意：这里**不能**加 WHERE value>1 过滤停机点。否则整分钟停机的桶会消失，
    # 桶序列里看不到停机段，启停状态跳变就计不出来（实测导致启停次数从 ~200 掉到 18）。
    # 改为全表聚合，用 CASE 只在矩计算里排除停机点，mn 仍保留真实最小值用于工况判断。
    cur.execute(f"""
    SELECT substr(timestamp,1,16) b, COUNT(*) n_all,
       SUM(CASE WHEN value>{STOP_MAX} THEN 1 ELSE 0 END) n_run,
       SUM(CASE WHEN value>{STOP_MAX} THEN value-{M:.6f} ELSE 0 END) s1,
       SUM(CASE WHEN value>{STOP_MAX} THEN (value-{M:.6f})*(value-{M:.6f}) ELSE 0 END) s2,
       SUM(CASE WHEN value>{STOP_MAX} THEN (value-{M:.6f})*(value-{M:.6f})*(value-{M:.6f}) ELSE 0 END) s3,
       SUM(CASE WHEN value>{STOP_MAX} THEN (value-{M:.6f})*(value-{M:.6f})*(value-{M:.6f})*(value-{M:.6f}) ELSE 0 END) s4,
       MIN(value) mn, MAX(value) mx
    FROM "{pv_t}" GROUP BY b""")
    buckets = cur.fetchall()
    if not buckets:
        return None
    res["bucket_all"] = len(buckets)

    # mn >= b_lo 蕴含"该分钟无停机点"，故 n_run == n_all；再加尖峰上限约束
    clean = [b for b in buckets if b[2] >= 10 and b[7] >= b_lo and b[8] <= b_hi]
    res["bucket_clean"] = len(clean)
    res["clean_rate"] = len(clean) / len(buckets) * 100 if buckets else 0
    if not clean:
        return None

    # ── ③ 启停次数（桶序列状态跳变，无需再扫全表）──
    starts, prev_run = 0, False
    for b in sorted(buckets, key=lambda x: x[0]):
        run = b[7] >= b_lo
        if run and not prev_run:
            starts += 1
        prev_run = run
    res["start_count"] = starts

    # ── ④ 按日合并矩 → 日均值/SD/偏度/峭度 ──
    day_acc = {}
    for b, n_all, n_run, s1, s2, s3, s4, mn, mx in clean:
        d = b[:10]
        acc = day_acc.setdefault(d, [0, 0.0, 0.0, 0.0, 0.0])
        acc[0] += n_run
        acc[1] += s1 or 0.0
        acc[2] += s2 or 0.0
        acc[3] += s3 or 0.0
        acc[4] += s4 or 0.0
    daily = []
    for d in sorted(day_acc):
        st = _merge([tuple(day_acc[d])], M)
        if st and st["n"] >= 5000:      # 该日有效样本太少则不参与
            daily.append({"d": d, "mean": round(st["mean"], 3), "sd": round(st["sd"], 3),
                          "skew": round(st["skew"], 3), "kurt": round(st["kurt"], 2)})
    res["daily"] = daily
    if not daily:
        return None

    # ── ⑤ 全局：日偏度/日峭度取中位数（典型工况代表，抗个别异常日）──
    allst = _merge([tuple(day_acc[d]) for d in day_acc], M)
    res.update(steady_n=allst["n"], steady_mean=allst["mean"], steady_sd=allst["sd"],
               skewness=float(np.median([x["skew"] for x in daily])),
               kurtosis=float(np.median([x["kurt"] for x in daily])),
               kurt_p90=float(np.percentile([x["kurt"] for x in daily], 90)))
    # 峭度时间趋势：后 1/3 日 vs 前 1/3 日的中位数
    k = max(1, len(daily) // 3)
    res["kurt_first"] = float(np.median([x["kurt"] for x in daily[:k]]))
    res["kurt_last"] = float(np.median([x["kurt"] for x in daily[-k:]]))

    # ── ⑥ 月度（按日前 7 字符再合并）──
    mon_acc = {}
    for d, acc in day_acc.items():
        mm = d[:7]
        tgt = mon_acc.setdefault(mm, [0, 0.0, 0.0, 0.0, 0.0])
        for i in range(5):
            tgt[i] += acc[i]
    monthly = []
    for mm in sorted(mon_acc):
        st = _merge([tuple(mon_acc[mm])], M)
        if st and st["n"] >= 10000:
            monthly.append({"month": mm, "n": st["n"],
                            "run_mean": st["mean"], "run_sd": st["sd"]})
    res["monthly"] = monthly

    # ── 故障信号 ERR ──
    err_t = find_table(cur, f"IIAS_{motor}.ERR")
    res["err_total"] = 0
    res["err_alarm"] = 0
    res["err_recent_ratio"] = None
    if err_t:
        cur.execute(f'SELECT COUNT(*), SUM(CASE WHEN value=1 THEN 1 ELSE 0 END) FROM "{err_t}"')
        tot, alm = cur.fetchone()
        res["err_total"], res["err_alarm"] = tot or 0, alm or 0
        if alm:
            cur.execute(f"""SELECT MIN(timestamp), MAX(timestamp) FROM "{err_t}" WHERE value=1""")
            e0, e1 = cur.fetchone()
            try:
                from datetime import datetime as _dt
                a, b = _dt.fromisoformat(e0), _dt.fromisoformat(e1)
                mid = a + (b - a) / 3 * 2
                cur.execute(f'SELECT COUNT(*) FROM "{err_t}" WHERE value=1 AND timestamp>=?',
                            (mid.isoformat(),))
                late = cur.fetchone()[0]
                res["err_recent_ratio"] = (late / alm) if alm else 0
            except Exception:
                pass

    # ── 转速（参考）──
    zzt_t = find_table(cur, f"ZZT_{motor}Z01.VALUE")
    res["rpm"] = None
    if zzt_t:
        cur.execute(f'SELECT AVG(value), MIN(value), MAX(value) FROM "{zzt_t}" WHERE value>0')
        r = cur.fetchone()
        if r and r[0]:
            res["rpm"] = {"avg": round(r[0], 1), "min": round(r[1], 1), "max": round(r[2], 1)}

    return res


def judge(r):
    """按透明规则评级，返回 (等级, 理由列表)"""
    if not r or not r.get("monthly"):
        return "无数据", ["表不存在或无有效数据"]

    reasons, level = [], "健康"
    m = r["monthly"]
    # 基线与现值均取前/后 2 个月的均值（≥4 个月时），避免单月噪声主导
    k = 2 if len(m) >= 4 else 1
    base_mean = sum(x["run_mean"] for x in m[:k]) / k
    base_sd = sum(x["run_sd"] for x in m[:k]) / k
    last_mean = sum(x["run_mean"] for x in m[-k:]) / k
    last_sd = sum(x["run_sd"] for x in m[-k:]) / k
    r["base_mean"], r["last_mean"] = base_mean, last_mean

    # 1) 电流漂移
    drift = (last_mean - base_mean) / base_mean * 100 if base_mean else 0
    if abs(drift) >= 5:
        level, _ = "预警", reasons.append(f"电流比头一个月 {drift:+.2f}%，明显变了，建议检查")
    elif abs(drift) >= 2:
        if level == "健康": level = "关注"
        reasons.append(f"电流比头一个月 {drift:+.2f}%，下期重点看")
    else:
        reasons.append(f"电流比头一个月 {drift:+.2f}%，基本没变")

    # 2) 波动增长
    if base_sd:
        sd_growth = (last_sd - base_sd) / base_sd * 100
        if sd_growth >= 30:
            level = "预警"; reasons.append(f"电流波动变大 {sd_growth:+.1f}%，抖得厉害，建议检查")
        elif sd_growth >= 10:
            if level == "健康": level = "关注"
            reasons.append(f"电流波动变大 {sd_growth:+.1f}%，下期重点看")
        else:
            reasons.append(f"电流波动变化 {sd_growth:+.1f}%，没变大")

    # 3) 负载率
    if r.get("steady_mean"):
        load = r["steady_mean"] / RATED_CURRENT * 100
        r["load_rate"] = load
        if load > 95:
            level = "预警"; reasons.append(f"负载率 {load:.0f}%，超载了")
        elif load < 30:
            if level == "健康": level = "关注"
            reasons.append(f"负载率 {load:.0f}%，长期太轻松")
        else:
            reasons.append(f"负载率 {load:.0f}%，不轻不重")

    # 4) 报警趋势
    rr = r.get("err_recent_ratio")
    if rr is not None and rr > 0.5:
        level = "预警"
        reasons.append(f"故障报警 {r['err_alarm']} 次，其中 {rr*100:.0f}% 集中在最近这一段，越来越频繁")
    elif r.get("err_alarm"):
        reasons.append(f"故障报警 {r['err_alarm']} 次，分散在各时段，没变频繁")

    # 5) 冲击特征：峭度（尾部厚重程度）+ 偏度（不对称方向）
    #    高斯背景 = 3；电流信号本身非高斯，绝对值高不代表故障，
    #    真正的劣化信号是"峭度随时间上升"，所以趋势比绝对值更关键。
    sk, ku = r.get("skewness"), r.get("kurtosis")
    kf, kl = r.get("kurt_first"), r.get("kurt_last")
    if kf and kl and kf > 0:
        kd = (kl - kf) / kf * 100
        r["kurt_drift"] = kd
        if kd >= 30:
            level = "预警"
            reasons.append(f"冲击成分 {kf:.1f} → {kl:.1f}，后段升高 {kd:.0f}%，建议检查")
        elif kd >= 15:
            if level == "健康": level = "关注"
            reasons.append(f"冲击成分 {kf:.1f} → {kl:.1f}，后段升高 {kd:.0f}%，下期重点看")
        else:
            reasons.append(f"冲击成分 {kf:.1f} → {kl:.1f}，前后持平")
    # 偏度只在真正异常时才单独提，正常时不必占用读者注意力
    if sk is not None and abs(sk) > 1 and ku is not None and ku > 5:
        if level == "健康": level = "关注"
        reasons.append(f"电流分布明显偏一边（偏度 {sk:+.2f}、冲击 {ku:.1f}），建议查机械")

    return level, reasons


def build_html(results, elapsed):
    ts = datetime.now()
    rows_html, charts = [], []
    healthy = attention = warning = nodata = 0

    for r in results:
        if not r:
            continue
        level, reasons = judge(r)
        r["level"] = level
        if level == "健康": healthy += 1
        elif level == "关注": attention += 1
        elif level == "预警": warning += 1
        else: nodata += 1

        color = {"健康": "#2e7d32", "关注": "#b26a00", "预警": "#c62828"}.get(level, "#888")
        bg = {"健康": "#eaf3de", "关注": "#faeeda", "预警": "#fcebeb"}.get(level, "#f1efe8")

        m = r["monthly"]
        mean_now = m[-1]["run_mean"] if m else 0
        sd_now = m[-1]["run_sd"] if m else 0
        load = r.get("load_rate")
        span = f'{str(r.get("tmin"))[:10]} ~ {str(r.get("tmax"))[:10]}'

        rows_html.append(f"""
<tr>
  <td style="font-weight:500;">IIAS_{r['motor']}.PV</td>
  <td><span style="background:{bg};color:{color};padding:2px 8px;border-radius:4px;font-size:12px;">{level}</span></td>
  <td>{mean_now:.3f}</td>
  <td>{f'{load:.0f}%' if load else '—'}</td>
  <td>{sd_now:.3f}</td>
  <td>{r.get('start_count') if r.get('start_count') is not None else '—'}</td>
  <td>{r.get('err_alarm', 0)}</td>
  <td>{f"{r['kurtosis']:.1f}" if r.get('kurtosis') is not None else '—'}</td>
  <td style="font-size:11px;color:#666;">{span}</td>
</tr>""")

        # 每台电机的理由 + 迷你趋势数据
        reason_html = "".join(f"<li style='margin:2px 0;'>{x}</li>" for x in reasons)
        daily = r.get("daily", [])
        charts.append({"id": f"c_{r['motor']}", "motor": r["motor"],
                       "labels": [d["d"] for d in daily],
                       "means": [d["mean"] for d in daily],
                       "reasons": reason_html, "level": level,
                       "lo": r.get("bucket_lo", 0), "hi": r.get("bucket_hi", 0),
                       "cr": r.get("clean_rate", 0)})

    chart_blocks = []
    for c in charts:
        if not c["means"]:
            continue
        chart_blocks.append(f"""
<div style="border:0.5px solid #e5e5e5;border-radius:8px;padding:12px 16px;margin:12px 0;">
  <div style="font-weight:500;font-size:14px;margin-bottom:6px;">IIAS_{c['motor']}.PV 每天的平均电流（A）</div>
  <div style="position:relative;width:100%;height:180px;">
    <canvas id="{c['id']}" role="img" aria-label="IIAS {c['motor']} 稳态电流日趋势">电流趋势图</canvas>
  </div>
  <ul style="font-size:12px;color:#555;margin:8px 0 0;padding-left:18px;">{c['reasons']}</ul>
</div>""")

    chart_js = "\n".join(
        f"""new Chart(document.getElementById('{c["id"]}'),{{type:'line',
  data:{{labels:{c["labels"]!r},datasets:[{{data:{c["means"]!r},borderColor:'#378ADD',borderWidth:1.5,pointRadius:0,tension:0.2}}]}},
  options:{{responsive:true,maintainAspectRatio:false,plugins:{{legend:{{display:false}}}},
    scales:{{y:{{ticks:{{font:{{size:10}}}}}},x:{{ticks:{{font:{{size:9}},maxTicksLimit:12,autoSkip:true}}}}}}}}}});"""
        for c in charts if c["means"])

    total = len(results)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>磺化釜电机周度健康度报告 {ts:%Y-%m-%d}</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<style>
body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;margin:0;padding:24px;background:#fafaf8;color:#222;}}
h1{{font-size:18px;font-weight:500;margin:0 0 4px;}}
h2{{font-size:15px;font-weight:500;margin:24px 0 8px;}}
.sub{{color:#666;font-size:12px;margin-bottom:16px;}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:12px;}}
th{{background:#f1efe8;text-align:left;padding:8px;font-weight:500;border:0.5px solid #ddd;}}
td{{padding:8px;border:0.5px solid #eee;}}
.card{{background:#fff;border:0.5px solid #e5e5e5;border-radius:8px;padding:12px 16px;margin:12px 0;}}
.kv{{display:flex;gap:24px;flex-wrap:wrap;font-size:13px;}}
</style></head><body>
<h1>磺化釜电机周度健康度报告</h1>
<div class="sub">生成时间 {ts:%Y-%m-%d %H:%M:%S} ｜ 共 {total} 台 ｜ 数据取数据库里的全部历史记录 ｜ 额定电流 {RATED_CURRENT:.1f}A（{RATED_KW:.0f}kW / {RATED_VOLT:.0f}V 推算）</div>

<div class="card kv">
  <span>健康 <b style="color:#2e7d32;">{healthy}</b> 台</span>
  <span>关注 <b style="color:#b26a00;">{attention}</b> 台</span>
  <span>预警 <b style="color:#c62828;">{warning}</b> 台</span>
  <span>无数据 {nodata} 台</span>
</div>

<h2>总览</h2>
<table>
<tr><th>电机</th><th>评级</th><th>稳态电流 (A)</th><th>负载率</th><th>波动幅度 (A)</th><th>启停 (次)</th><th>故障报警 (次)</th><th>冲击成分</th><th>数据跨度</th></tr>
{''.join(rows_html)}
</table>

<h2>逐台趋势与判读依据</h2>
{''.join(chart_blocks)}

<div class="sub" style="margin-top:20px;">
<h2>怎么看这份报告</h2>
<div class="card">
  <ul style="font-size:13px;line-height:1.9;margin:0;padding-left:20px;">
    <li><b style="color:#2e7d32;">健康</b>：各项指标都在正常范围，按现有节奏继续运行</li>
    <li><b style="color:#b26a00;">关注</b>：某项指标开始偏离，暂不影响运行，下期重点看它</li>
    <li><b style="color:#c62828;">预警</b>：某项指标明显恶化，建议安排检查</li>
  </ul>
</div>

<table style="margin-top:12px;">
<tr><th>看什么</th><th>正常</th><th>关注</th><th>预警</th></tr>
<tr><td>电流是不是慢慢变了</td><td>和头一个月比，差不到 2%</td><td>差 2%~5%</td><td>差超过 5%</td></tr>
<tr><td>电流波动是不是变大了</td><td>波动幅度变化不到 10%</td><td>变大 10%~30%</td><td>变大超过 30%</td></tr>
<tr><td>干活重不重<br><span style="color:#888;font-size:11px;">额定 22.3A（11kW / 380V 推算）</span></td>
    <td>负载率 30%~95%</td><td>低于 30%，长期太轻松</td><td>高于 95%，超载</td></tr>
<tr><td>故障报警有没有变频繁</td><td>零星偶发、分散在各时段</td><td>—</td><td>报警集中到最近这一段</td></tr>
<tr><td>电流里的冲击是不是变多了<br><span style="color:#888;font-size:11px;">峭度：数值越高说明尖峰冲击越多</span></td>
    <td>前后段基本持平</td><td>后段比前段高 15% 以上</td><td>后段比前段高 30% 以上</td></tr>
</table>

<div class="sub" style="margin-top:14px;">
  <b>这份报告看不出来的</b>：现场只有电流、转速和故障信号，<b>没有振动和温度测点</b>。
  电气和负载侧的问题（过载、缺相、电流漂移、负载异常）这里能看出来；
  但轴承、齿轮这类机械的早期磨损，电流上往往没反应，<b>必须靠振动数据才能发现</b>。
</div>
</div>

<script>
{chart_js}
</script>
</body></html>"""


def main():
    t0 = time.time()
    if not DB_PATH.exists():
        print(f"[ERROR] 数据库不存在: {DB_PATH}")
        sys.exit(1)

    con = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True)
    cur = con.cursor()
    results = []
    for mid in MOTOR_IDS:
        try:
            r = analyze_motor(cur, mid)
        except Exception as e:
            print(f"  [{mid}] 分析失败: {e}")
            r = None
        results.append(r)
        if r:
            print(f"  [{mid}] 样本 {r['samples']:,} 条, 稳态均值 {r.get('steady_mean') or 0:.3f}A")
        else:
            print(f"  [{mid}] 无数据表，跳过")
    con.close()

    html = build_html(results, time.time() - t0)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"motor_health_weekly_{datetime.now():%Y%m%d_%H%M%S}.html"
    out.write_text(html, encoding="utf-8")
    print(f"\n[OK] 报告已生成: {out}")
    print(f"[OK] 耗时 {time.time()-t0:.0f}s")
    return str(out)


if __name__ == "__main__":
    main()
