# -*- coding: utf-8 -*-
"""
磺化釜电机周度健康度分析（2026-10-20 建立）
Author: WorkBuddy SRE

用途：直接从 SQLite 原始历史数据分析 config/motors.json 中登记的电机健康度，
     生成 HTML 报告。电机数量 / 编号 / 位号完全由配置决定，不再固定 10 台磺化釜。
     **不依赖 motor_predictive_maintenance_report_v2.py 的输出逻辑**
     （用户 2026-10-20 明确：现有预测性维护报告意义不大，不再参考）。

用法：
    D:/opcua_venv/Scripts/python.exe scripts/motor_health_weekly.py

输出：reports/motor_health_weekly_YYYYMMDD_HHMMSS.html（带时间戳，不进 git）

判据说明（透明可审，2026-12-05 定稿口径）：
  - 电流漂移：|Δ现值/基线| ＜2% 正常 / 2%~3.5% 轻微 / 3.5%~5% 中度 / ≥5% 严重（现值只取基线锁定日之后的窗口外数据）
  - 电流波动：增幅 ＜10% 正常 / 10%~20% 轻微 / 20%~30% 中度 / ≥30% 严重；收窄（负值）＜20% 正常 / 20%~30% 轻微 / 30%~40% 中度 / ≥40% 严重（异常平稳提示排查断轴/脱开/空转或信号卡滞）
  - 波动算法：先按 3×1.4826×MAD 剔除工况离群日再算加权 SD（天数≥10 启用、剔除后剩≥7 天）
  - 负载率  ：30~95% 正常 / >95% 超载预警 / <30% 低效关注
  - 启停次数：优先用运行信号(YL) 0→1 跳变；无运行信号数据时回退为电流幅值反推
  - 冲击趋势：峭度后段较前段 +15% 关注 / +30% 预警（峭度上升 = 冲击成分增加）
  - 稳态口径：运行确认满 5 分钟后开始采稳态数据（中断重新计时），停机段剔除、心跳值计入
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
import json
import sqlite3
import threading
import statistics
import html as _html_mod
from datetime import datetime
from pathlib import Path

import numpy as np

from motor_config import load_motor_config, motor_points, nameplate


def _esc(v) -> str:
    """HTML 转义（防存储型 XSS）：电机名/位号/测点名等来自上传 Excel，用户可控。

    报告为离线 HTML，所有进入 DOM 的用户可控文本必须过本函数。
    """
    return _html_mod.escape(str(v if v is not None else ""))

# ── 配置 ─────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parents[1]
DB_PATH = BASE_DIR / "data" / "history.db"
REPORT_DIR = BASE_DIR / "reports"

# 唯一电机清单：由 config/电机测点表.xlsx 导入生成 config/motors.json
MOTOR_CFG = load_motor_config()
MOTORS = MOTOR_CFG["motors"]
STOP_MAX = MOTOR_CFG["stopped_threshold_a"]

# ── 固定基线（2026-12-04 新增）───────────────────────────────
# 装机基线快照 config/motor_baseline.json（由 motor_baseline_tool.py 生成）。
# 存在时电流漂移/波动以固定基线为锚，不随 365 天滚动清理漂移；
# 缺文件或该电机未固化时回退原"月度序列前后段"相对切分（换厂新库自动走此路径）。
BASELINE_PATH = BASE_DIR / "config" / "motor_baseline.json"
_baseline_cache = None
_baseline_mtime = None    # 基线文件 mtime：变化即重读（服务进程长期驻留，
                          # 每日自动固化/看板重置写盘后无需重启即可生效）


def _migrate_entry(e: dict) -> dict:
    """旧格式 → v3 格式 {points:{code:条目}, ...}（2026-12-04 电机×测点基线）。

    v2：{current:{type,...}, history:[...]}（电流单测点）
    v1：{base_mean/baseline_start 平铺 + previous}
    迁移规则：v2 的 current 条目 → points["current"]（history 随条目走）。
    """
    if not isinstance(e, dict):
        return {"points": {}, "history": []}
    if "points" in e:
        return e
    # v2：current 条目 + 单层 history
    cur = e.get("current") or {}
    hist = e.get("history") or []
    if not cur and (e.get("base_mean") is not None or e.get("baseline_start")):
        # v1 平铺
        if e.get("base_mean") is not None:
            cur = {"type": "fixed", "base_mean": e["base_mean"],
                   "base_sd": e.get("base_sd"), "months": e.get("months") or {}}
        else:
            cur = {"type": "accumulating", "baseline_start": e["baseline_start"]}
        p = e.get("previous") or {}
        if p.get("base_mean") is not None:
            hist.append({"type": "fixed", "base_mean": p["base_mean"],
                         "base_sd": p.get("base_sd"), "months": p.get("months") or {},
                         "action": "重置前基线"})
        elif p.get("baseline_start"):
            hist.append({"type": "accumulating", "baseline_start": p["baseline_start"],
                         "action": "重置前基线起点"})
    points = {}
    if cur:
        points["current"] = {**cur, "history": list(hist)}
    return {"points": points, "history": list(hist)}


def load_baseline(force: bool = False) -> dict:
    """读基线文件 → {motor_id: {code: 测点基线条目}}（judge 按 code 取用）。

    测点条目形态：{"type":"fixed","base_mean",...,"months","history"}（装机固化）或
    {"type":"accumulating","baseline_start",...}（看板重置，从零累积）。
    该测点未固化/不存在 → 不含该 code，判据回退相对切分/绝对阈值。
    """
    global _baseline_cache, _baseline_mtime
    try:
        mtime = BASELINE_PATH.stat().st_mtime
    except OSError:
        mtime = None
    if _baseline_cache is None or force or mtime != _baseline_mtime:
        try:
            doc = json.loads(BASELINE_PATH.read_text(encoding="utf-8")) or {}
            out = {}
            for mid, e in (doc.get("motors") or {}).items():
                pts = _migrate_entry(e).get("points") or {}
                # 历史栈在条目内部，judge 只取判级字段
                out[mid] = {code: {kk: v for kk, v in pt.items() if kk != "history"}
                            for code, pt in pts.items() if pt}
            _baseline_cache = out
            _baseline_mtime = mtime
        except Exception:
            _baseline_cache = {}
    return _baseline_cache

# 测点 code -> 展示名（以 motors.json 的 kinds.label 为准；speed 是搅拌转速，不是电机转速）
KIND_CFG = MOTOR_CFG.get("kinds") or {}
CODE_CN = {v.get("code"): (v.get("label") or k)
           for k, v in KIND_CFG.items() if isinstance(v, dict)} or {
    "speed": "搅拌转速", "current": "电流", "frequency": "频率",
    "vibration": "振动", "temperature": "温度",
}
POINT_ORDER = ["speed", "current", "frequency", "vibration", "temperature"]
# 稳态窗口不再用固定区间（各电机工况不同），改为按自身分布自适应，见 analyze_motor()

# 多测点健康度经验阈值（独立于 motors.json，不会被导入脚本覆盖）。
# 电流仍走 judge_current 的现有 5 条规则，本阈值文件不参与电流判级。
THRESHOLDS_PATH = BASE_DIR / "config" / "health_thresholds.json"


def _load_thresholds():
    try:
        with THRESHOLDS_PATH.open(encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}  # 缺失/损坏 → 非电流测点全部跳过，报告与现状一致


THRESHOLDS = _load_thresholds()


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


def analyze_motor(cur, motor: dict):
    """分析单台电机，返回指标字典；表不存在则返回 None"""
    motor_id = motor["id"]
    stop_max = motor.get("stopped_threshold_a", STOP_MAX)
    pv_t = find_table(cur, motor["short_name"])

    # 通用信息（铭牌 + 其它测点趋势）对有无电流表都要带上，
    # 这样没有电流测点的电机也能在报告里展示其搅拌转速/振动/温度。
    plate = nameplate(motor)
    common = {
        "motor": motor_id, "label": motor.get("label", motor_id),
        "node": motor["short_name"],
        "nameplate": plate,
        "extra": extra_points_trend(cur, motor),
        "configured_points": sorted(motor_points(motor).keys()),
        "table": pv_t,
    }
    if motor.get("has_current") is False:
        common["no_current_point"] = True

    if pv_t is None:
        # 无电流表：保留最小结果，报告里显示"电流无数据"但其它测点照常展示
        common.update(rated_current=motor["rated_current_a"], samples=0,
                      monthly=[], daily=[], start_count=None,
                      err_alarm=0, kurtosis=None, quality=[])
        return common

    res = common
    res["rated_current"] = motor["rated_current_a"]

    # ── 基础：时间跨度、样本数、数据质量 ──
    cur.execute(f'SELECT MIN(timestamp), MAX(timestamp), COUNT(*) FROM "{pv_t}"')
    tmin, tmax, n = cur.fetchone()
    res.update(tmin=tmin, tmax=tmax, samples=n)

    cur.execute(f'SELECT quality, COUNT(*) FROM "{pv_t}" GROUP BY quality ORDER BY 2 DESC LIMIT 3')
    res["quality"] = cur.fetchall()

    # ── ① 运行段中位数 M（抽样估计，仅用作偏移基准与工况筛选基准）──
    cur.execute(f'SELECT COUNT(*) FROM "{pv_t}" WHERE value > {stop_max}')
    run_total = cur.fetchone()[0] or 0
    stride = max(1, run_total // 400_000)
    cur.execute(f'SELECT value FROM "{pv_t}" WHERE value > {stop_max} '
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
       SUM(CASE WHEN value>{stop_max} THEN 1 ELSE 0 END) n_run,
       SUM(CASE WHEN value>{stop_max} THEN value-{M:.6f} ELSE 0 END) s1,
       SUM(CASE WHEN value>{stop_max} THEN (value-{M:.6f})*(value-{M:.6f}) ELSE 0 END) s2,
       SUM(CASE WHEN value>{stop_max} THEN (value-{M:.6f})*(value-{M:.6f})*(value-{M:.6f}) ELSE 0 END) s3,
       SUM(CASE WHEN value>{stop_max} THEN (value-{M:.6f})*(value-{M:.6f})*(value-{M:.6f})*(value-{M:.6f}) ELSE 0 END) s4,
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

    # ── ③ 启停次数 ──
    # 优先用运行信号（YL，0=停 1=启）数真实的 0→1 跳变；该点位尚未落库时
    # 回退到原来的电流幅值反推（分钟桶状态跳变），保证报告一直有数。
    run_short = motor.get("run_short_name") or ""
    run_t = find_table(cur, run_short) if run_short else None
    starts = None
    if run_t:
        try:
            # 运行信号按时间排序，相邻两行 0→1 记一次启动；忽略无效采样。
            row = cur.execute(f"""
                SELECT COUNT(*) FROM (
                  SELECT value, LAG(value) OVER (ORDER BY timestamp) AS prev
                  FROM "{run_t}" WHERE value IN (0, 1)
                ) WHERE value = 1 AND (prev = 0 OR prev IS NULL)
            """).fetchone()
            n = row[0] if row else 0
            if n and n > 0:
                starts = int(n)
                res["start_source"] = "运行信号"
        except Exception:
            starts = None
    if starts is None:
        starts, prev_run = 0, False
        for b in sorted(buckets, key=lambda x: x[0]):
            run = b[7] >= b_lo
            if run and not prev_run:
                starts += 1
            prev_run = run
        res["start_source"] = "电流反推"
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
            daily.append({"d": d, "n": st["n"], "mean": round(st["mean"], 3),
                          "sd": round(st["sd"], 3),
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
    err_t = find_table(cur, motor["err_short_name"])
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

    # ── 搅拌转速（参考）──
    zzt_t = find_table(cur, motor["speed_short_name"]) if motor["speed_short_name"] else None
    res["rpm"] = None
    if zzt_t:
        cur.execute(f'SELECT AVG(value), MIN(value), MAX(value) FROM "{zzt_t}" WHERE value>0')
        r = cur.fetchone()
        if r and r[0]:
            res["rpm"] = {"avg": round(r[0], 1), "min": round(r[1], 1), "max": round(r[2], 1)}

    return res


def analyze_series(cur, short_name: str) -> dict:
    """通用测点时间序列分析：为多测点评级提供可供判定的指标。

    与电流不同量纲，故不做"运行段/停机筛选"（温度/振动/频率没有停机概念），
    直接对全量历史做 SQLite 侧按月聚合——Python 只接收"月"级行数，不拉明细，
    内存可控。产出与电流同构的 基线 vs 现值、漂移、波动，供 judge_series 使用。

    表不存在（尚未订阅/无历史）时 has_data=False，零成本返回。
    """
    out = {"has_data": False, "samples": 0}
    t = find_table(cur, short_name) if short_name else None
    if not t:
        return out
    try:
        # 只统计有效值 value>0：搅拌转速/温度/振动/频率的 0 与负值通常是停机/断线/无效
        # 采样（实测搅拌转速表约 40% 为 0，且曾出现整月全 0）。若不过滤，会把"停机段"
        # 算进均值，造成基线→现值 -100% 的假漂移、10 台全误报。与电流用
        # value>stop_max 筛运行段是同一种思路。
        cur.execute(f'SELECT MIN(timestamp), MAX(timestamp), COUNT(*) FROM "{t}" WHERE value > 0')
        tmin, tmax, n = cur.fetchone()
        out["samples"] = n or 0
        if not n:
            return out
        # 按月聚合：每月 sum / sumSq / count，用于在 Python 侧还原均值与标准差。
        cur.execute(
            f'SELECT substr(timestamp,1,7) mm, COUNT(*) n, '
            f'SUM(value) s1, SUM(value*value) s2, MIN(value) mn, MAX(value) mx '
            f'FROM "{t}" WHERE value > 0 GROUP BY substr(timestamp,1,7)')
        rows = cur.fetchall()
        if not rows:
            return out
        monthly = []
        for mm, mn_n, s1, s2, lo, hi in rows:
            if not mn_n:
                continue
            mean = (s1 or 0.0) / mn_n
            sd = max((s2 or 0.0) / mn_n - mean * mean, 0.0) ** 0.5
            monthly.append({"month": mm, "mean": round(mean, 4),
                            "sd": round(sd, 4), "min": lo, "max": hi})
        if not monthly:
            return out
        # 按日聚合：日期粒度基线窗口的「窗口外现值」需要（新口径全月份日序列，
        # 行数=有数据天数，量级几百行，内存可控）
        cur.execute(
            f'SELECT substr(timestamp,1,10) dd, COUNT(*) n, SUM(value) s1, '
            f'SUM(value*value) s2 FROM \"{t}\" WHERE value > 0 '
            f'GROUP BY substr(timestamp,1,10)')
        daily = []
        for dd, dn, ds1, ds2 in cur.fetchall():
            if not dn:
                continue
            dmean = (ds1 or 0.0) / dn
            dsd = max((ds2 or 0.0) / dn - dmean * dmean, 0.0) ** 0.5
            daily.append({"d": dd, "n": int(dn), "mean": round(dmean, 4),
                          "sd": round(dsd, 4)})
        out["daily"] = sorted(daily, key=lambda x: x["d"])
        k = 2 if len(monthly) >= 4 else 1  # 与电流 judge 同款：前后 k 月取均值抗噪声
        base_mean = sum(m["mean"] for m in monthly[:k]) / k
        last_mean = sum(m["mean"] for m in monthly[-k:]) / k
        base_sd = sum(m["sd"] for m in monthly[:k]) / k
        last_sd = sum(m["sd"] for m in monthly[-k:]) / k
        base_months = "、".join(str(m["month"]) for m in monthly[:k])
        last_months = "、".join(str(m["month"]) for m in monthly[-k:])
        out.update(
            has_data=True, monthly=monthly, tmin=tmin, tmax=tmax,
            base_months=base_months, last_months=last_months,
            overall_mean=round(sum(m["mean"] for m in monthly) / len(monthly), 4),
            overall_min=round(min(m["min"] for m in monthly), 4),
            overall_max=round(max(m["max"] for m in monthly), 4),
            base_mean=round(base_mean, 4), last_mean=round(last_mean, 4),
            drift_pct=round((last_mean - base_mean) / base_mean * 100, 2) if base_mean else None,
            sd_growth_pct=round((last_sd - base_sd) / base_sd * 100, 1) if base_sd else None,
        )
    except Exception:
        pass
    return out


def extra_points_trend(cur, motor: dict) -> dict:
    """通用测点趋势：遍历该电机除电流外的所有测点（搅拌转速/频率/振动/温度…）。

    每个有数据的测点挂 series（analyze_series 的时间序列指标），供 judge_series
    参与健康度评级；保留 avg/min/max 展示字段以兼容现有报告。表不存在（尚未
    订阅/无历史）时标记 data_status=无数据，报告显示『无数据』而非报错，且不
    参与评级。电流主分析完全不动，本函数只加字段。
    """
    out = {}
    points = motor_points(motor)
    for code, p in points.items():
        if code == "current":
            continue  # 电流已有完整的稳态/评级分析
        short = p.get("short_name") or ""
        item = {
            "label": p.get("label") or code,
            "code": code,
            "node": short,
            "unit": p.get("unit", ""),
            "configured": True,
            "avg": None, "min": None, "max": None, "samples": 0,
            "data_status": "无数据", "series": None,
        }
        s = analyze_series(cur, short)
        if s.get("has_data"):
            item["samples"] = s["samples"]
            item["avg"] = s["overall_mean"]
            item["min"] = s["overall_min"]
            item["max"] = s["overall_max"]
            item["data_status"] = "有数据"
            item["series"] = s
        out[code] = item
    return out


# ── 4 档量化分级（正常 / 轻微异常 / 中度异常 / 严重异常）──
# 严重档 = 原「预警」阈值，安全底线不后移；轻微/中度由原「关注」档中间劈开。
# 整机评级与理由标签统一走 4 档 4 色：正常→绿，轻微→黄，中度→橙，严重→红。
GRADE_NAMES = ("正常", "轻微异常", "中度异常", "严重异常")
LEVEL_RANK = {"正常": 0, "轻微异常": 1, "中度异常": 2, "严重异常": 3}
_GRADE_ACT = {"正常": "", "轻微异常": "，下期重点看", "中度异常": "，下期重点看", "严重异常": "，建议检查"}
GRADE_COLORS = {"正常": "#2e7d32", "轻微异常": "#b8860b", "中度异常": "#e65100", "严重异常": "#c62828", "无数据": "#888"}
GRADE_BG = {"正常": "#eaf3de", "轻微异常": "#faf3d9", "中度异常": "#fdebd8", "严重异常": "#fcebeb", "无数据": "#f1efe8"}


def _grade(value, edges, spans):
    """按 value 落入 [0,e0) / [e0,e1) / [e1,e2) / [e2,∞) 返回 (档名, 区间文本)。
    edges 为 3 个升序分界点，spans 为 4 个区间文本，与 GRADE_NAMES 一一对应。"""
    for i, e in enumerate(edges):
        if value < e:
            return GRADE_NAMES[i], spans[i]
    return GRADE_NAMES[3], spans[3]


def _raise_level(level, grade):
    """取更严重档：grade 比 level 严重则返回 grade，否则保持 level。"""
    return grade if LEVEL_RANK.get(grade, -1) > LEVEL_RANK.get(level, -1) else level


def _load_grade(load):
    """负载率双向 4 档：正常 30~95%；偏轻/偏重各再分 3 档。"""
    if 30 <= load <= 95:
        return "正常", "30%~95%"
    if 25 <= load < 30:
        return "轻微异常", "25%~30%"
    if 95 < load <= 100:
        return "轻微异常", "95%~100%"
    if 20 <= load < 25:
        return "中度异常", "20%~25%"
    if 100 < load <= 110:
        return "中度异常", "100%~110%"
    if load < 20:
        return "严重异常", "＜20%"
    return "严重异常", "＞110%"


def _steady_after_days(daily: list[dict], wend: str):
    """日期粒度基线窗口的「窗口外现值」（用户 2026-12-05 确认口径）。

    基线锁死精确到日（如 2026-10-20），窗口外 = 日期 > wend 的运行日。
    取法沿用用户规则：窗口外 ≤2 个自然月取全部日加权均值；>2 个自然月取
    最近 2 个自然月。加权合并均值/标准差（n 加权，非日均简单平均）。
    返回 (mean, sd, months_label)；无窗口外数据返回 None。
    """
    if not wend or len(str(wend)) != 10:
        return None                     # 非日期粒度（旧基线存月份），调用方走月粒度
    after = [d for d in (daily or []) if str(d.get("d", "")) > str(wend)]
    if not after:
        return None
    months = sorted({str(d["d"])[:7] for d in after})
    if len(months) > 2:
        keep = set(months[-2:])
        after = [d for d in after if str(d["d"])[:7] in keep]
        months = months[-2:]
    n_total = sum(d.get("n") or 0 for d in after)
    if not n_total:
        return None
    m = sum(d["mean"] * (d.get("n") or 0) for d in after) / n_total
    var = sum(((d.get("sd") or 0.0) ** 2 + d["mean"] ** 2) * (d.get("n") or 0)
              for d in after) / n_total
    sd = max(var - m * m, 0.0) ** 0.5
    return m, sd, "、".join(months)


def _robust_sd(daily: list[dict], wend: str):
    """窗口外日序列的稳健 SD（用户 2026-12-05 确认的 MAD 剔离群口径）。

    日均值偏离中位数超过 3×1.4826×MAD 的日子判为「工况离群日」——单日
    高/低负载日、停机半截日等真实工况变化（3σ 规则：58 天纯涨落预期超界
    0.16 个，超出即必然是真实异常）。剔除后用剩余日按样本数加权合并 SD。

    注意与文件头第 27 行教训的区别：那是【样本级】MAD 幅值窗口（削样本尾部
    → 峭度钳死）；本函数是【日均值级】——整天剔除、不动任何样本，峭度的
    日中位数不受影响，两者对象不同不冲突。

    保护条件：天数 ≥10 才启用；MAD>0；剔除后剩余 ≥7 天。
    返回 (sd, dropped_days, kept_n)；未启用/数据不足返回 None。
    """
    if not wend or len(str(wend)) != 10:
        return None
    after = [d for d in (daily or []) if str(d.get("d", "")) > str(wend)]
    months = sorted({str(d["d"])[:7] for d in after})
    if len(months) > 2:
        keep = set(months[-2:])
        after = [d for d in after if str(d["d"])[:7] in keep]
    if len(after) < 10:
        return None
    means = [d["mean"] for d in after]
    med = statistics.median(means)
    mad = statistics.median([abs(x - med) for x in means])
    if mad <= 0:
        return None
    th = 3 * 1.4826 * mad
    kept = [d for d in after if abs(d["mean"] - med) <= th]
    if len(kept) < 7:
        return None
    dropped = [d for d in after if abs(d["mean"] - med) > th]
    n_total = sum(d.get("n") or 0 for d in kept)
    if not n_total:
        return None
    m = sum(d["mean"] * (d.get("n") or 0) for d in kept) / n_total
    var = sum(((d.get("sd") or 0.0) ** 2 + d["mean"] ** 2) * (d.get("n") or 0)
              for d in kept) / n_total
    sd = max(var - m * m, 0.0) ** 0.5
    return sd, dropped, len(kept)


def judge_current(r, baseline: dict | None = None):
    """电流评级：漂移/波动/负载率/冲击四条，每条输出 4 档量化结论。

    baseline（config/motor_baseline.json 该电机的 current 条目）三种形态：
    ① {"type":"accumulating","baseline_start":"2026-12-04"} 基线重累积（看板"重置"
       产生）——只用起点之后的有效月，不足 2 个月漂移/波动不判级、显示"累积中"；
    ② {"type":"fixed","base_mean","base_sd","months"} 固定基线（装机固化）
       ——不随 365 天滚动清理漂移；
    ③ None 相对切分（原逻辑，换厂新库自动走此路径）。
    """
    if not r or not r.get("monthly"):
        return "无数据", ["表不存在或无有效数据"]

    reasons, level = [], "正常"
    m = r["monthly"]
    fixed = baseline or {}
    start = (fixed.get("baseline_start") or "")[:7]     # "2026-12-04" -> "2026-12"
    fixed_mean = fixed.get("base_mean")
    fixed_sd = fixed.get("base_sd")
    accumulating = bool(start)

    if accumulating:
        # 基线重累积模式（看板"重置"产生）：只认起点之后的有效月，
        # 起点前数据与大修/工艺改造前的旧工况相关，全部不再参与基线
        m_after = [x for x in m if x["month"] >= start]
        enough = len(m_after) >= 2
        k = 2 if len(m_after) >= 4 else 1
        base_mean = (sum(x["run_mean"] for x in m_after[:k]) / k) if enough else None
        base_sd = (sum(x["run_sd"] for x in m_after[:k]) / k) if enough else None
        last_mean = (sum(x["run_mean"] for x in m_after[-k:]) / k) if enough else None
        last_sd = (sum(x["run_sd"] for x in m_after[-k:]) / k) if enough else None
        base_months = "、".join(x["month"] for x in m_after[:k]) if enough else ""
        last_months = "、".join(x["month"] for x in m_after[-k:]) if enough else ""
        cmp_txt = (f"｜ 重置基线 {base_months}（{base_mean:.2f}A）→ 后段 {last_months}"
                   if enough else "")
    elif fixed_mean:
        # 固定基线模式：基线来自 motor_baseline.json（装机基线固化），
        # 原始数据被 365 天滚动清理不影响。
        # 现值只取基线窗口【之外】的数据（用户 2026-12-05 确认）：
        #   window_end = 基线锁死时的最后一个月；窗口外 ≤2 月取全部、>2 月取最近 2 月；
        #   无窗口外数据 → 不判漂移，标注"基线已建立，下期起判"。
        fixed_label = fixed.get("months_label") or (
            "、".join(fixed.get("months") or {}) if fixed.get("months") else "")
        wend = fixed.get("window_end") or (
            max((fixed.get("months") or {}).keys()) if fixed.get("months") else None)
        base_mean = fixed_mean
        base_sd = fixed_sd
        # 日期粒度（新自动固化的 window_end 为 YYYY-MM-DD）：窗口外 = 日期>锁定日，
        # 精确到日，同月剩余天数也参与判定（用户 2026-12-05 确认，全部测点统一）
        dayres = _steady_after_days(r.get("daily"), wend)
        if dayres:
            last_mean, last_sd, last_months = dayres
            cmp_txt = f"｜ 固定基线 {fixed_label}（{base_mean:.2f}A）→ 窗口外 {last_months}"
            enough = True
            k = 1
        else:
            # 月粒度（旧基线 window_end 存月份）：窗口外 = 月份>锁定月
            after = [x for x in m if (not wend or x["month"] > wend)]
            if len(after) > 2:
                after = after[-2:]
            if after:
                last_mean = sum(x["run_mean"] for x in after) / len(after)
                last_sd = sum(x["run_sd"] for x in after) / len(after)
                last_months = "、".join(str(x["month"]) for x in after)
                cmp_txt = f"｜ 固定基线 {fixed_label}（{base_mean:.2f}A）→ 窗口外 {last_months}"
                enough = True
            else:
                last_mean = base_mean
                last_sd = base_sd
                last_months = ""
                cmp_txt = f"｜ 固定基线 {fixed_label}（{base_mean:.2f}A）→ 窗口外暂无新数据"
                enough = False
            k = len(after) if after else 1
    else:
        # 相对切分模式（原逻辑）：基线与现值均取前/后 2 个月的均值（≥4 个月时），
        # 避免单月噪声主导
        k = 2 if len(m) >= 4 else 1
        base_mean = sum(x["run_mean"] for x in m[:k]) / k
        base_sd = sum(x["run_sd"] for x in m[:k]) / k
        base_months = "、".join(str(x["month"]) for x in m[:k])
        last_mean = sum(x["run_mean"] for x in m[-k:]) / k
        last_sd = sum(x["run_sd"] for x in m[-k:]) / k
        last_months = "、".join(str(x["month"]) for x in m[-k:])
        cmp_txt = f"｜ 前段基线 {base_months} → 后段 {last_months}"
        # 数据不足门禁：只有 1 个有效月时前后段是同一份数据，对比无意义，
        # 不能报 0.0% 判"稳定"。漂移/波动跳过判级，只给提示。
        enough = len(m) >= 2
    r["base_mean"], r["last_mean"] = base_mean, last_mean
    acc_note = (f"基线重累积中（自 {fixed['baseline_start']}，"
                f"已有 {len(m_after)} 个有效月，需 ≥2 个月）") if accumulating else ""

    # 固定基线但窗口外无新数据 → 统一标注"基线已建立，下期起判"
    fixed_no_window = bool(fixed_mean and not accumulating and not enough)
    base_note = "基线已建立，下期起判（窗口外暂无新数据）" if fixed_no_window else ""

    # 1) 电流漂移
    if fixed_no_window:
        reasons.append(f"电流漂移 {base_note}{cmp_txt}（正常）")
    elif accumulating and not enough:
        reasons.append(f"电流漂移 {acc_note}，暂不判级（正常）")
    else:
        drift = (last_mean - base_mean) / base_mean * 100 if base_mean else 0
        if not enough:
            reasons.append(f"电流漂移 仅 {len(m)} 个月有效数据，无法前后段对比（需 ≥2 个月）")
        else:
            grade, span = _grade(abs(drift), (2.0, 3.5, 5.0), ("|Δ|＜2%", "2%~3.5%", "3.5%~5%", "≥5%"))
            level = _raise_level(level, grade)
            reasons.append(f"电流漂移 {drift:+.2f}%（{grade}，{span}）{cmp_txt}{_GRADE_ACT[grade]}")

    # 2) 波动增长
    if fixed_no_window:
        reasons.append(f"电流波动 {base_note}（正常）")
    elif accumulating and not enough:
        reasons.append(f"电流波动 {acc_note}，暂不判级（正常）")
    elif not enough:
        reasons.append(f"电流波动 仅 {len(m)} 个月有效数据，无法前后段对比（需 ≥2 个月）")
    elif base_sd:
        # MAD 稳健口径（用户 2026-12-05 确认）：先剔工况离群日（单日高/低负载、
        # 停机半截日）再算 SD，避免工艺负荷变化被误判成"运行不稳定"。
        # 仅日期粒度固定基线启用（月粒度旧基线/相对切分维持原口径）。
        use_sd = last_sd
        drop_note = ""
        if fixed_mean:
            robust = _robust_sd(r.get("daily"), wend)
            if robust:
                use_sd, dropped, n_kept = robust
                if dropped:
                    names = "、".join(d["d"][5:] for d in dropped)
                    drop_note = f"（已剔 {len(dropped)} 个工况离群日：{names}，余 {n_kept} 天）"
        sd_growth = (use_sd - base_sd) / base_sd * 100
        if sd_growth >= 0:
            grade, span = _grade(sd_growth, (10.0, 20.0, 30.0), ("＜10%", "10%~20%", "20%~30%", "≥30%"))
            tail_note = ""
        else:
            # 负值（收窄）档位（用户 2026-12-05 确认：大幅收窄同样是问题——
            # 电流"过于死板"提示负载矩消失嫌疑（断轴/联轴器脱开/近似空转）
            # 或信号卡滞；均值暴跌由漂移判据兜底。档位比正值宽容 10 个百分点：
            # -20% 起步，小幅收窄（工艺较装机期平稳）不报警。
            a = -sd_growth
            if a < 20:
                grade, span = "正常", f"收窄 {a:.1f}%（＜20%，较装机期平稳）"
            elif a < 30:
                grade, span = "轻微异常", f"收窄 {a:.1f}%（20%~30%，异常平稳）"
            elif a < 40:
                grade, span = "中度异常", f"收窄 {a:.1f}%（30%~40%，异常平稳）"
            else:
                grade, span = "严重异常", f"收窄 {a:.1f}%（≥40%，异常平稳）"
            tail_note = ("｜ 异常平稳：排查负载矩是否消失（断轴/联轴器脱开/近似空转）"
                         "或信号卡滞，并核对均值漂移") if a >= 20 else ""
        level = _raise_level(level, grade)
        reasons.append(f"电流波动 {sd_growth:+.1f}%（{grade}，{span}）{tail_note}{drop_note}{cmp_txt}{_GRADE_ACT[grade]}")

    # 3) 负载率
    if r.get("steady_mean"):
        load = r["steady_mean"] / r["rated_current"] * 100
        r["load_rate"] = load
        grade, span = _load_grade(load)
        level = _raise_level(level, grade)
        reasons.append(f"负载率 {load:.0f}%（{grade}，{span}）{_GRADE_ACT[grade]}")

    # 4) 冲击特征：峭度（尾部厚重程度）+ 偏度（不对称方向）
    #    高斯背景 = 3；电流信号本身非高斯，绝对值高不代表故障，
    #    真正的劣化信号是"峭度随时间上升"，所以趋势比绝对值更关键。
    sk, ku = r.get("skewness"), r.get("kurtosis")
    kf, kl = r.get("kurt_first"), r.get("kurt_last")
    if kf and kl and kf > 0:
        kd = (kl - kf) / kf * 100
        r["kurt_drift"] = kd
        # 冲击按日序列前 1/3 vs 后 1/3 比较（不是月份），标出两段的具体日期区间
        ds = r.get("daily") or []
        dk = max(1, len(ds) // 3) if ds else 0
        if dk and len(ds) >= 2:
            first_span = f"{ds[0]['d']}～{ds[dk-1]['d']}"
            last_span = f"{ds[-dk]['d']}～{ds[-1]['d']}"
            kurt_cmp = f"｜ 前段基线 {first_span} → 后段 {last_span}"
        else:
            kurt_cmp = ""
        grade, span = _grade(kd, (15.0, 22.0, 30.0), ("＜15%", "15%~22%", "22%~30%", "≥30%"))
        level = _raise_level(level, grade)
        reasons.append(f"冲击成分 {kf:.1f} → {kl:.1f}，增幅 {kd:+.0f}%（{grade}，{span}）{kurt_cmp}{_GRADE_ACT[grade]}")
    # 偏度只在真正异常时才单独提，正常时不必占用读者注意力
    if sk is not None and abs(sk) > 1 and ku is not None and ku > 5:
        level = _raise_level(level, "中度异常")
        reasons.append(f"电流分布明显偏一边（偏度 {sk:+.2f}、冲击 {ku:.1f}），建议查机械")

    return level, reasons


# 兼容旧调用点：judge 现在是 judge_current 的别名。
# 综合评级统一走 judge_all（build_html 唯一调用点已切换）。
judge = judge_current


def judge_series(code, item, thr, baseline: dict | None = None):
    """单个非电流测点独立判级 → (level, reasons)；无数据/未启用 → None（自动跳过）。

    mode=absolute：比较 |现值 - baseline| 与 关注/预警 分界（振动/温度/频率）。
                    这类测点的"基准"是 thresholds 里的绝对参考值，不依赖历史数据，
                    365 天滚动清理不影响，无需固化。
    mode=relative：相对自身基线的漂移百分比（搅拌转速，防误报）。baseline 为该测点的
                    固定基线条目（type=fixed/accumulating）时以它为锚；None 时回退
                    月度序列前后段相对切分。
    判据取"后段月均 last_mean"而非历史最大值，避免单点尖峰误报。
    """
    if not thr or not thr.get("enabled", True):
        return None
    s = (item or {}).get("series") or {}
    # 无数据门禁：没有序列 / 样本不足 → 直接跳过，绝不改变整台评级
    if not s.get("has_data") or s.get("samples", 0) < thr.get("min_samples", 1):
        return None
    label = (item or {}).get("label") or code
    unit = thr.get("unit", "")
    bands = thr.get("bands") or {}
    # 配置里「关注」= 轻微异常起点，「预警」= 严重异常起点；中间档取二者中点。
    lo, hi = bands.get("关注"), bands.get("预警")
    if lo is None or hi is None:
        return None
    level, reasons = "正常", []

    if thr.get("mode", "absolute") == "relative":
        fixed = baseline or {}
        ftype = fixed.get("type")
        s_monthly = s.get("monthly") or []
        if ftype == "accumulating":
            # 基线重累积模式：只认起点之后的有效月
            start = (fixed.get("baseline_start") or "")[:7]
            m_after = [x for x in s_monthly if x["month"] >= start]
            if len(m_after) < 2:
                reasons.append(f"[{label}] 基线重累积中（自 {fixed.get('baseline_start')}，"
                               f"已有 {len(m_after)} 个有效月，需 ≥2 个月），暂不判级（正常）")
                return "正常", reasons
            k = 2 if len(m_after) >= 4 else 1
            base_mean = sum(x["mean"] for x in m_after[:k]) / k
            d = (sum(x["mean"] for x in m_after[-k:]) / k - base_mean) / base_mean * 100
            bm = "、".join(x["month"] for x in m_after[:k])
            lm = "、".join(x["month"] for x in m_after[-k:])
            cmp_txt = f"｜ 重置基线 {bm}（{base_mean:.1f}{unit}）→ 后段 {lm}"
            n_month = len(m_after)
        elif ftype == "fixed" and fixed.get("base_mean"):
            # 固定基线模式：锚点来自 motor_baseline.json，原始数据被清理不影响。
            # 现值只取基线窗口【之外】的数据（用户 2026-12-05 确认）：
            # window_end 日期粒度（新固化）→ 窗口外=日期>锁定日，同月剩余天数也参与；
            # 月粒度（旧基线）→ 窗口外=月份>锁定月。≤2 月全取、>2 取最近 2 月。
            B = fixed["base_mean"]
            wend = fixed.get("window_end") or (
                max((fixed.get("months") or {}).keys()) if fixed.get("months") else None)
            bm = fixed.get("months_label") or "、".join((fixed.get("months") or {}).keys())
            dayres = _steady_after_days(s.get("daily"), wend)
            if dayres:
                last_mean, _dsd, lm = dayres
                cmp_txt = f"｜ 固定基线 {bm}（{B:.1f}{unit}）→ 窗口外 {lm}"
            else:
                after = [x for x in s_monthly if (not wend or x["month"] > wend)]
                if len(after) > 2:
                    after = after[-2:]
                if not after:
                    return "正常", [f"[{label}] 基线已建立，下期起判（窗口外暂无新数据）"
                                    f"｜ 固定基线 {bm}（{B:.1f}{unit}）"]
                last_mean = sum(x["mean"] for x in after) / len(after)
                lm = "、".join(x["month"] for x in after)
                cmp_txt = f"｜ 固定基线 {bm}（{B:.1f}{unit}）→ 窗口外 {lm}"
            d = (last_mean - B) / B * 100
            n_month = len(s_monthly)
        else:
            # 相对切分（原逻辑）
            d = s.get("drift_pct")
            if d is None:
                return None
            bm, lm = s.get("base_months") or "", s.get("last_months") or ""
            cmp_txt = f"｜ 前段基线 {bm} → 后段 {lm}" if bm and lm else ""
            n_month = len(s_monthly)
        ad = abs(d)
        # 有效月份 < 2 时前后段是同一份数据，0% 是假象，不能判"稳定"
        # （固定基线模式不受此限：锚点是独立数值，1 个月数据即可判）
        if n_month < 2 and ftype is None:
            reasons.append(f"[{label}] 仅 {n_month} 个月有效数据，无法前后段对比（需 ≥2 个月）")
            return "无数据", reasons
        mid = (lo + hi) / 2
        grade, span = _grade(ad, (lo, mid, hi), (f"＜{lo:g}%", f"{lo:g}%~{mid:g}%", f"{mid:g}%~{hi:g}%", f"≥{hi:g}%"))
        level = _raise_level(level, grade)
        reasons.append(f"[{label}] 漂移 {d:+.1f}%（{grade}，{span}）{cmp_txt}{_GRADE_ACT[grade]}")
    else:
        # 绝对阈值（振动/温度/频率）：|现值 - 基准| 与分界比较 = 安全底线。
        # 用户 2026-12-05 确认：这三个测点【既跟标准比，也跟自己比】——
        # 若已固化基线，再追加一条"相对自身基线漂移"看走势、提前预防（预测性维护）。
        # 两条各自判级，取最差。
        v = s.get("last_mean")
        if v is None:
            return None
        base = thr.get("baseline") or 0.0
        dev = abs(v - base)
        mid = (lo + hi) / 2
        grade, span = _grade(dev, (lo, mid, hi), (f"＜{lo:g}{unit}", f"{lo:g}~{mid:g}{unit}", f"{mid:g}~{hi:g}{unit}", f"≥{hi:g}{unit}"))
        level = _raise_level(level, grade)
        reasons.append(f"[{label}] 现值 {v:g}{unit}，偏离标准 {dev:g}{unit}（{grade}，{span}）{_GRADE_ACT[grade]}")

        fixed = baseline or {}
        B = fixed.get("base_mean") if fixed.get("type") == "fixed" else None
        if B:
            # 相对漂移档位：读取各测点独立的 drift_bands（用户 2026-12-06 确认）。
            # 旧实现错误地把绝对阈值 bands（如振动 7.1mm/s）当成百分比 7.1% 用，
            # 导致振动涨 10% 就判严重、温度要涨 80% 才报警。现按测点分别配置：
            # 振动 10/30/50%、温度 5/10/20%、频率 0.5/1/2%（关注/预警为下界与上界，
            # 中度取中点）；相对测点(转速)仍用自身的 bands。缺失时退回 bands 兼容旧配置。
            db = thr.get("drift_bands") or {}
            dlo, dhi = db.get("关注", lo), db.get("预警", hi)
            dmid = db.get("中度") or (dlo + dhi) / 2   # 显式中度优先，否则取中点
            wend = fixed.get("window_end") or (
                max((fixed.get("months") or {}).keys()) if fixed.get("months") else None)
            bm = "、".join((fixed.get("months") or {}).keys())
            dayres = _steady_after_days(s.get("daily"), wend)
            if dayres:
                recent, _dsd, lm = dayres
                drift = (recent - B) / B * 100 if B else 0
                g2, sp2 = _grade(abs(drift), (dlo, dmid, dhi),
                                 (f"＜{dlo:g}%", f"{dlo:g}%~{dmid:g}%", f"{dmid:g}%~{dhi:g}%", f"≥{dhi:g}%"))
                level = _raise_level(level, g2)
                reasons.append(f"[{label}] 自身走势 {drift:+.1f}%（{g2}，{sp2}）"
                               f"｜ 固定基线 {bm}（{B:.1f}{unit}）→ 窗口外 {lm}{_GRADE_ACT[g2]}")
            else:
                after = [x for x in s_monthly if (not wend or x["month"] > wend)]
                if len(after) > 2:
                    after = after[-2:]
                if after:
                    recent = sum(x["mean"] for x in after) / len(after)
                    drift = (recent - B) / B * 100 if B else 0
                    lm = "、".join(x["month"] for x in after)
                    g2, sp2 = _grade(abs(drift), (dlo, dmid, dhi),
                                     (f"＜{dlo:g}%", f"{dlo:g}%~{dmid:g}%", f"{dmid:g}%~{dhi:g}%", f"≥{dhi:g}%"))
                    level = _raise_level(level, g2)
                    reasons.append(f"[{label}] 自身走势 {drift:+.1f}%（{g2}，{sp2}）"
                                   f"｜ 固定基线 {bm}（{B:.1f}{unit}）→ 窗口外 {lm}{_GRADE_ACT[g2]}")
                else:
                    reasons.append(f"[{label}] 自身走势：基线已建立，下期起判"
                                   f"（固定基线 {bm}（{B:.1f}{unit}），窗口外暂无新数据）")
    return level, reasons


def judge_all(r, thresholds=None, baseline: dict | None = None):
    """综合评级：电流 5 条规则 + 各测点独立判级 → 最差胜出。

    baseline = 该电机的测点基线字典 {code: 条目}（load_baseline().get(motor_id)）：
    "current" 给 judge_current，其余 code 给 judge_series。
    """
    thresholds = thresholds if thresholds is not None else THRESHOLDS
    baseline = baseline or {}
    cur_level, cur_reasons = judge_current(r, baseline.get("current"))
    reasons = list(cur_reasons)
    per_point = {"current": {"level": cur_level,
                             "reasons": cur_reasons,
                             "label": "电流"}}
    level = cur_level if cur_level in LEVEL_RANK else "无数据"

    for code, item in (r.get("extra") or {}).items():
        thr = thresholds.get(code)
        if not thr:                                     # 无阈值配置 → 忽略该测点
            continue
        result = judge_series(code, item, thr, baseline.get(code))
        if result is None:                              # 无数据/未启用 → 不参与评级
            per_point[code] = {"level": "无数据", "reasons": [], "label": item.get("label") or code}
            continue
        lv, rs = result
        per_point[code] = {"level": lv, "reasons": rs, "label": item.get("label") or code}
        reasons.extend(rs)
        if LEVEL_RANK.get(lv, -1) > LEVEL_RANK.get(level, -1):
            level = lv                                  # 最差胜出，只升不降

    r["point_judgements"] = per_point                   # 供报告层取用
    return level, reasons


def _color_reason(text):
    """给理由里的档位标签上色（正常/轻微异常/中度异常/严重异常）。"""
    for g in GRADE_NAMES:
        text = text.replace(f"（{g}，", f"（<span style='color:{GRADE_COLORS[g]};font-weight:500;'>{g}</span>，")
    return text


def build_html(results, elapsed):
    ts = datetime.now()
    rows_html, charts = [], []
    normal = mild = moderate = severe = nodata = 0

    for _ci, r in enumerate(results):
        if not r:
            continue
        level, reasons = judge_all(r, THRESHOLDS,
                                   baseline=load_baseline().get(r.get("motor")))
        r["level"] = level
        if level == "正常": normal += 1
        elif level == "轻微异常": mild += 1
        elif level == "中度异常": moderate += 1
        elif level == "严重异常": severe += 1
        else: nodata += 1

        color = GRADE_COLORS.get(level, "#888")
        bg = GRADE_BG.get(level, "#f1efe8")

        m = r["monthly"]
        mean_now = m[-1]["run_mean"] if m else 0
        sd_now = m[-1]["run_sd"] if m else 0
        load = r.get("load_rate")
        if r.get("tmin") and r.get("tmax"):
            span = f'{str(r["tmin"])[:10]} ~ {str(r["tmax"])[:10]}'
        else:
            span = "—"
        configured = "/".join(CODE_CN.get(c, c) for c in r.get("configured_points", []))

        # 逐测点评级小字（来自 judge_all 的 point_judgements）
        def _lv_color(lv):
            return GRADE_COLORS.get(lv, "#999")
        pj = r.get("point_judgements") or {}
        pj_bits = []
        for code in POINT_ORDER:
            if code not in pj:
                continue
            pv = pj[code]
            pj_bits.append(f'<span style="color:{_lv_color(pv["level"])};">'
                           f'{CODE_CN.get(code, code)}:{pv["level"]}</span>')
        pj_html = " / ".join(pj_bits) or "—"

        rows_html.append(f"""
<tr>
  <td style="font-weight:500;">{_esc(r.get('label', r['motor']))}<div style="font-size:10px;color:#888;font-weight:400;">{_esc(r.get('node', ''))}</div></td>
  <td><span style="background:{bg};color:{color};padding:2px 8px;border-radius:4px;font-size:12px;">{level}</span></td>
  <td style="font-size:11px;color:#555;">{configured or '—'}</td>
  <td style="font-size:11px;white-space:nowrap;">{pj_html}</td>
  <td>{mean_now:.3f}</td>
  <td>{f'{load:.0f}%' if load else '—'}</td>
  <td>{sd_now:.3f}</td>
  <td title="来源：{r.get('start_source', '电流反推')}">{r.get('start_count') if r.get('start_count') is not None else '—'}</td>
  <td>{f"{r['kurtosis']:.1f}" if r.get('kurtosis') is not None else '—'}</td>
  <td style="font-size:11px;color:#666;">{span}</td>
</tr>""")

        # 每台电机的理由 + 迷你趋势数据
        reason_html = "".join(f"<li style='margin:2px 0;'>{_color_reason(_esc(x))}</li>" for x in reasons)
        daily = r.get("daily", [])

        # 铭牌展示行（电流/电机额定转速/同步转速/频率），只做展示，不参与评级；
        # 注意：这里的额定转速是电机铭牌值，不是测点表里的搅拌转速。
        plate = r.get("nameplate") or {}
        plate_bits = []
        if plate.get("rated_current_a"):
            plate_bits.append(f"额定电流 {plate['rated_current_a']}A")
        if plate.get("rated_speed_rpm"):
            plate_bits.append(f"电机额定转速（铭牌，非搅拌转速） {plate['rated_speed_rpm']:g} r/min")
        if plate.get("sync_speed_rpm"):
            plate_bits.append(f"同步转速 {plate['sync_speed_rpm']} r/min（{plate.get('pole_count')}极 / {plate.get('rated_frequency_hz')}Hz）")
        plate_html = " ｜ ".join(plate_bits) or "未配置铭牌"

        # 其它测点评级与趋势表（搅拌转速/频率/振动/温度…），参与健康度评级（经验阈值）
        extra = r.get("extra") or {}
        pj = r.get("point_judgements") or {}
        extra_rows = []
        for code in POINT_ORDER:
            if code not in extra:
                continue
            e = extra[code]
            if e.get("avg") is not None:
                vals = (f"{e['avg']} / {e['min']} / {e['max']}",
                        f"{e['samples']:,}")
            else:
                vals = ("—", "0")
            pv = pj.get(code) or {}
            pj_lv = pv.get("level", "无数据")
            pj_txt = "；".join(_color_reason(x) for x in (pv.get("reasons") or [])) or "—"
            status = e.get("data_status", "无数据")
            extra_rows.append(
                f"<tr><td>{_esc(e['label'])}</td><td style='font-size:11px;color:#666;'>{_esc(e['node'])}</td>"
                f"<td><span style='color:{_lv_color(pj_lv)};font-size:11px;'>{pj_lv}</span></td>"
                f"<td style='font-size:11px;color:#555;'>{pj_txt}</td>"
                f"<td>{vals[0]}</td><td>{e['unit']}</td><td>{vals[1]}</td>"
                f"<td style='font-size:11px;color:#888;'>{status}</td></tr>")
        extra_table = ""
        if extra_rows:
            extra_table = (
                '<div style="margin-top:10px;font-size:12px;font-weight:500;">'
                '其它测点评级（参与评级 · 经验阈值待现场校准）</div>'
                '<table style="margin-top:4px;font-size:11px;">'
                '<tr><th>测点</th><th>位号</th><th>评级</th><th>触发原因</th>'
                '<th>均值/最小/最大</th><th>单位</th><th>样本数</th><th>数据状态</th></tr>'
                + "".join(extra_rows) + '</table>')

        # canvas id 用序号（电机名来自 Excel，用户可控——进 DOM id/JS 选择器有注入面）
        charts.append({"id": f"chart_{_ci}", "motor": r["motor"],
                       "node": r.get("node", r["motor"]),
                       "labels": [d["d"] for d in daily],
                       "means": [d["mean"] for d in daily],
                       "reasons": reason_html, "level": level,
                       "plate": plate_html, "extra_table": extra_table,
                       "lo": r.get("bucket_lo", 0), "hi": r.get("bucket_hi", 0),
                       "cr": r.get("clean_rate", 0)})

    chart_blocks = []
    for c in charts:
        chart_area = ""
        if c["means"]:
            chart_area = f"""
  <div style="font-weight:500;font-size:13px;margin:10px 0 6px;">电流日趋势（稳态均值 A）</div>
  <div style="position:relative;width:100%;height:180px;">
    <canvas id="{c['id']}" role="img" aria-label="{_esc(c.get('node', c['motor']))} 稳态电流日趋势">电流趋势图</canvas>
  </div>"""
        chart_blocks.append(f"""
<div style="border:0.5px solid #e5e5e5;border-radius:8px;padding:12px 16px;margin:12px 0;">
  <div style="font-weight:500;font-size:14px;margin-bottom:2px;">{_esc(c['motor'])} <span style="font-size:11px;color:#888;">{_esc(c.get('node', ''))}</span></div>
  <div style="font-size:11px;color:#666;">{c.get('plate', '')}</div>
  <ul style="font-size:12px;color:#555;margin:8px 0 0;padding-left:18px;">{c['reasons']}</ul>
  {chart_area}
  {c.get('extra_table', '')}
</div>""")

    chart_js = "\n".join(
        f"""new Chart(document.getElementById('{c["id"]}'),{{type:'line',
  data:{{labels:{c["labels"]!r},datasets:[{{data:{c["means"]!r},borderColor:'#378ADD',borderWidth:1.5,pointRadius:0,tension:0.2}}]}},
  options:{{responsive:true,maintainAspectRatio:false,plugins:{{legend:{{display:false}}}},
    scales:{{y:{{ticks:{{font:{{size:10}}}}}},x:{{ticks:{{font:{{size:9}},maxTicksLimit:12,autoSkip:true}}}}}}}}}});"""
        for c in charts if c["means"])

    # 动态生成「覆盖/未覆盖测点」文案，替代原先写死的"没有振动和温度测点"
    all_configured = set()
    all_extras = set()
    for r in results:
        if not r:
            continue
        all_configured.update(r.get("configured_points", []))
        for code, e in (r.get("extra") or {}).items():
            if e.get("avg") is not None:
                all_extras.add(code)
    configured_cn = "、".join(CODE_CN.get(c, c) for c in POINT_ORDER if c in all_configured) or "无"
    measured_cn = "、".join(CODE_CN.get(c, c) for c in POINT_ORDER if c in all_extras) or "无"
    absent = [CODE_CN.get(c, c) for c in POINT_ORDER if c not in all_configured]
    absent_cn = "、".join(absent) if absent else "无"
    coverage_html = (
        f"本批电机表格里配置的测点：<b>{configured_cn}</b>；"
        f"其中有历史数据、参与评级的：<b>{measured_cn}</b>；"
        f"表格未配置的测点：<b>{absent_cn}</b>（不会出现在本报告）。"
        f"逐台卡片上方仅展示<b>电流</b>日趋势曲线（稳态均值）；搅拌转速/频率/振动/温度不画趋势图，以表格列示判级结果与触发原因。"
        f"电流按现有透明规则评级；搅拌转速/频率/振动/温度按行业经验阈值<b>参与健康度评级</b>"
        f"（<b>经验值待现场校准</b>），整台取各测点最差档；无数据的测点自动跳过，不影响整台评级。"
    )

    total = len(results)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>电机周度健康度报告 {ts:%Y-%m-%d}</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<style>
body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;margin:0;padding:24px;background:#fafaf8;color:#222;}}
h1{{font-size:18px;font-weight:500;margin:0 0 4px;}}
h2{{font-size:15px;font-weight:500;margin:24px 0 8px;}}
.sub{{color:#374151;font-size:12px;margin-bottom:16px;}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:12px;}}
th{{background:#f1efe8;text-align:left;padding:8px;font-weight:500;border:0.5px solid #ddd;}}
td{{padding:8px;border:0.5px solid #eee;}}
.card{{background:#fff;border:0.5px solid #e5e5e5;border-radius:8px;padding:12px 16px;margin:12px 0;}}
.kv{{display:flex;gap:24px;flex-wrap:wrap;font-size:13px;}}
</style></head><body>
<h1>电机周度健康度报告</h1>
<div class="sub">生成时间 {ts:%Y-%m-%d %H:%M:%S} ｜ 共 {total} 台 ｜ 数据取数据库里的全部历史记录 ｜ 电机与测点来自 config/电机测点表.xlsx（经导入脚本生成 config/motors.json）<br>评级方式：电流按现有规则 + 其它测点按行业经验阈值，取最差档；非电流阈值为<b>经验值待现场校准</b></div>

<div class="card kv">
  <span>正常 <b style="color:#2e7d32;">{normal}</b> 台</span>
  <span>轻微异常 <b style="color:#b8860b;">{mild}</b> 台</span>
  <span>中度异常 <b style="color:#e65100;">{moderate}</b> 台</span>
  <span>严重异常 <b style="color:#c62828;">{severe}</b> 台</span>
  <span>无数据 {nodata} 台</span>
</div>

<h2>总览</h2>
<table>
<tr><th>电机</th><th>评级</th><th>已配置测点</th><th>各测点评级</th><th>稳态电流 (A)</th><th>负载率</th><th>波动幅度 (A)</th><th>启停 (次)</th><th>冲击成分</th><th>数据跨度</th></tr>
{''.join(rows_html)}
</table>

<h2>逐台趋势与判读依据</h2>
{''.join(chart_blocks)}

<div class="sub" style="margin-top:20px;">
<h2>怎么看这份报告</h2>
<div class="card">
  <ul style="font-size:13px;line-height:1.9;margin:0;padding-left:20px;">
    <li><b style="color:#2e7d32;">正常</b>：各项指标都在正常范围，按现有节奏继续运行</li>
    <li><b style="color:#b8860b;">轻微异常</b>：某项指标轻度偏离，暂不影响运行，下期重点看它</li>
    <li><b style="color:#e65100;">中度异常</b>：偏离较明显，需加强关注、缩短观察周期</li>
    <li><b style="color:#c62828;">严重异常</b>：指标明显恶化，建议安排检查</li>
  </ul>
</div>

<table style="margin-top:12px;">
<tr><th>看什么</th><th>正常</th><th>轻微异常</th><th>中度异常</th><th>严重异常</th></tr>
<tr><td>电流漂移 |Δ|<br><span style="color:#888;font-size:11px;">固定基线 vs 窗口外现值；取哪几个月见理由括号</span></td><td>＜2%</td><td>2%~3.5%</td><td>3.5%~5%</td><td>≥5%</td></tr>
<tr><td>电流波动增幅<br><span style="color:#888;font-size:11px;">变大：10% 起判，MAD 剔工况离群日后计算；变稳（负值）另见下方说明</span></td><td>＜10%</td><td>10%~20%</td><td>20%~30%</td><td>≥30%</td></tr>
<tr><td>电流波动收窄（负值）<br><span style="color:#888;font-size:11px;">电流异常平稳：排查负载矩消失（断轴/脱开/空转）或信号卡滞</span></td><td>收窄＜20%</td><td>收窄 20%~30%</td><td>收窄 30%~40%</td><td>收窄≥40%</td></tr>
<tr><td>负载率<br><span style="color:#888;font-size:11px;">负载率 = 稳态电流 / 铭牌额定电流</span></td><td>30%~95%</td><td>25%~30% 或 95%~100%</td><td>20%~25% 或 100%~110%</td><td>＜20% 或 ＞110%</td></tr>
<tr><td>冲击成分增幅（峭度）<br><span style="color:#888;font-size:11px;">前段/后段 = 按日期前 1/3 与后 1/3</span></td><td>＜15%</td><td>15%~22%</td><td>22%~30%</td><td>≥30%</td></tr>
</table>

<div class="sub" style="margin-top:10px;">下表为<b>安全底线（绝对阈值）</b>——跟行业标准比，行业经验默认值<strong>待现场校准</strong>；无数据的测点自动跳过，不影响整台评级。</div>
<table style="margin-top:4px;">
<tr><th>测点（安全底线）</th><th>正常</th><th>轻微异常</th><th>中度异常</th><th>严重异常</th></tr>
<tr><td>振动 (mm/s RMS，ISO 10816-3)</td><td>＜2.8</td><td>2.8~4.95</td><td>4.95~7.1</td><td>≥7.1</td></tr>
<tr><td>轴承温度 (℃)</td><td>＜80</td><td>80~87.5</td><td>87.5~95</td><td>≥95</td></tr>
<tr><td>频率 (Hz，基准 50)</td><td>偏差＜0.2</td><td>0.2~0.35</td><td>0.35~0.5</td><td>≥0.5</td></tr>
</table>

<div class="sub" style="margin-top:12px;">下表为<b>自身走势（相对固化基线的漂移 %）</b>——跟自己的装机基线比，提前预警；漂移 = (窗口外现值 − 基线) ÷ 基线 × 100%，取绝对值判级。<strong>以下为自定义趋势预警值，待现场校准</strong>（阈值可在 config/health_thresholds.json 的 drift_bands 调整）。</div>
<table style="margin-top:4px;">
<tr><th>测点（自身走势）</th><th>正常</th><th>轻微异常</th><th>中度异常</th><th>严重异常</th></tr>
<tr><td>振动（相对基线漂移 %）</td><td>＜10%</td><td>10%~30%</td><td>30%~50%</td><td>≥50%</td></tr>
<tr><td>轴承温度（相对基线漂移 %）</td><td>＜5%</td><td>5%~10%</td><td>10%~20%</td><td>≥20%</td></tr>
<tr><td>频率（相对基线漂移 %）</td><td>＜0.5%</td><td>0.5%~1%</td><td>1%~2%</td><td>≥2%</td></tr>
<tr><td>搅拌转速（相对基线漂移 %）</td><td>＜5%</td><td>5%~7.5%</td><td>7.5%~10%</td><td>≥10%</td></tr>
</table>

<div class="sub" style="margin-top:10px;font-size:11px;">
  <b>双判据说明</b>：振动/温度/频率/转速两条线各自判级、<b>取最差</b>——① <b>安全底线</b>：现值跟行业标准比（上表绝对值）；② <b>自身走势</b>：窗口外现值跟自己固化的装机基线比漂移（下表百分比，提前预警）。两个表的档位<b>相互独立</b>，不要混用：例如振动现值 1.1 mm/s 远低于安全线 2.8，但若基线是 1.0 则漂移 +10% 进入"轻微异常"——这正是提前预警的意义。漂移现值只取<b>基线锁定日之后</b>的新数据（按日期算，同月剩余天数也参与；窗口外 ≤2 个自然月取全部、>2 月取最近 2 月），无窗口外数据时标注"基线已建立，下期起判"。所有测点只认启动状态稳态数据（运行确认满 5 分钟后开始采，停机段剔除，心跳值计入）。电流波动先按 3×1.4826×MAD 剔除工况离群日（如高负载日、停机半截日）再算，避免工艺负荷变化误判为运行不稳定。
</div>

<div class="sub" style="margin-top:14px;">
  <b>测点覆盖说明</b>：{coverage_html}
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
    for motor in MOTORS:
        mid = motor["id"]
        try:
            r = analyze_motor(cur, motor)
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
