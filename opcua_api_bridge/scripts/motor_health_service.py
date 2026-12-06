# -*- coding: utf-8 -*-
"""电机健康度 Web 服务层：测点表同步 + 健康报告生成/列表。

设计原则：
  1. 不改动 import_motor_table.py / motor_health_weekly.py 一行——复用它们的
     read_table / analyze_motor / build_html，保持表格即真相源、判据与展示同源。
  2. 与 web_node_sync.py 同构：上传 -> 预览 diff -> 确认应用；预览阶段绝不写生产文件。
  3. 覆盖 motors.json 前先备份到 config/history/，原子写，审计留痕。
  4. 所有重活（读 Excel、扫 SQLite、拼 HTML）由调用方放进线程池，不占 uvicorn 事件循环。

时间：2026-12-03 新增（看板电机预测性维护三按钮）
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

BRIDGE = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import import_motor_table as importer  # noqa: E402
import motor_health_weekly as weekly  # noqa: E402

MOTORS_PATH = importer.DEFAULT_OUT          # config/motors.json
DEFAULT_TABLE = importer.DEFAULT_TABLE      # config/电机测点表.xlsx
RULES_PATH = importer.RULES_PATH            # config/naming_rules.json
HISTORY_DIR = importer.HISTORY_DIR          # config/history
UPLOAD_DIR = BRIDGE / "config" / "tmp_uploads"
REPORT_DIR = weekly.REPORT_DIR              # reports/
AUDIT_LOG = BRIDGE / "config" / "motor_sync_audit.log"

PREVIEW_TTL = 15 * 60
MAX_UPLOAD = 5 * 1024 * 1024
REPORT_PREFIX = "motor_health_weekly_"

_PREVIEWS: Dict[str, "MotorPreview"] = {}
_LOCK = threading.RLock()


class MotorServiceError(Exception):
    def __init__(self, status_code: int, message: str, **extra):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.extra = extra


@dataclass
class MotorPreview:
    id: str
    username: str
    created_at: float
    filename: str
    upload_path: str
    new_cfg: Dict[str, Any]
    diff: Dict[str, Any]
    old_count: int
    new_count: int


def _audit(action: str, username: str, **kw) -> None:
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "action": action, "user": username}
    rec.update(kw)
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _load_current_cfg() -> Dict[str, Any]:
    if not MOTORS_PATH.exists():
        return {"motors": []}
    try:
        return json.loads(MOTORS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"motors": []}


def _build_diff(old_cfg: Dict[str, Any], new_cfg: Dict[str, Any]) -> Dict[str, Any]:
    """结构化 diff：新增/删除电机、每台测点增减、铭牌变化。"""
    old = {str(m.get("id") or m.get("label") or ""): m for m in old_cfg.get("motors", [])}
    new = {str(m.get("id") or m.get("label") or ""): m for m in new_cfg.get("motors", [])}
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    point_changes: List[Dict[str, Any]] = []
    for mid in sorted(set(new) & set(old)):
        op = set((old[mid].get("points") or {}).keys())
        np_ = set((new[mid].get("points") or {}).keys())
        if not op and "short_name" in old[mid]:
            op = {"current"}
        pa, pr = sorted(np_ - op), sorted(op - np_)
        if pa or pr:
            point_changes.append({"id": mid, "added": pa, "removed": pr})
    return {
        "old_count": len(old), "new_count": len(new),
        "added": added, "removed": removed,
        "point_changes": point_changes,
        "has_changes": bool(added or removed or point_changes),
    }


def _expire_locked() -> None:
    now = time.time()
    for pid, p in list(_PREVIEWS.items()):
        if now - p.created_at > PREVIEW_TTL:
            _PREVIEWS.pop(pid, None)
            try:
                os.remove(p.upload_path)
            except OSError:
                pass


def create_preview(data: bytes, filename: str, username: str) -> Dict[str, Any]:
    """上传电机测点表 -> 结构化预览 diff。不写生产 motors.json。"""
    if not str(filename or "").lower().endswith(".xlsx"):
        raise MotorServiceError(400, "只接受 .xlsx 电机测点表")
    if len(data) > MAX_UPLOAD:
        raise MotorServiceError(413, "文件超过 5 MB 上限")
    if data[:4] != b"PK\x03\x04":
        raise MotorServiceError(400, "文件不是有效的 .xlsx（缺少 ZIP 魔数，拒绝 .xls/.xlsm 或伪造扩展名）")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    pid = uuid.uuid4().hex[:16]
    upload_path = UPLOAD_DIR / f"motor_{pid}.xlsx"
    upload_path.write_bytes(data)

    try:
        rules = importer._load_rules()
        new_cfg = importer.read_table(upload_path, rules)
        old_cfg = _load_current_cfg()
        diff = _build_diff(old_cfg, new_cfg)
    except Exception as exc:
        try:
            upload_path.unlink()
        except OSError:
            pass
        raise MotorServiceError(400, f"读取电机测点表失败：{exc}")

    preview = MotorPreview(
        id=pid, username=username, created_at=time.time(),
        filename=filename, upload_path=str(upload_path),
        new_cfg=new_cfg, diff=diff,
        old_count=diff["old_count"], new_count=diff["new_count"],
    )
    with _LOCK:
        _expire_locked()
        _PREVIEWS[pid] = preview
    _audit("motor_preview", username, preview_id=pid, filename=filename,
           added=diff["added"], removed=diff["removed"])
    return {
        "preview_id": pid, "filename": filename,
        "old_count": diff["old_count"], "new_count": diff["new_count"],
        "added": diff["added"], "removed": diff["removed"],
        "point_changes": diff["point_changes"],
        "has_changes": diff["has_changes"],
        "expires_in": PREVIEW_TTL,
    }


def apply_preview(preview_id: str, username: str,
                  confirm_large_drop: bool = False) -> Dict[str, Any]:
    """确认应用：备份旧 motors.json -> 原子写 -> 写后校验 -> 审计。"""
    with _LOCK:
        _expire_locked()
        preview = _PREVIEWS.get(preview_id)
        if preview is None:
            raise MotorServiceError(404, "预览已过期或不存在，请重新上传")
        if preview.username != username:
            raise MotorServiceError(403, "无权应用他人的预览")
        removed = preview.diff["removed"]
        if len(removed) >= 3 and not confirm_large_drop:
            raise MotorServiceError(
                409, f"本次将删除 {len(removed)} 台电机，请确认后重试",
                removed=removed, need_confirm=True)

    backup_name = None
    if MOTORS_PATH.exists():
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = HISTORY_DIR / f"motors.json.bak_{stamp}"
        shutil.copy2(str(MOTORS_PATH), str(backup))
        backup_name = backup.name

    tmp = str(MOTORS_PATH) + ".tmp"
    try:
        MOTORS_PATH.parent.mkdir(parents=True, exist_ok=True)
        Path(tmp).write_text(
            json.dumps(preview.new_cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        os.replace(tmp, str(MOTORS_PATH))
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise MotorServiceError(500, f"写入 motors.json 失败：{exc}")

    # 写后校验：能被 motor_config 正确加载、电机数一致
    try:
        import motor_config
        loaded = motor_config.get_motors()
        if len(loaded) != preview.new_count:
            raise ValueError(f"写后校验电机数不符：{len(loaded)} != {preview.new_count}")
    except Exception as exc:
        if backup_name:
            shutil.copy2(str(HISTORY_DIR / backup_name), str(MOTORS_PATH))
        raise MotorServiceError(500, f"写后校验失败，已回滚：{exc}")

    # 写后校验通过 → 刷新 motor_health_weekly 缓存（MOTORS/STOP_MAX/CODE_CN 等），
    # 报告生成即时用上新清单，免重启。刷新失败不阻断同步：motors.json 已落盘，
    # 下次重启仍会生效，仅在提示里告知。
    reloaded = True
    try:
        importlib.reload(weekly)
    except Exception:
        reloaded = False

    with _LOCK:
        _PREVIEWS.pop(preview_id, None)
        try:
            os.remove(preview.upload_path)
        except OSError:
            pass
    _audit("motor_apply", username, preview_id=preview_id,
           backup=backup_name, count=preview.new_count)
    msg = (f"已同步 {preview.new_count} 台电机，旧配置已备份"
           + (f"（{backup_name}）" if backup_name else ""))
    if not reloaded:
        msg += "；缓存刷新失败，健康报告暂用旧清单，重启桥接器后生效"
    return {
        "ok": True, "count": preview.new_count,
        "backup": backup_name,
        "message": msg,
        "reload": reloaded,
        "hint": "新增测点需在「点位清单」完成同步并且 SQLite 有历史数据，健康报告才会纳入评级",
    }


def list_backups(limit: int = 10) -> List[Dict[str, Any]]:
    out = []
    if not HISTORY_DIR.exists():
        return out
    for p in sorted(HISTORY_DIR.glob("motors.json.bak_*"), reverse=True)[:limit]:
        st = p.stat()
        out.append({"name": p.name, "size": st.st_size,
                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")})
    return out


def current_status() -> Dict[str, Any]:
    cfg = _load_current_cfg()
    motors = []
    for m in cfg.get("motors", []):
        points = m.get("points") or {}
        motors.append({
            "id": m.get("id"), "label": m.get("label"),
            "group": m.get("group", ""),
            "points": [{"code": c, "label": p.get("label", c), "unit": p.get("unit", "")}
                       for c, p in points.items()],
            "rated_current_a": m.get("rated_current_a"),
        })
    return {
        "count": len(motors), "motors": motors,
        "table_exists": DEFAULT_TABLE.exists(),
        "backups": list_backups(),
    }


# --------------------------------------------------------------------------- #
# 健康报告
# --------------------------------------------------------------------------- #
def _analyze_one(motor: Dict[str, Any]):
    """单台分析：独立只读连接。analyze_motor 判据逻辑一行不改。"""
    con = sqlite3.connect(f"file:{weekly.DB_PATH}?mode=ro", uri=True)
    try:
        return weekly.analyze_motor(con.cursor(), motor)
    finally:
        con.close()


def generate_report(username: str) -> Dict[str, Any]:
    """扫 SQLite 生成最新电机健康报告 HTML，返回文件路径信息。

    性能：单台表约 1000 万行，analyze_motor 全表聚合单台约 14s。10 台串行需 140s+，
    点按钮等两分钟不可接受。改为每台独立只读连接 + 线程池并行（与 P1-1 的
    read_history_many 同款套路），判据逻辑零改动，墙钟时间压到约 20-30s。
    """
    if not weekly.DB_PATH.exists():
        raise MotorServiceError(500, "历史数据库不存在，无法生成报告")

    results: List[Any] = []
    failures: List[str] = []
    with ThreadPoolExecutor(max_workers=min(8, len(weekly.MOTORS) or 1)) as pool:
        futures = {pool.submit(_analyze_one, m): m["id"] for m in weekly.MOTORS}
        for fut, mid in futures.items():
            try:
                results.append(fut.result())
            except Exception as exc:
                failures.append(f"{mid}: {exc}")
                results.append(None)

    html = weekly.build_html(results, 0.0)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORT_DIR / f"{REPORT_PREFIX}{datetime.now():%Y%m%d_%H%M%S}.html"
    out.write_text(html, encoding="utf-8")
    _audit("motor_report", username, file=out.name,
           motors=len(results), failures=len(failures))
    return {
        "ok": True, "filename": out.name,
        "path": str(out), "motors": len(results),
        "failures": failures,
        "message": f"报告已生成：{out.name}" + (f"（{len(failures)} 台分析失败）" if failures else ""),
    }


def list_reports(limit: int = 50) -> List[Dict[str, Any]]:
    out = []
    if not REPORT_DIR.exists():
        return out
    for p in sorted(REPORT_DIR.glob(f"{REPORT_PREFIX}*.html"), reverse=True)[:limit]:
        st = p.stat()
        out.append({
            "filename": p.name, "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        })
    return out


def resolve_report(filename: str) -> Path:
    """校验文件名，防目录穿越；返回报告绝对路径。"""
    if not filename or Path(filename).name != filename:
        raise MotorServiceError(400, "非法报告文件名")
    if not filename.startswith(REPORT_PREFIX) or not filename.endswith(".html"):
        raise MotorServiceError(400, "非法报告文件名")
    path = REPORT_DIR / filename
    if not path.is_file():
        raise MotorServiceError(404, "报告不存在或已清理")
    return path


# --------------------------------------------------------------------------- #
# 基线管理（2026-12-04 新增：装机基线固化 + 单台重置/撤销，仅管理员）
# --------------------------------------------------------------------------- #
BASELINE_PATH = BRIDGE / "config" / "motor_baseline.json"
# RLock 可重入：reset/undo 持锁跑 analyze，_save_baseline_doc 内部还要拿同一把锁
_BASELINE_WRITE_LOCK = threading.RLock()
BASELINE_BACKUP_ROOT = BRIDGE / "_backups"


def _load_baseline_doc() -> Dict[str, Any]:
    """读基线文件并做旧格式→历史栈格式的内存迁移（2026-12-04 重构）。"""
    if not BASELINE_PATH.exists():
        raise MotorServiceError(404, "基线文件不存在（尚未固化），请先运行 motor_baseline_tool.py")
    try:
        doc = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MotorServiceError(500, f"基线文件解析失败：{exc}")
    migrated = {mid: weekly._migrate_entry(e) for mid, e in (doc.get("motors") or {}).items()}
    doc["motors"] = migrated
    return doc


def _save_baseline_doc(doc: Dict[str, Any]) -> None:
    """原子写基线文件（tmp + replace），写前把旧文件备份到 _backups/。"""
    with _BASELINE_WRITE_LOCK:
        if BASELINE_PATH.exists():
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            bdir = BASELINE_BACKUP_ROOT / f"baseline_reset_{stamp}"
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / BASELINE_PATH.name).write_text(
                BASELINE_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        tmp = BASELINE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(BASELINE_PATH)


def _accumulating_progress(motor: dict, code: str, start_date: str | None) -> Dict[str, Any]:
    """累积中测点的稳态进度：已攒样本/天数 vs 门槛。失败返回 zeros，不影响看板。"""
    # 门槛与 motor_auto_baseline.POINT_MIN_SAMPLES 保持一致
    need = {"current": 500_000, "vibration": 500_000, "speed": 50_000,
            "frequency": 50_000, "temperature": 50_000}.get(code, 50_000)
    need_days = 10
    zero = {"samples": 0, "need_samples": need, "days": 0, "need_days": need_days,
            "pct": 0, "ready": False}
    try:
        db = weekly.DB_PATH
        if not db.exists():
            return zero
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        cur = con.cursor()
        # 运行掩码：有 YL 用 YL=1，无 YL 用电流表反推
        run_short = motor.get("run_short_name") or ""
        run_t = weekly.find_table(cur, run_short) if run_short else None
        buckets = None
        if run_t:
            rows = cur.execute(
                f"SELECT DISTINCT substr(timestamp,1,16) FROM \"{run_t}\" WHERE value=1").fetchall()
            if rows:
                buckets = {r[0] for r in rows}
        if buckets is None:
            cur_t = weekly.find_table(cur, motor.get("short_name") or "")
            if cur_t:
                rows = cur.execute(
                    f"SELECT DISTINCT substr(timestamp,1,16) FROM \"{cur_t}\" "
                    f"WHERE value>{weekly.STOP_MAX}").fetchall()
                if rows:
                    buckets = {r[0] for r in rows}
        # 测点表
        pts = motor.get("points") or {}
        p = (pts.get(code) if isinstance(pts, dict) else
             next((x for x in pts if x.get("code") == code), {})) or {}
        short = weekly.find_table(cur, p.get("short_name") or "") if p.get("short_name") else None
        if code == "current":
            short = weekly.find_table(cur, motor.get("short_name") or "")
        if not short:
            con.close()
            return zero
        where = [f"value>{weekly.STOP_MAX}" if code == "current" else "value>0"]
        args = []
        if start_date:
            where.append("timestamp>=?")
            args.append(start_date)
        if buckets is not None:
            # 用临时表过滤运行态分钟桶
            cur.execute("DROP TABLE IF EXISTS _prog_buckets")
            cur.execute("CREATE TEMP TABLE _prog_buckets (b TEXT PRIMARY KEY)")
            cur.executemany("INSERT OR IGNORE INTO _prog_buckets(b) VALUES (?)",
                            ((b,) for b in buckets))
            sql = (f"SELECT COUNT(*) n, COUNT(DISTINCT substr(s.timestamp,1,10)) d "
                   f"FROM \"{short}\" s JOIN _prog_buckets r "
                   f"ON substr(s.timestamp,1,16)=r.b WHERE " + " AND ".join(where))
        else:
            sql = (f"SELECT COUNT(*) n, COUNT(DISTINCT substr(timestamp,1,10)) d "
                   f"FROM \"{short}\" WHERE " + " AND ".join(where))
        n, days = cur.execute(sql, args).fetchone()
        con.close()
        n, days = int(n or 0), int(days or 0)
        pct = min(100, int(min(n / need, days / need_days) * 100)) if need and need_days else 0
        return {"samples": n, "need_samples": need, "days": days,
                "need_days": need_days, "pct": pct,
                "ready": n >= need and days >= need_days}
    except Exception:
        return zero


def baseline_status() -> Dict[str, Any]:
    """基线现状（每台电机 × 每个测点一行），供看板管理员页面渲染。"""
    cfg = _load_current_cfg()
    all_motors = cfg.get("motors") or []
    try:
        doc = _load_baseline_doc()
        motors_doc = doc.get("motors") or {}
        meta = {"baseline_months": doc.get("baseline_months"),
                "generated_at": doc.get("generated_at"),
                "note": doc.get("note")}
    except MotorServiceError as exc:
        if exc.status_code != 404:
            raise
        motors_doc, meta = {}, {"baseline_months": None, "generated_at": None,
                                "note": "基线文件不存在（尚未固化）"}
    items = []
    for m in all_motors:
        mid = m["id"]
        pts_doc = (motors_doc.get(mid) or {}).get("points") or {}
        try:
            all_points = weekly.motor_points(m) or {}
        except Exception:
            all_points = {}
        for code, p_ in all_points.items():
            if code == "run":
                continue  # 运行信号是开关量（启停统计用），没有漂移基线概念
            pt = pts_doc.get(code) or {}
            ini = (doc.get("initial") or {}).get(mid, {}).get(code) or {}
            cur_type = pt.get("type")
            item = {
                "motor_id": mid,
                "label": m.get("label") or mid,
                "code": code,
                "point_label": p_.get("label") or weekly.CODE_CN.get(code, code),
                "unit": p_.get("unit", ""),
                "configured": cur_type == "fixed",
                "accumulating": cur_type == "accumulating",
                "baseline_start": pt.get("baseline_start"),
                "base_mean": pt.get("base_mean"),
                "base_sd": pt.get("base_sd"),
                "months": pt.get("months") or {},
                "source": pt.get("source") or "manual",
                "window_end": pt.get("window_end"),
                "can_undo": bool(pt.get("history"))
                            or bool(ini and (cur_type != "fixed"
                                             or (pt.get("months") or {}) != (ini.get("months") or {}))),
            }
            # 累积中：补算稳态进度（样本数/天数/门槛/还差多少），供看板显示真实进度。
            # 只对 accumulating 状态查库，避免给全体测点增加开销。
            if cur_type == "accumulating":
                item["progress"] = _accumulating_progress(m, code, pt.get("baseline_start"))
            items.append(item)
    return {"motors": items, **meta}


def baseline_reset_one(motor_id: str, code: str, username: str) -> Dict[str, Any]:
    """单台单测点重置基线（用户 2026-12-04 确认语义）：设基线起点=今天，从零重新累积。

    历史栈：该测点当前条目压入 history，换成 accumulating 起点；撤销 = 弹栈恢复
    上一个状态，可一路回退到装机固化。只改基线锚点，不碰任何历史采样数据。
    """
    with _BASELINE_WRITE_LOCK:
        doc = _load_baseline_doc()
        motors_doc = doc.get("motors") or {}
        if motor_id not in {m["id"] for m in (weekly.MOTORS or [])}:
            raise MotorServiceError(404, f"电机 {motor_id} 不在测点表里")
        entry = motors_doc.setdefault(motor_id, {"points": {}})
        pts = entry.setdefault("points", {})
        pt = pts.get(code) or {}
        start = datetime.now().strftime("%Y-%m-%d")
        if pt.get("type") == "accumulating":
            raise MotorServiceError(400,
                f"{motor_id} 的 {code} 已处于基线重累积状态（起点 {pt.get('baseline_start')}），"
                "无需再次重置；如要恢复旧基线请点撤销")
        pt.setdefault("history", []).append({
            **{kk: v for kk, v in pt.items() if kk != "history"},
            "action": "重置前基线",
            "at": datetime.now().isoformat(timespec="seconds"),
        })
        pts[code] = {"type": "accumulating", "baseline_start": start,
                     "history": pt["history"]}
        doc["generated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_baseline_doc(doc)
        weekly.load_baseline(force=True)
        _audit("baseline_reset", username, motor=motor_id, point=code,
               baseline_start=start)
        return {"ok": True, "motor_id": motor_id, "code": code,
                "baseline_start": start, "accumulating": True,
                "can_undo": True,
                "message": (f"{motor_id} 的 {code} 基线已作废，自 {start} 重新累积稳态数据；"
                            "样本达标（电流/振动 50 万点、其余 5 万点 + 稳态 ≥10 天）后"
                            "由每日定时任务自动固化，无需手动（旧基线可撤销）")}


def baseline_undo_one(motor_id: str, code: str, username: str) -> Dict[str, Any]:
    """撤销该测点上一次操作（历史栈弹栈）；栈空时兜底恢复装机基线锚点。"""
    with _BASELINE_WRITE_LOCK:
        doc = _load_baseline_doc()
        motors_doc = doc.get("motors") or {}
        entry = motors_doc.get(motor_id) or {}
        pts = entry.get("points") or {}
        pt = pts.get(code) or {}
        hist = pt.get("history") or []
        ini = (doc.get("initial") or {}).get(motor_id, {}).get(code) or {}
        if hist:
            restored = hist.pop()
        elif ini and (pt.get("type") != "fixed"
                      or (pt.get("months") or {}) != (ini.get("months") or {})):
            restored = {"type": "fixed", **ini, "action": "恢复装机基线"}
        else:
            raise MotorServiceError(400,
                f"{motor_id} 的 {code} 已在最初状态（装机基线），无可撤销操作")
        restored = {kk: v for kk, v in restored.items() if kk not in ("action", "at")}
        restored["history"] = hist
        pts[code] = restored
        doc["generated_at"] = datetime.now().isoformat(timespec="seconds")
        _save_baseline_doc(doc)
        weekly.load_baseline(force=True)
        if restored.get("type") == "fixed":
            label = (f"{'、'.join((restored.get('months') or {}).keys())} "
                     f"月均 {restored.get('base_mean')}（固定基线）")
            mean = restored.get("base_mean")
        else:
            label = f"基线起点 {restored.get('baseline_start')}（重累积）"
            mean = None
        _audit("baseline_undo", username, motor=motor_id, point=code,
               restored_mean=mean, restored_start=restored.get("baseline_start"))
        return {"ok": True, "motor_id": motor_id, "code": code,
                "base_mean": mean,
                "months": list((restored.get("months") or {}).keys()),
                "baseline_start": restored.get("baseline_start"),
                "accumulating": restored.get("type") == "accumulating",
                "can_undo": bool(hist) or bool(ini and restored.get("type") != "fixed"),
                "message": f"{motor_id} 的 {code} 已撤销回：{label}"}
