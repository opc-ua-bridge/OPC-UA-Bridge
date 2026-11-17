"""
定时自动采集调度器 V3（整分钟分桶版）

相对 V2 的四处关键改动：
1. 【取值口径】改用"整分钟分桶"取数（与月报表 monthly_report.py 完全同一套
   query_node 逻辑）：取该分钟内 timestamp 最早的一条。
   V2 用的是 ORDER BY id DESC LIMIT 1（读到哪算哪），且无任何新鲜度判断，
   断连时会拿旧值持续充数。
2. 【时间列】写入整分钟标签（如 15:40:00），语义是"这一分钟的数据"。
   V2 写的是 datetime.now()（写入时刻），比数据真实时刻晚 0~11 秒。
3. 【断连留空】该分钟桶内无记录 → 整行留空，不再拿旧值冒充。
4. 【对齐 + 补缺口】睡到下一个整分钟（干活耗时不再累积漂移）；
   启动时检测上次写到哪一分钟，自动补回停摆期间的缺口。

用法：
    python reporter/scheduler_v3.py                  # 常驻运行
    python reporter/scheduler_v3.py --once           # 只跑一次后退出
    python reporter/scheduler_v3.py --backfill-min 2880  # 调整补缺口上限
"""

import argparse
import os
import shutil
import sqlite3
import sys
import time
import logging
from logging.handlers import RotatingFileHandler
import signal
import urllib.request
import urllib.error
import urllib.parse
import json
from pathlib import Path
from datetime import datetime, timedelta

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from reporter.excel_report_v3 import (
    append_rows,
    monthly_output_path,
    get_last_row_time,
    read_headers,
    expected_headers_of,
)
from reporter.config import REPORT_CONFIG
# 复用月报表的分桶查询，保证两份报表口径完全一致
from reporter.monthly_report import query_node, safe_table_name

# ── 桥接器 API（启动时预热订阅，属冗余步骤） ────────
BRIDGE_API_BASE = "http://localhost:8000"


def _load_reporter_credentials():
    """从 .env 读取报表服务调用桥接器 API 的凭据。

    密码一律来自 .env（REPORTER_BRIDGE_USER / REPORTER_BRIDGE_PASSWORD），
    代码里不出现任何密码字面量。读取失败或未配置时返回空元组 —— 调用方据此跳过预热。
    刻意做成惰性加载：既不在 import 时做文件 IO，也不会因配置问题让模块加载失败
    （本文件是被 NSSM 常驻运行的生产脚本，import 挂掉等于报表停摆）。
    """
    try:
        from src.config.settings import settings
        return (settings.REPORTER_BRIDGE_USER or "",
                settings.REPORTER_BRIDGE_PASSWORD or "")
    except Exception:
        return ("", "")


def get_access_token(username: str, password: str, timeout: int = 10):
    """登录桥接器换取 JWT access token，失败返回 None。"""
    try:
        body = urllib.parse.urlencode(
            {"username": username, "password": password}
        ).encode()
        req = urllib.request.Request(
            f"{BRIDGE_API_BASE}/api/v1/auth/login",
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read())
        token = data.get("access_token")
        if token:
            logger.info(
                f"已获取桥接器 token（有效期 {data.get('expires_minutes', '?')} 分钟）"
            )
        return token
    except urllib.error.HTTPError as e:
        logger.warning(f"获取 token 失败: HTTP {e.code}（账密可能有误）")
        return None
    except Exception as e:
        logger.warning(f"获取 token 失败: {e}")
        return None


# ── 日志配置 ───────────────────────────────────────
# scheduler.log / alert.log 由本进程直接写，NSSM 的 AppRotate* 只管 stdout/stderr，
# 历史曾各涨到约 500MB。这里按大小轮转，单文件 50MB，保留 5 份。

LOG_DIR = ROOT / "reporter"
LOG_DIR.mkdir(parents=True, exist_ok=True)
LOG_MAX_BYTES = 50 * 1024 * 1024
LOG_BACKUP_COUNT = 5
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(message)s"


def _rotating_log_handler(filename: str) -> RotatingFileHandler:
    handler = RotatingFileHandler(
        LOG_DIR / filename,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    return handler


logging.basicConfig(
    level=logging.INFO,
    format=LOG_FORMAT,
    handlers=[
        logging.StreamHandler(),
        _rotating_log_handler("scheduler.log"),
    ],
)
logger = logging.getLogger(__name__)

alert_handler = _rotating_log_handler("alert.log")
alert_handler.setLevel(logging.WARNING)
logger.addHandler(alert_handler)

# ── 配置 ───────────────────────────────────────────

MAX_RETRIES = 3          # 单次采集最大重试次数
RETRY_INTERVAL = 5       # 重试间隔（秒）
ALERT_THRESHOLD = 3      # 连续失败多少次写告警

_running = True


def _handle_signal(sig, frame):
    global _running
    logger.info("收到停止信号，调度器即将退出...")
    _running = False


signal.signal(signal.SIGINT, _handle_signal)
signal.signal(signal.SIGTERM, _handle_signal)


# ── 分桶取数（与月报表同一套逻辑） ─────────────────

def fetch_range(conn, nodes: list[str], start_dt: datetime, end_dt: datetime) -> dict:
    """
    查询 [start_dt, end_dt) 范围内每分钟的值。

    返回: {'YYYY-MM-DD HH:MM': {node_id: value_or_None}, ...}
    某分钟某节点无记录 → 该节点不在内层 dict 中（写入时留空）。
    """
    start_iso = start_dt.strftime("%Y-%m-%dT%H:%M:%S")
    end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%S")

    per_node = {}
    for n in nodes:
        try:
            per_node[n] = query_node(conn, safe_table_name(n), start_iso, end_iso)
        except sqlite3.Error as e:
            logger.warning(f"查询节点失败 {n}: {e}")
            per_node[n] = {}

    # 转置：{节点: {分钟: 值}} → {分钟: {节点: 值}}
    out = {}
    for node_id, minute_map in per_node.items():
        for minute_key, val in minute_map.items():
            out.setdefault(minute_key, {})[node_id] = val
    return out


def build_rows(nodes: list[str], start_dt: datetime, end_dt: datetime,
               data: dict) -> list[tuple]:
    """按分钟生成待写入的行，缺失的分钟对应空 dict（整行留空）"""
    rows = []
    cur = start_dt
    while cur <= end_dt:
        key = cur.strftime("%Y-%m-%d %H:%M")
        ts_str = cur.strftime("%Y-%m-%d %H:%M:%S")
        rows.append((ts_str, data.get(key, {})))
        cur += timedelta(minutes=1)
    return rows


# ── 主逻辑 ────────────────────────────────────────

def warmup_subscriptions(nodes: list[str], timeout: int = 15) -> bool:
    """启动时通过桥接器 API 触发订阅。

    注意这是**冗余步骤**：桥接器在自身 lifespan 里 `add_nodes()` 已于启动时注册
    全部节点并开始采集，且节点清单与本模块同源（共用 config/nodes.py）。
    因此本函数失败不影响任何功能 —— 调用方只把它当"锦上添花"。
    """
    user, password = _load_reporter_credentials()
    if not (user and password):
        logger.info("未在 .env 配置 REPORTER_BRIDGE_USER/PASSWORD，跳过预热订阅"
                    "（桥接器启动时已自行订阅全部节点，预热为冗余步骤）")
        return False

    logger.info(f"预热订阅: 向 {BRIDGE_API_BASE} 发送 {len(nodes)} 个节点...")

    token = get_access_token(user, password)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    else:
        logger.warning("未取得 token，预热请求可能被拒绝（将直读 SQLite）")

    try:
        req = urllib.request.Request(
            f"{BRIDGE_API_BASE}/api/v1/nodes/batch-read",
            data=json.dumps(nodes).encode(),
            headers=headers,
        )
        r = urllib.request.urlopen(req, timeout=timeout)
        data = json.loads(r.read())
        good_count = sum(1 for item in data.get("results", []) if item.get("quality") == "Good")
        logger.info(f"预热订阅完成: {good_count}/{len(nodes)} 个节点已收到数据")
        return good_count > 0
    except urllib.error.HTTPError as e:
        if e.code == 401:
            logger.warning("预热订阅失败: 401 未授权（账密或 token 有误），将直读 SQLite")
        else:
            logger.warning(f"预热订阅失败: HTTP {e.code}，将直读 SQLite")
        return False
    except urllib.error.URLError as e:
        logger.warning(f"预热订阅失败（桥接器不可用，将直读 SQLite）: {e.reason}")
        return False
    except Exception as e:
        logger.warning(f"预热订阅异常: {e}")
        return False


def _is_file_locked(filepath: str) -> bool:
    """检测文件是否被其他进程占用（Excel 打开中）"""
    try:
        with open(filepath, "a"):
            pass
        return False
    except PermissionError:
        return True


# ── 报表结构指纹（用于检测节点清单变化） ─────────────

def _meta_path(output_file: Path) -> Path:
    """结构记录文件：与报表同名，后缀 .meta.json"""
    return output_file.with_suffix(".meta.json")


def _load_meta(output_file: Path):
    """
    读取上次写入报表时的列头指纹。
    无记录 / 记录损坏 → 返回 None（调用方按"需重建"处理，安全兜底）。
    """
    p = _meta_path(output_file)
    try:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8")).get("headers")
    except Exception as e:
        logger.warning(f"报表结构记录读取失败（将重建）: {e}")
    return None


def _save_meta(output_file: Path, headers: list):
    p = _meta_path(output_file)
    try:
        p.write_text(
            json.dumps(
                {"headers": headers,
                 "updated": datetime.now().isoformat(timespec="seconds")},
                ensure_ascii=False),
            encoding="utf-8")
    except Exception as e:
        logger.error(f"写入报表结构记录失败: {e}")


def _archive_old_report(output_file: Path) -> str:
    """把旧报表移到 output/rebuilt/ 归档，返回归档路径"""
    d = output_file.parent / "rebuilt"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = d / f"{output_file.stem}-rebuilt-{stamp}{output_file.suffix}"
    try:
        shutil.move(str(output_file), str(dst))
        logger.warning(f"节点清单已变化，旧报表归档至: {dst}")
        return str(dst)
    except Exception as e:
        # 归档失败（如回收站不可用、跨卷 move 失败）时，也必须保证旧文件消失：
        # 否则旧文件留在原地，append_rows 会走"覆盖前 N 列"分支，
        # 重建失效、多余列永久残留（即之前「氧化」的残留问题）。
        logger.warning(f"归档旧报表失败（{e}），改为直接删除旧报表以保证重建生效")
        try:
            os.remove(str(output_file))
            logger.warning(f"已删除旧报表: {output_file}")
        except Exception as e2:
            logger.error(f"删除旧报表失败，重建将退化为覆盖模式: {e2}")
        return ""


def run_once(db_path: str, nodes: list[str], output_file: Path,
             target_minute: datetime, backfill_minutes: int) -> bool:
    """
    执行一次：补齐 (上次写入分钟, target_minute] 区间的所有分钟。

    返回 True=成功 / False=失败 / None=文件被占用（跳过，不计失败）
    """
    if output_file.exists() and _is_file_locked(str(output_file)):
        logger.debug("Excel 被占用，跳过本轮写入")
        return None

    # ── 结构检测：当前节点清单是否与上次写入时一致 ──
    exp_headers = expected_headers_of(nodes)
    last_headers = _load_meta(output_file)
    rebuild = (last_headers != exp_headers)

    month_start = target_minute.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    if rebuild:
        # 清单变了（新增/删除/顺序调整）：旧文件的历史行会与新列头错位，
        # 且删掉的列会永久残留。因此归档旧文件并从月初整月重算。
        if output_file.exists():
            _archive_old_report(output_file)
        start = month_start
        logger.warning(
            f"检测到节点清单变化（{len(last_headers or [])} → {len(exp_headers)} 列），"
            f"重建当月报表，回填起点 {start.strftime('%Y-%m-%d %H:%M')}"
        )
        last = None
    else:
        # 结构未变：确定补缺口的起点
        last = get_last_row_time(output_file)
        if last is None:
            if output_file.exists():
                # 文件在、却读不出任何历史行 = 残/空表（常见于进程在写的过程中被停掉）。
                # 此时绝不能只补最近 N 分钟，否则月初到现在的行会被永久丢掉。
                # 数据源是 SQLite，从月初整月重算是安全的。
                start = month_start
                logger.warning(
                    f"报表存在但读不出历史行（疑似残文件），从月初重建: "
                    f"{start.strftime('%Y-%m-%d %H:%M')}"
                )
            else:
                start = target_minute - timedelta(minutes=backfill_minutes - 1)
                logger.info(f"报表为空，首次回填最近 {backfill_minutes} 分钟")
        else:
            # 兼容 V2 旧口径文件：其时间列是"写入时刻"，秒位通常非 00。
            # 统一向下取整到分钟再 +1，保证新写入的行始终是整分钟标签。
            if last.second != 0:
                logger.warning(
                    f"检测到旧口径历史（末行 {last.strftime('%Y-%m-%d %H:%M:%S')} 非整分钟），"
                    f"从下一个整分钟开始写入"
                )
            start = last.replace(second=0, microsecond=0) + timedelta(minutes=1)

    # 跨月不回填（上月数据由月报表负责）
    if start < month_start:
        start = month_start
        logger.info(f"缺口跨越上月，本文件仅从 {start.strftime('%Y-%m-%d %H:%M')} 开始回填")

    # 截断到上限，避免超长回填拖慢启动。
    # 但「清单变化触发的重建」必须整月重算，否则历史行会与新列头错位。
    if not rebuild and target_minute - start > timedelta(minutes=backfill_minutes - 1):
        start = target_minute - timedelta(minutes=backfill_minutes - 1)
        logger.warning(f"缺口超过 {backfill_minutes} 分钟，仅回填最近部分（更早请用月报表补）")

    if start > target_minute:
        return True  # 已是最新，无需写入

    try:
        conn = sqlite3.connect(db_path, timeout=10)
    except sqlite3.Error as e:
        logger.error(f"无法连接 SQLite ({db_path}): {e}")
        return False

    try:
        # 查询区间为 [start, target_minute + 1min)
        end_exclusive = target_minute + timedelta(minutes=1)
        data = fetch_range(conn, nodes, start, end_exclusive)
        rows = build_rows(nodes, start, target_minute, data)

        empty_rows = sum(1 for _, vm in rows if not vm)
        written = append_rows(nodes=nodes, rows=rows, output_path=str(output_file))
        if empty_rows:
            logger.warning(
                f"本批 {written} 行中有 {empty_rows} 行无数据（断连留空）"
            )
        # 记录本次的列头指纹，供下一轮比对结构是否变化
        _save_meta(output_file, exp_headers)
        return True
    except PermissionError:
        logger.debug("Excel 写入时被占用，跳过本轮")
        return None
    except Exception as e:
        logger.error(f"报表生成失败: {e}", exc_info=True)
        return False
    finally:
        try:
            conn.close()
        except Exception:
            pass


def run_once_with_retry(db_path: str, nodes: list[str], output_file: Path,
                        target_minute: datetime, backfill_minutes: int) -> bool:
    """带重试的单次采集。文件锁定不算失败，不触发重试。"""
    for attempt in range(1, MAX_RETRIES + 1):
        result = run_once(db_path, nodes, output_file, target_minute, backfill_minutes)
        if result is True:
            return True
        if result is None:
            return True
        if attempt < MAX_RETRIES:
            logger.info(f"第 {attempt}/{MAX_RETRIES} 次失败，{RETRY_INTERVAL}秒后重试...")
            time.sleep(RETRY_INTERVAL)
    return False


def _next_tick(interval_min: int = 1) -> datetime:
    """下一个「interval 对齐」的整分钟边界：interval=5 → :00/:05/:10 …"""
    now = datetime.now()
    base = now.replace(second=0, microsecond=0)
    slot = ((base.minute // interval_min) + 1) * interval_min
    return base.replace(minute=0) + timedelta(minutes=slot)


def _sleep_until_next_tick(interval_min: int = 1):
    """睡到下一个 interval 边界（干活耗时不再累积漂移）"""
    now = datetime.now()
    next_tick = _next_tick(interval_min)
    wait = (next_tick - now).total_seconds()
    if wait <= 0:
        return
    # 分片 sleep，便于响应停止信号
    end_time = time.time() + wait
    while _running and time.time() < end_time:
        time.sleep(min(1.0, max(0.0, end_time - time.time())))


# ── 单实例互斥（防止多个调度器抢写同一张报表）──────────

_INSTANCE_FH = None  # 必须全程持有句柄，否则被 GC 关闭后锁即失效


def _acquire_file_lock(lock_path: Path) -> bool:
    """
    用 Windows 文件独占锁保证同一时刻只有一个调度器在写报表。

    为什么不用「枚举进程、PID 最小者当领导」：本机 python 服务是两层结构 ——
    venv 启动器（D:\\opcua_venv\\Scripts\\python.exe，1 线程 3MB，不跑业务代码）
    拉起真正的解释器子进程，两者命令行完全相同。按 PID 比较会把真正干活的
    子进程判成「重复实例」而让它停摆，报表直接停更。
    文件锁只挡真正重复启动的第二个调度器，不受这层启动器影响。

    进程崩溃或被杀时锁由系统自动释放，不会留下死锁。
    """
    global _INSTANCE_FH
    try:
        import msvcrt
    except ImportError:
        logger.warning("非 Windows 环境，跳过单实例锁")
        return True
    try:
        fh = open(str(lock_path), "a+b")
    except PermissionError:
        # Windows 上被别的实例独占时，open 这一步就会被拒
        return False
    except Exception as e:
        logger.warning(f"单实例锁不可用（{e}），继续启动")
        return True
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        return False
    except Exception as e:
        logger.warning(f"单实例锁不可用（{e}），继续启动")
        fh.close()
        return True
    # 关键：必须先把手柄交给全局，再写 PID。
    # 反过来的话，写 PID 一旦抛异常（实测会 PermissionError），
    # 句柄只是局部变量、函数返回即被 GC，锁当场失效 —— 两个进程会同时抢到锁。
    _INSTANCE_FH = fh
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()).encode())
        fh.flush()
    except Exception:
        # 写 PID 只是留痕，失败不影响互斥（锁此时已经拿到）
        pass
    return True


def _wait_for_lock(lock_path: Path) -> bool:
    """
    已有实例在写报表时转入待命，直到拿到锁或收到停止信号。

    注意：这里不能 sys.exit —— NSSM 一旦发现进程退出会判定服务失败，
    并把整个进程树（含正在写报表的那个）一起杀掉。
    """
    logger.warning(
        f"已有调度器实例在写报表（锁 {lock_path.name}），"
        f"本进程（PID {os.getpid()}）转入待命")
    while _running:
        if _acquire_file_lock(lock_path):
            logger.warning("前任实例已释放，本进程接管报表写入")
            return True
        time.sleep(30)
    return False


def main():
    parser = argparse.ArgumentParser(description="OPC UA 报表调度器 V3（整分钟分桶版）")
    parser.add_argument("--db", default=str(ROOT / "data" / "history.db"),
                        help="SQLite 数据库路径")
    parser.add_argument("--outdir", default=REPORT_CONFIG["output_dir"])
    parser.add_argument("--once", action="store_true",
                        help="只跑一次后退出")
    parser.add_argument("--backfill-min", type=int, default=1440,
                        help="启动补缺口上限（分钟），默认 1440（1天）")
    parser.add_argument("--interval-min", type=int, default=5,
                        help="写入间隔（分钟），默认 5；报表在下个间隔边界更新，"
                             "如 :00/:05/:10。数据采集仍逐分钟存 SQLite，"
                             "报表只是延后 N 分钟显示，数据不会丢")
    args = parser.parse_args()

    nodes = REPORT_CONFIG["fixed_nodes"]
    db_path = str(Path(args.db).resolve())
    output_dir = Path(args.outdir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    # 同一时刻只允许一个调度器写报表（防止手动重复启动时两个进程抢写）
    lock_path = output_dir / ".scheduler.lock"
    if not _acquire_file_lock(lock_path):
        if not _wait_for_lock(lock_path):
            return

    output_file = monthly_output_path(output_dir)

    if not Path(db_path).exists():
        logger.error(f"SQLite 数据库不存在: {db_path}")
        logger.error("请先启动桥接器以创建历史数据库")
        sys.exit(1)

    logger.info(
        f"调度器 V3 启动 | 节点: {len(nodes)}个 | 文件: {output_file} | 数据源: SQLite"
    )
    logger.info(f"数据库: {db_path}")
    logger.info(f"取值口径: 整分钟分桶（与月报表一致），断连留空")
    logger.info(f"补缺口上限: {args.backfill_min} 分钟")
    logger.info(f"写入间隔: {args.interval_min} 分钟（下次写入 {_next_tick(args.interval_min).strftime('%H:%M')}）")
    logger.info("按 Ctrl+C 停止")

    warmup_subscriptions(nodes)

    # 目标 = 上一整分钟（刚过去的那一分钟数据才完整）
    def current_target():
        return datetime.now().replace(second=0, microsecond=0) - timedelta(minutes=1)

    if args.once:
        ok = run_once_with_retry(db_path, nodes, output_file,
                                 current_target(), args.backfill_min)
        if not ok:
            logger.error("单次采集失败（已重试）")
            sys.exit(1)
        return

    success_count = 0
    fail_count = 0
    consecutive_fails = 0
    prev_file = None

    while _running:
        output_file = monthly_output_path(output_dir)

        # ── 跨月保护：先把上一份月度报表的尾巴补齐到上月 23:59 ──
        # output_file 每轮按当前时间重算，一旦跨月就立刻切到新月文件，
        # 上月报表会永久停在最后写入的那一分钟；
        # 写成 5 分钟间隔后会固定丢掉上月最后 4 行（23:56~23:59），必须补。
        if prev_file is not None and output_file != prev_file and prev_file.exists():
            prev_month_end = (current_target().replace(day=1, hour=0, minute=0)
                              - timedelta(minutes=1))
            logger.warning(
                f"检测到跨月：先补齐上月报表 {prev_file.name} 至 "
                f"{prev_month_end.strftime('%Y-%m-%d %H:%M')}"
            )
            try:
                run_once_with_retry(db_path, nodes, prev_file,
                                    prev_month_end, args.backfill_min)
                logger.warning(f"月末 flush 完成: {prev_file.name}")
            except Exception as e:
                logger.error(f"月末 flush 失败（可用 --once 手工补）: {e}")
        prev_file = output_file

        ok = run_once_with_retry(db_path, nodes, output_file,
                                 current_target(), args.backfill_min)
        if ok:
            success_count += 1
            if consecutive_fails > 0:
                logger.info(f"恢复正常（之前连续失败 {consecutive_fails} 次）")
            consecutive_fails = 0
        else:
            fail_count += 1
            consecutive_fails += 1
            if consecutive_fails == ALERT_THRESHOLD:
                logger.warning(
                    f"⚠️ 连续失败 {ALERT_THRESHOLD} 次！"
                    f"可能原因: SQLite 不可用 / Excel 被锁定 / 磁盘满"
                )
            elif consecutive_fails > ALERT_THRESHOLD and consecutive_fails % 10 == 0:
                logger.warning(f"⚠️ 连续失败已持续 {consecutive_fails} 次，仍未恢复")

        _sleep_until_next_tick(args.interval_min)

    logger.info(
        f"调度器 V3 退出 | 成功: {success_count} | 失败: {fail_count}"
    )


if __name__ == "__main__":
    main()
