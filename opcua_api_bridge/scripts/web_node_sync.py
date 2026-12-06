# -*- coding: utf-8 -*-
"""
点位清单 Web 同步服务层（V1.7）

职责：预览(preview) → 确认应用(apply) → 回滚(rollback)。
不直接依赖 FastAPI / OPCUAClient：apply 成功后返回 reload_required=True，
由 main_v1_7.py 调用 opcua_client.reload_allowed_nodes() 完成零中断软重载。

关键约定：
  - 表头列描述是唯一的语义入口；语义由 sync_nodes_v2 固化为 ERR_NODES/ERR_TO_PV，
    下游一律查集合，任何点位后缀都不参与判定。
  - 联锁明确不属于故障（naming_rules.json 的 ignore），不订阅、不计入故障统计。
  - 双模式：incremental（默认，骤降 >50% 拦截）/ full_replace（新项目，跳过骤降）。
  - 硬失败（空清单 / 表头认不出 / 生成物不可用 / 结构残缺）不允许任何确认绕过。
  - 预览 token 一次性、15 分钟 TTL、绑定用户；全局互斥锁；全程审计日志。
  - 原子写 + 写前备份 + 写后校验，失败自动恢复备份。
"""

from __future__ import annotations

import hashlib
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
import py_compile
import re
import shutil
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
BRIDGE = HERE.parent
sys.path.insert(0, str(HERE))

import sync_nodes_v2 as S  # noqa: E402

NODES_PATH = BRIDGE / "config" / "nodes.py"
# P2-27：临时校验文件使用标准 .py 后缀，避免 loader 按扩展名推断失败；
# 文件名带 sync_tmp 前缀，不会被误当成正式 nodes 模块。
NODES_TMP_PATH = BRIDGE / "config" / "nodes.sync_tmp.py"
TABLE_PATH = BRIDGE / "config" / "点位清单.xlsx"
BASELINE_PATH = BRIDGE / "config" / "active_baseline.txt"
RULES_PATH = BRIDGE / "config" / "naming_rules.json"
HISTORY_DIR = BRIDGE / "config" / "history"
UPLOAD_DIR = BRIDGE / "config" / "tmp_uploads"
AUDIT_LOG = BRIDGE / "config" / "sync_audit.log"

PREVIEW_TTL = 15 * 60          # 秒
MAX_UPLOAD = 5 * 1024 * 1024   # 5 MB
KEEP_INCREMENTAL_BACKUPS = 5

_PREVIEWS: Dict[str, "Preview"] = {}
_PREVIEW_LOCK = threading.RLock()
_APPLY_LOCK = threading.Lock()


class SyncError(Exception):
    def __init__(self, status_code: int, message: str, **extra):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.extra = extra


@dataclass
class Preview:
    id: str
    username: str
    created_at: float
    mode: str
    filename: str
    upload_path: str
    groups: Any
    diagnostics: Dict[str, Any]
    diff: Dict[str, Any]
    old_count: int
    new_count: int
    new_nodes: set
    large_drop: Optional[Dict[str, Any]]
    hard_failures: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _audit(action: str, username: str, **kw) -> None:
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "action": action,
        "user": username,
    }
    rec.update(kw)
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass  # 审计失败不阻断同步


def _atomic_copy(src: Path, dst: Path) -> None:
    tmp = str(dst) + ".tmp"
    shutil.copy2(str(src), tmp)
    os.replace(tmp, str(dst))


def _load_module_from_path(path: Path, prefix: str):
    """独立加载 Python 源文件，显式指定 loader，不依赖文件后缀。"""
    mod_name = "%s_%d" % (prefix, time.time_ns() % 10 ** 9)
    spec = importlib.util.spec_from_file_location(
        mod_name, path, loader=SourceFileLoader(mod_name, str(path)))
    if spec is None or spec.loader is None:
        raise RuntimeError("无法建立模块：%s" % path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_current():
    """独立加载当前生效的 nodes.py（避开模块缓存）。"""
    try:
        return _load_module_from_path(NODES_PATH, "opcua_nodes_current")
    except Exception as e:
        raise SyncError(500, "无法加载当前 config/nodes.py：%s" % e)


def _short(node: str, ns: str) -> str:
    return node[len(ns):] if ns and node.startswith(ns) else node


def _gc() -> None:
    """清理过期预览与孤儿上传文件；整包替换备份永久保留，增量备份留最近 5 份。"""
    now = time.time()
    with _PREVIEW_LOCK:
        for pid, p in list(_PREVIEWS.items()):
            if now - p.created_at > PREVIEW_TTL:
                _PREVIEWS.pop(pid, None)
                try:
                    os.remove(p.upload_path)
                except OSError:
                    pass
    try:
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        live = {p.upload_path for p in _PREVIEWS.values()}
        for f in UPLOAD_DIR.glob("*.xlsx"):
            if str(f) not in live and now - f.stat().st_mtime > PREVIEW_TTL:
                f.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        inc = sorted(
            (d for d in HISTORY_DIR.glob("sync_*_incremental") if d.is_dir()),
            key=lambda d: d.name, reverse=True)
        for d in inc[KEEP_INCREMENTAL_BACKUPS:]:
            shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# 预览
# --------------------------------------------------------------------------- #
def create_preview(data: bytes, filename: str, username: str,
                   mode: str = "incremental") -> Dict[str, Any]:
    """上传清单 → 结构化 diff + 诊断 + 一次性 preview_id。不写任何生产文件。"""
    _gc()
    if mode not in ("incremental", "full_replace"):
        raise SyncError(400, "mode 只能是 incremental 或 full_replace")
    if not filename.lower().endswith(".xlsx"):
        raise SyncError(400, "只接受 .xlsx 点位清单")
    if not data or len(data) > MAX_UPLOAD:
        raise SyncError(400, "文件为空或超过 5 MB 上限")
    if data[:4] != b"PK\x03\x04":
        raise SyncError(400, "文件不是有效的 .xlsx（缺少 ZIP 魔数，拒绝 .xls/.xlsm 或伪造扩展名）")

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    pid = uuid.uuid4().hex[:16]
    upload_path = UPLOAD_DIR / ("%s.xlsx" % pid)
    # 原子落盘，避免半截文件被后续解析
    tmp = str(upload_path) + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, str(upload_path))

    hard: List[str] = []
    warns: List[str] = []
    groups: Any = {}
    diag: Dict[str, Any] = {
        "sheets": {}, "rejected": {}, "unregistered_kinds": [],
        "unregistered_suffixes": [], "sheet_name_issues": [],
        "counts": {"pv": 0, "err": 0, "unit": 0, "ignored_columns": 0},
    }
    try:
        groups, diag = S.read_table(str(upload_path), with_diagnostics=True)
    except Exception as e:
        hard.append("清单解析失败：%s" % e)

    new_nodes = set()
    for g in groups.values():
        new_nodes.update(g["pv"])
        new_nodes.update(g["err"].values())
    new_count = len(new_nodes)

    # ── 结构完整性（两模式通用硬失败）──────────────────────────────
    if not groups:
        hard.append("清单没有任何有效 sheet")
    for gname, g in groups.items():
        if not g["pv"]:
            hard.append("sheet「%s」没有有效实时值点位" % gname)
    if new_count == 0:
        hard.append("新清单订阅点位为 0（无法应用）")
    rejected_n = sum(diag.get("rejected", {}).values())
    total_rows = rejected_n + new_count
    if total_rows and rejected_n / total_rows >= 0.2:
        hard.append("位号格式不合规的行占比 %.0f%%（>=20%%），疑似列角色识别错误"
                    % (100.0 * rejected_n / total_rows))
    for issue in diag.get("sheet_name_issues", []):
        if "非法字符" in issue:
            hard.append(issue)

    # ── 诊断提示（不阻断）──────────────────────────────────────────
    for sname, cdetail in diag.get("sheets", {}).items():
        for c in cdetail.get("ignored", []):
            note = "（联锁不属于故障）" if "联锁" in c["header"] else ""
            warns.append("sheet「%s」第 %d 列「%s」→ 忽略%s，不订阅"
                         % (sname, c["index"] + 1, c["header"], note))
        for a in cdetail.get("ambiguous", []):
            warns.append("sheet「%s」第 %d 列「%s」也像 %s 列，已取最左列"
                         % (sname, a["index"] + 1, a["header"], a["role"]))
    for k in diag.get("unregistered_kinds", []):
        warns.append("发现未登记仪表前缀「%s」，请补 naming_rules.json 的 instrument_types" % k)
    for s in diag.get("unregistered_suffixes", []):
        warns.append("发现未登记点位后缀「%s」，请确认是新厂命名" % s)
    for issue in diag.get("sheet_name_issues", []):
        if "非法字符" not in issue:
            warns.append(issue)
    for dup in diag.get("duplicate_nodes", []):
        warns.append(dup)
    if diag.get("rejected"):
        sample = list(diag["rejected"].items())[:8]
        warns.append("有 %d 类值不符合点位格式被拒绝，样例：%s"
                     % (rejected_n, ", ".join("%r x%d" % (k, v) for k, v in sample)))

    # ── 旧清单对比 ────────────────────────────────────────────────
    try:
        cur = _load_current()
        ns = getattr(cur, "NS", "ns=1;s=")
        sep = getattr(cur, "KIND_SEPARATOR", "_")
        old_nodes = {_short(n, ns) for n in cur.all_nodes()}
        old_groups = list(cur.active_groups())
        old_kinds = {pv.split(sep)[0] for g in old_groups
                     for pv in cur.GROUPS[g]["pv"]}
        old_units = dict(getattr(cur, "UNITS", {}) or {})
        old_descs = dict(getattr(cur, "DESCRIPTIONS", {}) or {})
    except Exception as e:
        raise SyncError(500, "读取当前生效清单失败：%s" % e)

    old_count = len(old_nodes)
    added = sorted(new_nodes - old_nodes)
    removed = sorted(old_nodes - new_nodes)
    new_groups = list(groups.keys())
    new_kinds = {pv.split(sep)[0] for g in groups.values() for pv in g["pv"]}
    new_units = {pv: u for g in groups.values() for pv, u in g["unit"].items()}
    new_descs = {pv: d for g in groups.values() for pv, d in (g.get("desc") or {}).items()}

    unit_changes = [
        {"node": k, "old": old_units.get(k, ""), "new": v}
        for k, v in sorted(new_units.items())
        if k in old_units and old_units[k] != v
    ]

    desc_changes = [
        {"node": k, "old": old_descs.get(k, ""), "new": v}
        for k, v in sorted(new_descs.items())
        if k in old_descs and old_descs[k] != v
    ]

    diff = {
        "nodes_added": added,
        "nodes_removed": removed,
        "nodes_kept": len(old_nodes & new_nodes),
        "groups_added": [g for g in new_groups if g not in old_groups],
        "groups_removed": [g for g in old_groups if g not in new_groups],
        "kinds_added": sorted(new_kinds - old_kinds),
        "kinds_removed": sorted(old_kinds - new_kinds),
        "unit_changes": unit_changes,
        "desc_changes": desc_changes,
        "column_roles": diag.get("sheets", {}),
        "overlap_ratio": round(len(old_nodes & new_nodes) / max(old_count, 1), 3),
    }

    large_drop = None
    if mode == "incremental" and new_count < old_count * 0.5:
        large_drop = {
            "old_count": old_count, "new_count": new_count,
            "delta": old_count - new_count,
            "threshold": int(old_count * 0.5),
            "removed_groups": diff["groups_removed"],
        }
    if mode == "full_replace" and diff["overlap_ratio"] > 0.9:
        warns.append("新旧清单重合度 %.0f%%，看起来不像整包替换，请确认模式没选错"
                     % (diff["overlap_ratio"] * 100))
    if mode == "incremental" and old_count and diff["overlap_ratio"] < 0.1:
        warns.append("新旧清单重合度仅 %.0f%%，若为新项目请改用「整包替换」模式"
                     % (diff["overlap_ratio"] * 100))

    p = Preview(
        id=pid, username=username, created_at=time.time(), mode=mode,
        filename=filename, upload_path=str(upload_path), groups=groups,
        diagnostics=diag, diff=diff, old_count=old_count, new_count=new_count,
        new_nodes=new_nodes, large_drop=large_drop,
        hard_failures=hard, warnings=warns,
    )
    with _PREVIEW_LOCK:
        _PREVIEWS[pid] = p
    _audit("preview", username, preview_id=pid, mode=mode, filename=filename,
           old_count=old_count, new_count=new_count,
           hard_failures=len(hard), large_drop=bool(large_drop))

    return {
        "preview_id": pid,
        "mode": mode,
        "filename": filename,
        "file_sha256": hashlib.sha256(data).hexdigest()[:16],
        "old_count": old_count,
        "new_count": new_count,
        "diff": diff,
        "diagnostics": diag,
        "large_drop": large_drop,
        "hard_failures": hard,
        "warnings": warns,
        "requires_large_drop_confirm": bool(large_drop),
        "expires_in": PREVIEW_TTL,
    }


def get_preview(pid: str, username: str) -> Preview:
    _gc()
    with _PREVIEW_LOCK:
        p = _PREVIEWS.get(pid)
    if p is None:
        raise SyncError(404, "预览已过期或不存在，请重新上传")
    if p.username != username:
        raise SyncError(403, "该预览属于其他用户")
    return p


# --------------------------------------------------------------------------- #
# 备份 / 校验 / 恢复
# --------------------------------------------------------------------------- #
def _make_backup(p: Preview, username: str, project_name: str) -> Path:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    name = "sync_%s_%s" % (stamp, p.mode)
    d = HISTORY_DIR / name
    d.mkdir(parents=True, exist_ok=True)
    for src in (NODES_PATH, TABLE_PATH, BASELINE_PATH, RULES_PATH):
        if src.exists():
            shutil.copy2(str(src), str(d / src.name))
    manifest = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "mode": p.mode,
        "project_name": project_name,
        "operator": username,
        "preview_id": p.id,
        "filename": p.filename,
        "old_count": p.old_count,
        "new_count": p.new_count,
        "file_sha256": hashlib.sha256(Path(p.upload_path).read_bytes()).hexdigest(),
    }
    (d / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    _audit("backup", username, backup=name, mode=p.mode,
           project_name=project_name, old_count=p.old_count, new_count=p.new_count)
    return d


def _restore(d: Path) -> None:
    for name in ("nodes.py", "点位清单.xlsx", "active_baseline.txt", "naming_rules.json"):
        src = d / name
        if src.exists():
            _atomic_copy(src, BRIDGE / "config" / name)


def _validate_generated(path: Path, expected_count: int) -> None:
    """写后校验：语法 / 可导入 / 订阅数量 / 语义集合齐全。"""
    try:
        py_compile.compile(str(path), doraise=True)
        mod = _load_module_from_path(path, "opcua_nodes_validate")
        nodes = mod.active_nodes()
        if not nodes:
            raise RuntimeError("active_nodes() 返回空清单")
        if len(nodes) != expected_count:
            raise RuntimeError("订阅数量不符：期望 %d，实际 %d"
                               % (expected_count, len(nodes)))
        for attr in ("ERR_NODES", "ERR_TO_PV", "is_err", "NS",
                     "KIND_LABELS", "FAULT_SEMANTICS"):
            if not hasattr(mod, attr):
                raise RuntimeError("生成物缺少语义字段 %s" % attr)
    except Exception as e:
        raise SyncError(500, "写后校验失败，已恢复备份：%s" % e)


def list_backups() -> List[Dict[str, Any]]:
    out = []
    for mf in sorted(HISTORY_DIR.glob("sync_*/manifest.json"), reverse=True):
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
            m["name"] = mf.parent.name
            out.append(m)
        except (OSError, ValueError):
            continue
    return out


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #
def apply_preview(pid: str, username: str, confirm_large_drop: bool = False,
                  project_name: str = "", confirm: bool = False) -> Dict[str, Any]:
    p = get_preview(pid, username)
    if p.hard_failures:
        raise SyncError(400, "清单存在硬失败，不允许应用：" + "；".join(p.hard_failures[:3]),
                        hard_failures=p.hard_failures)
    if not _APPLY_LOCK.acquire(blocking=False):
        raise SyncError(409, "已有同步任务正在进行，请稍后重试")

    backup_dir: Optional[Path] = None
    landed = False
    try:
        # ── 模式门禁（硬失败不可绕过）──────────────────────────────
        if p.mode == "incremental" and p.large_drop and not confirm_large_drop:
            raise SyncError(409, "点位从 %d 骤降至 %d（减少 %d），需勾选「我确认大幅删减」"
                            % (p.old_count, p.new_count, p.large_drop["delta"]))
        if p.mode == "full_replace":
            if not project_name.strip():
                raise SyncError(400, "整包替换必须填写新项目名")
            if not confirm:
                raise SyncError(400, "整包替换必须二次确认")

        backup_dir = _make_backup(p, username, project_name)

        # 生成到临时文件并校验，通过后一次性原子替换
        tmp = NODES_TMP_PATH
        S.write_nodes(p.groups, out_path=str(tmp))
        _validate_generated(tmp, p.new_count)
        os.replace(str(tmp), str(NODES_PATH))
        landed = True

        # 基准表与基线（整包替换不用 --keep-current / --keep-extra，本模块本就不提供）
        S.sync_snapshot(p.upload_path)
        S.save_baseline(sorted(p.new_nodes))

        _audit("apply", username, preview_id=pid, mode=p.mode,
               project_name=project_name, backup=backup_dir.name,
               old_count=p.old_count, new_count=p.new_count,
               large_drop_confirmed=bool(p.large_drop and confirm_large_drop),
               added=len(p.diff["nodes_added"]), removed=len(p.diff["nodes_removed"]))
        with _PREVIEW_LOCK:
            _PREVIEWS.pop(pid, None)
        try:
            os.remove(p.upload_path)
        except OSError:
            pass

        return {
            "ok": True,
            "mode": p.mode,
            "backup": backup_dir.name,
            "old_count": p.old_count,
            "new_count": p.new_count,
            "added": len(p.diff["nodes_added"]),
            "removed": len(p.diff["nodes_removed"]),
            "groups_added": p.diff["groups_added"],
            "groups_removed": p.diff["groups_removed"],
            "reload_required": True,
        }
    except SyncError:
        if landed and backup_dir is not None:
            _restore(backup_dir)
        raise
    except Exception as e:
        if landed and backup_dir is not None:
            _restore(backup_dir)
        _audit("apply_failed", username, preview_id=pid, error=str(e))
        raise SyncError(500, "同步失败，已恢复备份：%s" % e)
    finally:
        # 校验失败时临时文件走不到 os.replace，需清理避免残留
        try:
            NODES_TMP_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        _APPLY_LOCK.release()


def rollback(username: str, backup_name: Optional[str] = None) -> Dict[str, Any]:
    """恢复指定（默认最近一次）备份；调用方随后需触发软重载。"""
    if not _APPLY_LOCK.acquire(blocking=False):
        raise SyncError(409, "已有同步任务正在进行，请稍后重试")
    try:
        if backup_name:
            d = HISTORY_DIR / backup_name
            if not (d / "manifest.json").exists():
                raise SyncError(404, "备份不存在：%s" % backup_name)
        else:
            backups = list_backups()
            if not backups:
                raise SyncError(404, "没有可回滚的备份")
            d = HISTORY_DIR / backups[0]["name"]
        _restore(d)
        _audit("rollback", username, backup=d.name)
        return {"ok": True, "backup": d.name, "reload_required": True}
    finally:
        _APPLY_LOCK.release()


def register_kinds(kind_labels: Dict[str, str], username: str) -> Dict[str, Any]:
    """登记新仪表前缀的中文名，写回 naming_rules.json 并即时刷新进程内规则缓存。

    前端同步预览发现未登记前缀（如 YL）时弹框让用户填中文名，确认后调本函数。
    写入后必须刷新 S.RULES：write_nodes() 默认用它生成 nodes.py 的 KIND_LABELS，
    不刷新则本次 apply 生成的看板仍显示代码前缀。
    """
    if not isinstance(kind_labels, dict) or not kind_labels:
        raise SyncError(400, "没有需要登记的仪表类型")
    # 校验：前缀只允许字母数字下划线，中文名去空白后非空
    clean: Dict[str, str] = {}
    for code, label in kind_labels.items():
        c = str(code).strip()
        lab = str(label or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_]+", c):
            raise SyncError(400, "仪表前缀不合法：%r" % code)
        if not lab:
            raise SyncError(400, "仪表前缀「%s」的中文名不能为空" % c)
        if len(lab) > 24:
            raise SyncError(400, "仪表前缀「%s」的中文名过长（≤24 字）" % c)
        clean[c] = lab

    with _APPLY_LOCK:
        try:
            with open(RULES_PATH, encoding="utf-8") as f:
                rules = json.load(f)
        except (OSError, ValueError) as e:
            raise SyncError(500, "读取 naming_rules.json 失败：%s" % e)
        types = rules.setdefault("instrument_types", {})
        # 反查：前缀 -> 现有中文标签（一个标签可含多个前缀）
        prefix_owner: Dict[str, str] = {}
        for label, codes in types.items():
            if label.startswith("_") or not isinstance(codes, list):
                continue
            for code in codes:
                prefix_owner[str(code).upper()] = label

        added, updated = [], []
        for code, label in clean.items():
            key = code.upper()
            owner = prefix_owner.get(key)
            if owner is None:
                # 新前缀：挂到用户填的中文标签下
                bucket = types.setdefault(label, [])
                if key not in {str(x).upper() for x in bucket}:
                    bucket.append(key)
                added.append(code)
            elif owner == label:
                continue  # 已登记且名字一致，幂等
            else:
                # 前缀已登记但用户改了叫法：从旧标签移除，挂到新标签
                old = types.get(owner, [])
                types[owner] = [x for x in old if str(x).upper() != key]
                if not types[owner]:
                    del types[owner]
                bucket = types.setdefault(label, [])
                if key not in {str(x).upper() for x in bucket}:
                    bucket.append(key)
                updated.append({"code": code, "from": owner, "to": label})

        # 备份后原子写
        backup_dir = _make_rule_backup(username)
        tmp = str(RULES_PATH) + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rules, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, str(RULES_PATH))
        except OSError as e:
            raise SyncError(500, "写入 naming_rules.json 失败：%s" % e)

        # 关键：刷新模块级规则缓存，本次 apply 的 write_nodes() 才能用上新标签
        S.RULES = S.load_rules()
        _audit("register_kinds", username, added=added, updated=updated,
               backup=backup_dir.name if backup_dir else "")

    return {"ok": True, "added": added, "updated": updated,
            "instrument_types": {k: v for k, v in rules["instrument_types"].items()
                                 if not k.startswith("_") and isinstance(v, list)},
            "backup": backup_dir.name if backup_dir else ""}


def _make_rule_backup(username: str) -> Optional[Path]:
    """登记仪表类型前的单文件备份，便于回滚命名规则。"""
    ts = time.strftime("%Y%m%d_%H%M%S")
    d = HISTORY_DIR / ("rules_%s_%s" % (ts, uuid.uuid4().hex[:6]))
    try:
        d.mkdir(parents=True, exist_ok=False)
        if RULES_PATH.exists():
            shutil.copy2(str(RULES_PATH), str(d / "naming_rules.json"))
        (d / "manifest.json").write_text(
            json.dumps({"kind": "rules", "ts": ts, "user": username},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        return d
    except OSError:
        return None
