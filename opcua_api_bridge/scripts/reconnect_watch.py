#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OPC UA 重连耗时守望者（只读分析，不碰服务）
=========================================

背景
----
2026-10-21 改动了重连策略（`src/opcua_client/client.py`）：
  - PUSH_TIMEOUT           300s -> 120s   （更快发现断链）
  - PUSH_FAIL_BACKOFF 固定 500s -> PUSH_BACKOFF_LADDER(20,60,180,500) 分级，首次只等 20s
  - Session 满            立即自杀 -> 先软退避重试 2 次

因此需要验证：**真实断链时，"push_timeout → opc_connected" 的间隔是否从旧基准 ~500s
降到新预期的 ~20s**。

本脚本做的事
------------
1. 只读解析 `bridge_stdout.log`（structlog JSONL）
2. 找出 (push_timeout | push_never_received) -> 紧随其后的 opc_connected 配对
3. 计算间隔，并按本次重连实际走的退避阶梯判读属于哪一档
4. 统计 session_full_retry / session_full_fatal（新软化策略的关键观测项）
5. 支持增量：状态文件记住已处理到哪一行，**只报告新增事件**
6. 顺带体检 Tailscale 后端状态（见下）

Tailscale 体检的由来
--------------------
外网 Dashboard 走 `tailscale serve` 反代到 localhost:8000，所以 tailscaled 是外网入口的
唯一依赖。但它的**崩溃**会被 Windows SCM 自动拉起（实测 10-22 14:12 事件 7031 后 60s 恢复），
Serve 规则也存在 state 里、重启自动恢复，节点密钥无到期时间 —— 因此**不需要监控进程存活**。

真正的盲区只剩一种：进程活着、SCM 无感、但 tailnet 不通（账号被移出、后端未起、
Serve 规则丢失）。本脚本只查这一层，异常时在报告里追加一行 [WARN]，正常时**不输出任何内容**，
因此不影响增量模式的原有判读。

用法
----
    python scripts/reconnect_watch.py            # 增量：只报告自上次以来的新事件
    python scripts/reconnect_watch.py --all      # 全量：重放全部历史（用于校准基线）
    python scripts/reconnect_watch.py --days 7   # 只看最近 N 天
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LOG_PATH = os.path.join(ROOT, "logs", "bridge_stdout.log")
STATE_PATH = os.path.join(ROOT, "data", ".reconnect_watch_state.json")

# 重连策略生效时刻（UTC）——用于区分新旧逻辑的观测区间
STRATEGY_CHANGED_AT = "2026-10-21T09:00:34"

# 退避阶梯档位 -> 判读文案（与 client.py 常量保持一致）
# 注意：间隔 = 检测窗口(<=120s，已含在 push_timeout 之前) 之后的纯退避+握手时间，
# 因此实测间隔会略大于档位值（握手通常 1~3s）
LADDER = [
    (40, "首探档(20s)", "服务器已就绪，20 秒就重连成功 —— 新策略达到预期"),
    (80, "第二档(60s)", "首探未成，退避到 60s 档后成功"),
    (220, "第三档(180s)", "前两档都失败，退避到 180s 档后成功"),
    (560, "第四档(500s)", "连续失败，退避到最保守的 500s 档 —— 需关注为何连不上"),
    (10 ** 9, "超预期(>560s)", "可能中途进入了 CONNECT_FAIL_BACKOFF(1800s)，需人工查"),
]

# Tailscale 客户端（外网 Dashboard 入口依赖）。找不到就静默跳过，不影响重连报告。
TAILSCALE_EXE = r"C:\Program Files\Tailscale\tailscale.exe"


def parse_ts(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def is_utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def load_events(since: datetime | None = None):
    """读取日志中的关键事件，按时间正序返回。"""
    wanted = {
        "push_timeout", "push_never_received", "opc_connected",
        "session_full_retry", "session_full_fatal",
        "opc_connect_failed", "opc_network_unreachable",
    }
    out = []
    if not os.path.exists(LOG_PATH):
        return out, None
    last_ts = None
    with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            ev = d.get("event")
            if ev not in wanted:
                continue
            ts = parse_ts(d.get("timestamp", ""))
            if ts is None:
                continue
            ts = is_utc_naive(ts)
            last_ts = ts
            if since is not None and ts <= since:
                continue
            out.append((ts, ev, d))
    out.sort(key=lambda x: x[0])
    return out, last_ts


def classify(gap: float) -> tuple[str, str]:
    for limit, name, desc in LADDER:
        if gap < limit:
            return name, desc
    return LADDER[-1][1], LADDER[-1][2]


def pair_events(events):
    """把断链事件与紧随其后的重连成功事件配对。"""
    pairs = []
    for i, (ts, ev, d) in enumerate(events):
        if ev not in ("push_timeout", "push_never_received"):
            continue
        for ts2, ev2, d2 in events[i + 1:]:
            if ev2 == "opc_connected":
                gap = (ts2 - ts).total_seconds()
                pairs.append({
                    "at": ts, "kind": ev, "recovered_at": ts2,
                    "gap": gap, "detail": d,
                })
                break
        else:
            pairs.append({
                "at": ts, "kind": ev, "recovered_at": None,
                "gap": None, "detail": d,
            })
    return pairs


def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(last_ts: datetime, extra: dict | None = None) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    st = {"last_ts": last_ts.isoformat() if last_ts else None}
    if extra:
        st.update(extra)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def fmt_local(dt: datetime) -> str:
    """UTC -> 北京时间(+08:00) 显示"""
    return dt.astimezone(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S")


def check_tailscale(timeout: int = 8) -> tuple[bool, str]:
    """体检 Tailscale 后端。

    只查 SCM 自愈覆盖不到的一层：进程活着但 tailnet 不通。
    返回 (ok, msg)。ok=True 时 msg 为空；环境里没有 tailscale 也返回 True（不适用）。
    """
    exe = TAILSCALE_EXE if os.path.exists(TAILSCALE_EXE) else "tailscale"
    try:
        r = subprocess.run(
            [exe, "status", "--json"],
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
    except FileNotFoundError:
        return True, ""  # 未安装 Tailscale：纯局域网部署，本条不适用
    except subprocess.TimeoutExpired:
        return False, f"`tailscale status` 超过 {timeout}s 无响应，tailscaled 可能卡死"
    except Exception:
        return True, ""  # 其他异常不误报，保持巡检输出干净

    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip().replace("\n", " ")[:120]
        return False, f"`tailscale status` 失败(rc={r.returncode})：{err}"

    try:
        d = json.loads(r.stdout)
    except Exception:
        return False, "`tailscale status --json` 输出无法解析"

    state = d.get("BackendState") or "?"
    online = (d.get("Self") or {}).get("Online")
    if state != "Running":
        return False, f"BackendState={state}（预期 Running）—— tailnet 未连上，外网入口不可用"
    if online is False:
        return False, "BackendState=Running 但 Self.Online=False —— 本机在 tailnet 上未生效"

    # 次级检查：Serve 规则丢失时 BackendState 仍是 Running，属真正的静默失效。
    # 只在命令明确返回且内容里找不到 proxy 映射时报警，避免老版本/无输出造成误报。
    try:
        r2 = subprocess.run(
            [exe, "serve", "status"],
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        out = (r2.stdout or "").strip()
        if r2.returncode == 0 and out and "proxy" not in out.lower():
            return False, "Tailscale Serve 规则缺失（后端正常但无 proxy 映射）—— 外网入口不可用"
    except Exception:
        pass

    return True, ""


def main() -> int:
    ap = argparse.ArgumentParser(description="OPC UA 重连耗时守望者")
    ap.add_argument("--all", action="store_true", help="全量重放历史（不读增量状态）")
    ap.add_argument("--days", type=int, default=0, help="只看最近 N 天")
    args = ap.parse_args()

    since = None
    state = load_state()
    if not args.all:
        prev = state.get("last_ts")
        if prev:
            since = parse_ts(prev)
    if args.days and args.days > 0:
        d_since = datetime.now(timezone.utc) - timedelta(days=args.days)
        since = max(since, d_since) if since else d_since

    events, last_ts = load_events(since)
    ts_ok, ts_msg = check_tailscale()
    if not events:
        print("[INFO] 区间内没有重连相关事件 —— 链路健康，无需关注。")
        if not ts_ok:
            print(f"[WARN] Tailscale 异常：{ts_msg}")
        if last_ts:
            save_state(last_ts, {"last_count": state.get("last_count", 0)})
        return 0

    pairs = pair_events(events)
    changed_at = parse_ts(STRATEGY_CHANGED_AT)
    if changed_at is not None:
        changed_at = is_utc_naive(changed_at)

    print("=" * 78)
    print("OPC UA 重连耗时报告")
    print("=" * 78)
    if since:
        print(f"观测区间 : {fmt_local(since)}  ~  现在（北京时间）")
    else:
        print("观测区间 : 全量历史")
    print(f"策略生效 : {fmt_local(changed_at)}（此前是旧逻辑，基准 500s）")
    print()

    # ── 明细 ──
    print("【重连明细】")
    print(f"{'断链时刻':>16}  {'类型':<20} {'恢复耗时':>10}  {'档位':<14} 判读")
    print("-" * 78)
    gaps = []
    for p in pairs:
        kind_cn = "推送超时" if p["kind"] == "push_timeout" else "连上后无推送"
        if p["gap"] is None:
            print(f"{fmt_local(p['at']):>16}  {kind_cn:<20} {'未恢复':>10}  {'-':<14} 日志尾部，尚无配对的重连成功")
            continue
        gaps.append(p["gap"])
        name, desc = classify(p["gap"])
        flag = "新" if changed_at and p["at"] >= changed_at else "旧"
        print(f"{fmt_local(p['at']):>16}  {kind_cn:<20} {p['gap']:>9.1f}s  {name:<14} {desc}")
    print()

    # ── Session 满软化观测 ──
    sf_retry = [e for e in events if e[1] == "session_full_retry"]
    sf_fatal = [e for e in events if e[1] == "session_full_fatal"]
    print("【Session 满软化观测】（验证 os._exit(2) 是否被成功降级）")
    if not sf_retry and not sf_fatal:
        print("  区间内未发生 Session 满 —— 软/自杀路径都未被触发")
    else:
        print(f"  软重试 session_full_retry : {len(sf_retry)} 次  ← 已自愈，未自杀")
        print(f"  自杀   session_full_fatal : {len(sf_fatal)} 次  ← 需人工")
        for ts, ev, d in sf_retry + sf_fatal:
            att = d.get("attempt", d.get("attempts", "-"))
            print(f"    {fmt_local(ts)}  {ev}  attempt={att} retry_after={d.get('retry_after', '-')}")
    print()

    # ── 汇总结论 ──
    print("【结论】")
    new_pairs = [p for p in pairs if p["gap"] is not None and changed_at and p["at"] >= changed_at]
    old_pairs = [p for p in pairs if p["gap"] is not None and changed_at and p["at"] < changed_at]
    if gaps:
        print(f"  重连次数     : {len(gaps)}")
        print(f"  平均恢复     : {sum(gaps)/len(gaps):.1f}s ({sum(gaps)/len(gaps)/60:.1f} 分)")
        print(f"  最快 / 最慢  : {min(gaps):.1f}s / {max(gaps):.1f}s")
    if old_pairs:
        og = [p["gap"] for p in old_pairs]
        print(f"  旧逻辑基线   : {sum(og)/len(og):.1f}s（{len(og)} 次，设计值 500s）")
    if new_pairs:
        ng = [p["gap"] for p in new_pairs]
        avg_new = sum(ng) / len(ng)
        print(f"  新逻辑实测   : {avg_new:.1f}s（{len(ng)} 次）")
        if old_pairs:
            base = sum(p["gap"] for p in old_pairs) / len(old_pairs)
            print(f"  → 提速倍数   : {base/max(avg_new,0.1):.1f}×")
        hit = [g for g in ng if g < 40]
        print(f"  → 首探成功率 : {len(hit)}/{len(ng)}（间隔<40s 视为服务器已就绪、20s 档命中）")
        print()
        if avg_new < 60:
            print("  ✅ 新策略达到预期：绝大多数断链在 1 分钟内恢复。")
        elif avg_new < 250:
            print("  ⚠️ 多数落在 60/180s 档，说明首探经常撞上未回收的 Session，可考虑调高阶梯。")
        else:
            print("  ⚠️ 仍频繁落到 500s 档，需查服务器为何长时间不接受重连。")
    else:
        print("  区间内无新逻辑生效后的重连样本 —— 策略效果待下次断链验证。")
    print("=" * 78)

    if not ts_ok:
        print()
        print(f"[WARN] Tailscale 异常：{ts_msg}")
        print("       （外网 Dashboard 入口依赖 tailscale serve，与本报告的重连结论无关）")

    if last_ts:
        save_state(last_ts, {"last_count": len(pairs)})
    return 0


if __name__ == "__main__":
    sys.exit(main())
