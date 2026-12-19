"""看板账号存储（多用户）。

设计要点
--------
1. 独立库：``data/users.db``，与 18GB 的 history.db 完全隔离，避免历史库
   归档/损坏时把账号一起弄丢，也避免账号操作被历史库的大事务阻塞。
2. 密码永不存明文：``hashlib.scrypt``（n=2^14, r=8, p=1, dklen=32，随机盐）。
   选 scrypt 而不是 passlib[bcrypt] 的原因：零第三方依赖，且不存在
   "password cannot be longer than 72 bytes" 的截断坑。
3. 迁移动作只发生一次：users 表为空时，把 .env 里的 DASHBOARD_USERNAME /
   DASHBOARD_PASSWORD 建成第一个管理员。之后 .env 里的明文密码彻底失效，
   不再存在"两套凭据并存"的缝隙。
4. TOTP 密钥按用户单独存（base32）。不加密存储是有意为之：若用 SECRET_KEY
   派生密钥加密，一旦轮换 SECRET_KEY 会导致所有人动态口令静默失效、集体
   登不上看板 —— 对工业现场来说这个故障模式比"密钥文件可读"更糟。
   代价是 data/users.db 必须跟 .env 同级保护（已在 .gitignore 排除）。

所有函数都是同步阻塞的（sqlite + scrypt），调用方请用
``await asyncio.to_thread(...)`` 包一层，别把 uvloop 事件循环堵死。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config.settings import settings

# 项目根：opcua_api_bridge/
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = _PROJECT_ROOT / "data" / "users.db"

# scrypt 参数：约 100ms/次，单向暴力破解成本高，登录时又不至于卡住
_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SALT_LEN = 16

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD_LEN = 6

ROLE_ADMIN = "admin"
ROLE_VIEWER = "viewer"

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS users (
    username       TEXT PRIMARY KEY,
    password_hash  TEXT NOT NULL,
    role           TEXT NOT NULL DEFAULT 'viewer',
    display_name   TEXT NOT NULL DEFAULT '',
    totp_secret    TEXT NOT NULL DEFAULT '',
    active         INTEGER NOT NULL DEFAULT 1,
    must_change_pw INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL,
    last_login_at  REAL
);
CREATE INDEX IF NOT EXISTS idx_users_active ON users(active);

-- 看板搜索框历史：按账号隔离，永久保留（仅用户主动删/清空）。
-- 同一账号同一关键词只留一条，重复搜索累加 hit_count 并把 updated_at 顶到最新。
CREATE TABLE IF NOT EXISTS search_history (
    username   TEXT NOT NULL,
    keyword    TEXT NOT NULL,
    hit_count  INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (username, keyword)
);
CREATE INDEX IF NOT EXISTS idx_search_history_user ON search_history(username, updated_at DESC);
"""


# --------------------------------------------------------------------------
# 底层连接
# --------------------------------------------------------------------------
def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


# --------------------------------------------------------------------------
# 密码哈希
# --------------------------------------------------------------------------
def hash_password(password: str) -> str:
    """生成 scrypt 哈希串：``scrypt$n$r$p$salt_b64$hash_b64``"""
    salt = os.urandom(_SALT_LEN)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_SCRYPT_DKLEN,
        maxmem=64 * 1024 * 1024,
    )
    return "scrypt$%d$%d$%d$%s$%s" % (
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode(),
        base64.b64encode(dk).decode(),
    )


def verify_hash(password: str, stored: str) -> bool:
    """校验密码。任何格式异常一律判失败，绝不放行。"""
    try:
        algo, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt_b64),
            n=int(n), r=int(r), p=int(p), dklen=_SCRYPT_DKLEN,
            maxmem=64 * 1024 * 1024,
        )
        return hmac.compare_digest(dk, base64.b64decode(hash_b64))
    except Exception:
        return False


# --------------------------------------------------------------------------
# 建表与首次迁移
# --------------------------------------------------------------------------
def init_user_db() -> Dict[str, Any]:
    """建表；users 表为空时把 .env 里的账号迁进来（只迁一次）。

    返回 ``{"bootstrapped": bool, "username": str|None, "user_count": int}``
    """
    result: Dict[str, Any] = {"bootstrapped": False, "username": None, "user_count": 0}
    with _connect() as conn:
        conn.executescript(_CREATE_SQL)
        cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        result["user_count"] = int(cnt)
        if cnt == 0:
            env_user = (settings.DASHBOARD_USERNAME or "").strip()
            env_pass = (settings.DASHBOARD_PASSWORD or "").strip()
            if env_user and env_pass:
                conn.execute(
                    "INSERT INTO users (username, password_hash, role, display_name,"
                    " totp_secret, active, must_change_pw, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    # must_change_pw 置 1：引导建出的 admin 用的是 .env 里的出厂密码
                    # （换厂场景约定 000000），首次登录必须改密；前端检测该标记
                    # 自动弹出账号设置页，改密后自动清除。管理员在"用户管理"里
                    # 给别人重置密码时也置 1。
                    (env_user, hash_password(env_pass), ROLE_ADMIN, "系统管理员",
                     (settings.DASHBOARD_TOTP_SECRET or "").strip(), 1, 1, time.time()),
                )
                result["bootstrapped"] = True
                result["username"] = env_user
                result["user_count"] = 1
    return result


# --------------------------------------------------------------------------
# 查询
# --------------------------------------------------------------------------
def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "username": row["username"],
        "password_hash": row["password_hash"],
        "role": row["role"],
        "display_name": row["display_name"],
        "totp_secret": row["totp_secret"],
        "active": bool(row["active"]),
        "must_change_pw": bool(row["must_change_pw"]),
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
    }


def public_user(u: Dict[str, Any]) -> Dict[str, Any]:
    """脱敏后返回给前端：绝不携带 password_hash / totp_secret。"""
    return {
        "username": u["username"],
        "role": u["role"],
        "display_name": u["display_name"],
        "active": u["active"],
        "totp_bound": bool(u["totp_secret"]),
        "must_change_pw": u["must_change_pw"],
        "created_at": u["created_at"],
        "last_login_at": u["last_login_at"],
    }


def get_user(username: str) -> Optional[Dict[str, Any]]:
    if not username:
        return None
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ?", (username.strip(),)
        ).fetchone()
    return _row_to_dict(row) if row else None


def list_users() -> List[Dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM users ORDER BY "
            "CASE role WHEN 'admin' THEN 0 ELSE 1 END, username"
        ).fetchall()
    return [public_user(_row_to_dict(r)) for r in rows]


def any_totp_bound() -> bool:
    """是否有人绑了动态口令（前端据此决定要不要显示动态口令输入框）。"""
    with _connect() as conn:
        n = conn.execute(
            "SELECT COUNT(*) FROM users WHERE totp_secret != '' AND active = 1"
        ).fetchone()[0]
    return int(n) > 0


# --------------------------------------------------------------------------
# 写操作
# --------------------------------------------------------------------------
def verify_password(username: str, password: str) -> Optional[Dict[str, Any]]:
    """密码正确且账号启用时返回用户字典，否则 None。"""
    u = get_user(username)
    if not u or not u["active"]:
        return None
    if not verify_hash(password or "", u["password_hash"]):
        return None
    return u


def touch_login(username: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE users SET last_login_at = ? WHERE username = ?",
            (time.time(), username),
        )


def create_user(username: str, password: str, role: str = ROLE_VIEWER,
                display_name: str = "") -> None:
    uname = (username or "").strip()
    if not USERNAME_RE.match(uname):
        raise ValueError("账号只能由字母、数字、下划线、点、横线组成，长度 3-32 位")
    if len(password or "") < MIN_PASSWORD_LEN:
        raise ValueError(f"密码至少 {MIN_PASSWORD_LEN} 位")
    if role not in (ROLE_ADMIN, ROLE_VIEWER):
        raise ValueError("角色只能是 admin 或 viewer")
    if get_user(uname):
        raise ValueError(f"账号 {uname} 已存在")
    with _connect() as conn:
        conn.execute(
            "INSERT INTO users (username, password_hash, role, display_name,"
            " totp_secret, active, must_change_pw, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (uname, hash_password(password), role, (display_name or "").strip()[:32],
             "", 1, 0, time.time()),
        )


def delete_user(username: str) -> None:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM users WHERE username = ?", (username,))
        if cur.rowcount == 0:
            raise ValueError(f"账号 {username} 不存在")


def set_password(username: str, new_password: str, force_change: bool = False) -> None:
    """改密码。force_change=True 时该账号下次登录会被提示改密码（管理员帮别人重置时用）。"""
    if len(new_password or "") < MIN_PASSWORD_LEN:
        raise ValueError(f"密码至少 {MIN_PASSWORD_LEN} 位")
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE users SET password_hash = ?, must_change_pw = ? WHERE username = ?",
            (hash_password(new_password), 1 if force_change else 0, username),
        )
        if cur.rowcount == 0:
            raise ValueError(f"账号 {username} 不存在")


def clear_must_change_pw(username: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE users SET must_change_pw = 0 WHERE username = ?", (username,)
        )


def set_active(username: str, active: bool) -> None:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE users SET active = ? WHERE username = ?",
            (1 if active else 0, username),
        )
        if cur.rowcount == 0:
            raise ValueError(f"账号 {username} 不存在")


def set_totp_secret(username: str, secret: str) -> None:
    """写入/清空某人的 TOTP 密钥（base32）。传空串 = 解绑。"""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE users SET totp_secret = ? WHERE username = ?",
            ((secret or "").strip(), username),
        )
        if cur.rowcount == 0:
            raise ValueError(f"账号 {username} 不存在")


def admin_count() -> int:
    with _connect() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) FROM users WHERE role='admin' AND active=1"
        ).fetchone()[0])


# --------------------------------------------------------------------------
# 看板搜索历史（按账号隔离，永久保留，仅用户主动删除）
# --------------------------------------------------------------------------
def add_search_history(username: str, keyword: str) -> None:
    """记录一次搜索。同一账号同一关键词累加次数并顶到最新；空词忽略。

    永久保留：系统不做任何自动过期/淘汰，只有用户主动删除单条或清空才会消失。
    """
    kw = (keyword or "").strip()
    if not kw or not username:
        return
    now = time.time()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO search_history (username, keyword, hit_count, created_at, updated_at)"
            " VALUES (?,?,1,?,?)"
            " ON CONFLICT(username, keyword) DO UPDATE SET"
            " hit_count = hit_count + 1, updated_at = excluded.updated_at",
            (username, kw[:100], now, now),
        )


def list_search_history(username: str, limit: int = 50) -> List[Dict[str, Any]]:
    """某账号的搜索历史，按最近使用倒序。"""
    if not username:
        return []
    with _connect() as conn:
        rows = conn.execute(
            "SELECT keyword, hit_count, created_at, updated_at FROM search_history"
            " WHERE username = ? ORDER BY updated_at DESC LIMIT ?",
            (username, max(1, min(int(limit or 50), 200))),
        ).fetchall()
    return [{"keyword": r["keyword"], "hit_count": int(r["hit_count"]),
             "updated_at": r["updated_at"]} for r in rows]


def delete_search_history(username: str, keyword: str) -> None:
    """删除某账号的一条搜索记录（关键词精确匹配，不影响其它账号）。"""
    if not username:
        return
    with _connect() as conn:
        conn.execute(
            "DELETE FROM search_history WHERE username = ? AND keyword = ?",
            (username, (keyword or "").strip()),
        )


def clear_search_history(username: str) -> None:
    """清空某账号的全部搜索记录（不影响其它账号）。"""
    if not username:
        return
    with _connect() as conn:
        conn.execute("DELETE FROM search_history WHERE username = ?", (username,))
