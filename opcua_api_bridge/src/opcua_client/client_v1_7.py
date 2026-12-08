"""
OPC UA 客户端核心模块（自适应采集模式 + 推送超时检测）
Author: WorkBuddy SRE
Version: 7.1.0

关键设计：
- 默认保持长连接 + 订阅，数据持续推送（秒级），全部写入 SQLite
- 检测到 Session 被占用（BadTooManySessions）时自动让出
- TCP 端口预检：区分网络未就绪（30s 短退避）和真正连接失败（1800s 长退避）
- 推送超时检测：N 秒内未收到任何推送 → 视为连接异常 → 断开重连
- 心跳写入：定期将缓存值写入 SQLite（source=heartbeat），保证时间序列连续
- API 层只从内存缓存读取，无阻塞
"""

import asyncio
import importlib
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any, List, Set

from asyncua import Client as AsyncClient, ua
import structlog

from src.config.settings import settings
from src.monitoring.metrics import (
    OPC_CONNECTION_STATUS,
    OPC_REQUEST_COUNT,
    OPC_REQUEST_DURATION,
    OPC_NODE_COUNT,
    OPC_COLLECT_COUNT,
    OPC_PUSH_TIMEOUT_COUNT,
    OPC_HEARTBEAT_COUNT,
)
from src.storage import HistoryDB

logger = structlog.get_logger()

# ── 云端 MySQL（TDSQL-C）实时同步配置 ──────────────────────────────
_CLOUD_MYSQL = None

def _get_cloud_mysql():
    """延迟加载云端 MySQL 连接配置（从上层 cloud_config 读取）"""
    global _CLOUD_MYSQL
    if _CLOUD_MYSQL is None:
        import os
        from pathlib import Path
        _cfg = {}
        # 尝试从环境变量或上层 cloud_config 读取
        try:
            cfg_path = Path(__file__).parent.parent.parent / "20260402160254" / "cloud" / "cloud_config.py"
            if cfg_path.exists():
                import importlib.util
                spec = importlib.util.spec_from_file_location("cloud_config", cfg_path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                CLOUD_MYSQL = getattr(mod, 'CLOUD_MYSQL', {})
                _CLOUD_MYSQL = {
                    "host": CLOUD_MYSQL.get("host", os.environ.get("CLOUD_MYSQL_HOST", "")),
                    "port": int(CLOUD_MYSQL.get("port", os.environ.get("CLOUD_MYSQL_PORT", "21397"))),
                    "user": CLOUD_MYSQL.get("user", os.environ.get("CLOUD_MYSQL_USER", "opcua_user")),
                    "password": CLOUD_MYSQL.get("password", os.environ.get("CLOUD_MYSQL_PASSWORD", "")),
                    "database": CLOUD_MYSQL.get("database", os.environ.get("CLOUD_MYSQL_DATABASE", "opcua_db")),
                }
            else:
                _CLOUD_MYSQL = {
                    "host": os.environ.get("CLOUD_MYSQL_HOST", ""),
                    "port": int(os.environ.get("CLOUD_MYSQL_PORT", "21397")),
                    "user": os.environ.get("CLOUD_MYSQL_USER", "opcua_user"),
                    "password": os.environ.get("CLOUD_MYSQL_PASSWORD", ""),
                    "database": os.environ.get("CLOUD_MYSQL_DATABASE", "opcua_db"),
                }
        except Exception:
            _CLOUD_MYSQL = {
                "host": os.environ.get("CLOUD_MYSQL_HOST", ""),
                "port": int(os.environ.get("CLOUD_MYSQL_PORT", "21397")),
                "user": os.environ.get("CLOUD_MYSQL_USER", "opcua_user"),
                "password": os.environ.get("CLOUD_MYSQL_PASSWORD", ""),
                "database": os.environ.get("CLOUD_MYSQL_DATABASE", "opcua_db"),
            }
    return _CLOUD_MYSQL


def _sync_values_to_cloud(cache_snapshot: dict, cloud_cfg: dict):
    """
    将缓存快照批量 UPSERT 到云端 node_latest 表。
    在线程池中执行（run_in_executor），不阻塞事件循环。
    """
    if not cache_snapshot:
        return

    try:
        import pymysql

        conn = pymysql.connect(
            host=cloud_cfg.get("host", ""),
            port=int(cloud_cfg.get("port", 21397)),
            user=cloud_cfg.get("user", ""),
            password=cloud_cfg.get("password", ""),
            database=cloud_cfg.get("database", "opcua_db"),
            connect_timeout=5,
        )
        cur = conn.cursor()

        sql = """
            INSERT INTO node_latest (node_id, value, quality, timestamp, updated_at)
            VALUES (%s, %s, %s, NOW(3), NOW(3))
            ON DUPLICATE KEY UPDATE
                value = VALUES(value),
                quality = VALUES(quality),
                timestamp = VALUES(timestamp),
                updated_at = NOW(3)
        """

        for node_id, cached in cache_snapshot.items():
            val = cached.get("value")
            if val is None:
                continue
            try:
                numeric_val = round(float(val), 2) if val is not None else None
            except (ValueError, TypeError):
                numeric_val = val

            cur.execute(sql, (
                node_id,
                numeric_val,
                cached.get("quality", "Good"),
            ))

        conn.commit()
        conn.close()
    except Exception:
        pass  # 云端同步失败不影响主流程，静默忽略

# 缓存数据过期时间（秒），超过此时间缓存数据视为过期
CACHE_STALE_TIMEOUT = 120

# 推送超时：N 秒内未收到任何 datachange_notification → 视为连接异常。
# 原 300s 偏保守：活性探测每 ALIVE_PROBE_INTERVAL(60s) 一次，服务器真挂时下一次探测即失败，
# 等 300s 等于白等 5 轮。改为 120s = 容忍连续 2 次探测失败才判死，既不抖动也不迟钝。
PUSH_TIMEOUT = 120

# 普通连接失败后退避时间（秒）
CONNECT_FAIL_BACKOFF = 1800

# 连接成功后等待首次推送的宽限期（秒）
INITIAL_GRACE = 15

# 推送超时/首次推送失败后的重连退避阶梯（秒）：连续失败才逐级加长，连接成功即清零。
#   原先固定 500s，理由是「给服务器时间释放旧 Session」——但该理由只在
#   「服务器还在跑、只是 Session 未回收」时成立；若服务器是**重启**，
#   服务端 Session 已被清空，这 500s 纯属白等（代码无法区分这两种情况）。
#   折中：首次快速试探 20s（服务器已就绪的场景立即恢复），失败再逐级保守。
#   激进度的安全性由 SESSION_FULL_* 兜底：万一 20s 撞上旧 Session，只会软退避重试，
#   不再像过去那样直接自杀等人工。最坏情况仍回到 500s，不劣于原逻辑。
PUSH_BACKOFF_LADDER = (20, 60, 180, 500)

# Session 满时的软重试策略。
#   背景：session_timeout 放宽到 600000ms(10 分钟) 后，连接非正常断开时旧 Session
#   最长要 10 分钟才被服务器回收，抢着重连就会撞 BadTooManySessions。
#   旧逻辑：撞上即 os._exit(2)。但 NSSM 实配 AppRestartDelay=60s 无条件重启（与
#   当年注释"不重启"相反，2026-12-07 日志实锤），自杀只会形成重启风暴、断链 16 分钟。
#   新逻辑（2026-12-07 定版）：前 2 次快速软重试（120/300s），耗尽后转入
#   SESSION_FULL_SLOW_RETRY=30s 无限慢重试，进程保活永不自杀，孤儿释放后自然连上。
SESSION_FULL_MAX_RETRY = 2
SESSION_FULL_BACKOFF = (120, 300)
# 软重试耗尽后的无限慢重试间隔（2026-12-08 定版：300 → 30）。
# 被拒的 create_session 不占槽位，30s 一次敲门无害且抢得更快：
# session_timeout=180s ⇒ 孤儿最迟 180s 释放，30s 一试，
# 释放后最多 30s 内连上，恢复上界 ≈ 210s（旧 600s+300s ≈ 900s）。
SESSION_FULL_SLOW_RETRY = 30

# 网络不可达时的退避策略（区别于正常连接失败的 1800s）。
# 场景：开机后网络栈未就绪 / 路由未建立 / 网线未插 / 交换机或服务器断电。
# 这类故障的恢复通常很快（网络一通立即可达），所以先用较短的固定间隔快速试探，
# 让恢复延迟上界只有 30s。
# 但长时间不可达必须逐级加长：原先固定 30s 的后果是服务器宕机期间每 30s
# 无脑重连一次（实测日志累计 306 次），且运维从界面上看不出故障已持续多久。
# 折中：前 NETWORK_FAST_RETRY 次保持 30s（约 90 秒，覆盖开机与瞬断），
# 之后按 NETWORK_BACKOFF_LADDER 逐级加长到 300s 封顶。
NETWORK_UNREACHABLE_BACKOFF = 30          # 首档：快速试探间隔
NETWORK_FAST_RETRY = 3                    # 前 N 次用首档（3×30s=90s，够覆盖开机/瞬断）
NETWORK_BACKOFF_LADDER = (60, 120, 300)   # 超出后逐级加长，300s 封顶

# TCP 预检超时（秒）
NETWORK_CHECK_TIMEOUT = 5

# 心跳间隔：每 N 秒将缓存值强制写入 SQLite（保证时间序列连续）
HEARTBEAT_INTERVAL = 10

# 活性探测间隔（秒）：定期读 ServerState 证明链路存活。
# 必须小于 PUSH_TIMEOUT，才能在数据静止（值都没变）时持续刷新存活时间，避免误判断链。
ALIVE_PROBE_INTERVAL = 60

# 活性探测连续失败达到该次数即认定链路不可用（心跳停止写库，避免旧值伪装成正常数据）
ALIVE_FAIL_THRESHOLD = 2

# 订阅推送数据写入 SQLite 的批量 buffer 配置
WRITE_BUFFER_SIZE = 50
WRITE_BUFFER_TIMEOUT = 2  # 秒

# 浏览节点临时连接的超时（秒）
BROWSE_TIMEOUT = 15

# Prometheus 指标已统一集中到 src/monitoring/metrics.py（P2-26）。
# metrics.get_or_create 会复用默认注册表中已存在的同名对象，
# 因此即使同一进程里还导入了冻结版 client.py，也不会再触发重复注册。


class OPCQuality:
    GOOD = "Good"
    UNCERTAIN = "Uncertain"
    BAD = "Bad"
    ERROR = "Error"


class _SubHandler:
    """asyncua 订阅回调：推送到达时立即更新内存缓存，同时写入 buffer 待批量落库。"""

    def __init__(self, buffer: List[Dict[str, Any]], client_ref: 'OPCUAClient'):
        self._buffer = buffer
        self._client_ref = client_ref

    async def datachange_notification(self, node, val, data):
        node_id = node.nodeid.to_string()

        # 已删点位的推送直接丢弃：不进 buffer、不进 _value_cache。
        # 只挡这里还不够（缓存旧值会被心跳补点持续写库），故 reload 时另做缓存清理。
        allowed = self._client_ref._get_allowed_nodes()
        if allowed is not None and node_id not in allowed:
            return

        try:
            sc = data.monitored_item.Value.StatusCode
            is_good = sc.is_good()
        except Exception:
            is_good = val is not None

        if not is_good:
            return  # 只缓存 Good 数据

        now_iso = datetime.now().isoformat()
        quality = OPCQuality.GOOD

        self._buffer.append({
            "node_id": node_id,
            "value": val,
            "quality": quality,
            "timestamp": now_iso,
            "source": "push",  # 标记为推送数据
        })

        # 立即更新内存缓存，看板 0.5s 轮询即可读到最新值，无需等 flush 周期
        self._client_ref._value_cache[node_id] = {
            "value": val,
            "quality": quality,
            "timestamp": now_iso,
            "source": "push",
        }

        # 更新最后推送时间（核心：用于判断连接是否真正存活）
        self._client_ref._last_push_time = time.time()
        # 真正收到数据 → 推送类失败计数清零，退避阶梯回到首档 20s。
        # 这是 _push_fail_streak 唯一的清零点：只有数据真的流起来了，
        # 才能证明「上一次故障已恢复」，而不是仅仅「TCP 又连上了」。
        self._client_ref._push_fail_streak = 0

    async def status_change_notification(self, subscription, status):
        """
        服务器下发订阅状态变更时记录原因码（2026-12-08 补齐）。
        此前未实现该方法，asyncua 只打一行通用警告，服务器给的故障原因被静默丢弃，
        断链排查始终缺「谁先动手」的直接证据。实测断链前必有此通知：
        - Bad_Timeout   → 服务器认为我们停止了会话活动（链路静默/事件循环卡顿）
        - Bad_Shutdown  → 服务器自身在重启
        记录后不改变任何重连行为，纯观测点。
        """
        logger.error(
            "subscription_status_change",
            status=str(status),
            code=getattr(status, "value", getattr(status, "code", None)),
            message=f"服务器下发订阅状态变更：{status}。"
                    f"Bad_Timeout=服务器判定我们停止活动（查链路静默/本机卡顿）；"
                    f"Bad_Shutdown=服务器在重启。本次断链直接原因见此码")


class OPCUAClient:
    """
    OPC UA 客户端（自适应采集模式 + 推送超时检测）。

    - 默认保持长连接 + 订阅，数据持续推送（秒级）
    - 检测到 Session 被占用时自动让出，客户端断开后自动恢复
    - 推送超时 N 秒 → 视为连接异常 → 断开重连
    - 心跳写入：每 N 秒将缓存值写入 SQLite（source=heartbeat）
    - API 层只从内存缓存读取
    """

    def __init__(
        self,
        endpoint: str,
        username: Optional[str] = None,
        password: Optional[str] = None,
        security_policy: Optional[str] = None,
        security_mode: Optional[str] = None,
        cert_path: Optional[str] = None,
        key_path: Optional[str] = None,
        history_db_path: Optional[str] = None,
        history_retention_days: int = 365,
    ):
        self.endpoint = endpoint
        self.username = username or ""
        self.password = password or ""
        self.security_policy = self._clean_security_value(security_policy)
        self.security_mode = self._clean_security_value(security_mode) or "SignAndEncrypt"
        self.cert_path = str(cert_path).strip() if cert_path else ""
        self.key_path = str(key_path).strip() if key_path else ""

        # 缓存（最新值，API 层只读）
        self._value_cache: Dict[str, Dict[str, Any]] = {}

        # 需要采集的节点列表
        self._collect_nodes: Set[str] = set()

        # 订阅白名单（来源 config/nodes.py 的 active_nodes()）
        # 作用：防止运行时被外部请求（如看板 batch-read）把已下线的节点重新加回订阅
        # None 表示「未启用过滤」——清单加载失败时保持原有行为，避免服务不可用
        self._allowed_nodes: Optional[Set[str]] = None
        self._allowed_loaded: bool = False

        # OPC UA 客户端实例
        self._client: Optional[AsyncClient] = None
        self._subscription = None

        # 采集循环控制
        self._collect_task: Optional[asyncio.Task] = None
        self._flush_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._cloud_sync_task: Optional[asyncio.Task] = None
        self._retention_task: Optional[asyncio.Task] = None
        self._running = False
        self._last_collect_time: Optional[float] = None

        # 推送超时检测：最后一次收到 datachange_notification 的时间
        self._last_push_time: float = 0  # 0 = 从未收到过推送

        # 连接时间（用于首次推送宽限期检测）
        self._connected_at: float = 0

        # 退避解禁时间：time.time() > _retry_after 才允许重连（0=立即可连）
        self._retry_after: float = 0
        # 连续「推送类失败」次数（超时 / 连上后无任何推送），
        # 用于按 PUSH_BACKOFF_LADDER 逐级加长退避。
        # ★ 清零时机是「真正收到 datachange 推送」，不是「连接成功」。
        #   旧逻辑在连接成功时就清零，而现实中最常见的故障恰恰是「能连上、数据不来」
        #   （服务器卡死 / 订阅失效 / Session 异常），每次重连都算成功 → 计数永远停在 1
        #   → 退避永远是 20s，20/60/180/500 的递增阶梯实际上从未生效过。
        self._push_fail_streak: int = 0
        # 连续「网络不可达」次数，用于 NETWORK_BACKOFF_LADDER 逐级加长。
        # 与上面不同：这条清零于「连接成功」，网络层通了就说明故障已解除。
        self._net_fail_streak: int = 0
        # 连续遇到「Session 满」的次数，达到 SESSION_FULL_MAX_RETRY 才升级为致命退出
        self._session_full_retry: int = 0

        # 活性探测：keepalive 不触发 datachange 回调，数据静止时 _last_push_time 不更新，
        # 单看推送时间会把「值确实没变」误判为断链。定期读 ServerState 证明链路存活。
        self._last_alive_time: float = 0   # 0 = 从未探测成功
        self._alive_fail: int = 0          # 连续探测失败次数
        self._alive_task = None

        # 推送数据 buffer（批量写入 SQLite）
        self._write_buffer: List[Dict[str, Any]] = []
        self._buffer_lock = asyncio.Lock()
        self._buffer_event = asyncio.Event()

        # SQLite 历史库
        self.history_db = HistoryDB(
            db_path=history_db_path or HistoryDB.DEFAULT_DB_PATH,
            retention_days=history_retention_days,
        )

    @staticmethod
    def _clean_security_value(value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() in {"none", "no", "off", "false"}:
            return None
        return text

    def _configure_security(self, client: AsyncClient) -> None:
        """按 .env 配置应用 OPC UA 安全策略；留空时保持 None/NoSecurity。"""
        if not self.security_policy:
            return

        if not self.cert_path or not self.key_path:
            raise ValueError(
                "已配置 OPCUA_SECURITY_POLICY=%s，但未配置 OPCUA_CERT_PATH / OPCUA_KEY_PATH"
                % self.security_policy
            )

        project_dir = Path(__file__).resolve().parents[2]
        cert = Path(self.cert_path).expanduser()
        key = Path(self.key_path).expanduser()
        if not cert.is_absolute():
            cert = project_dir / cert
        if not key.is_absolute():
            key = project_dir / key
        if not cert.exists():
            raise FileNotFoundError("OPC UA 客户端证书不存在：%s" % cert)
        if not key.exists():
            raise FileNotFoundError("OPC UA 客户端私钥不存在：%s" % key)

        security_string = ",".join([
            self.security_policy, self.security_mode, str(cert), str(key)
        ])
        client.set_security_string(security_string)
        logger.info("opcua_security_applied",
                    policy=self.security_policy, mode=self.security_mode)

    # ------------------------------------------------------------------ #
    #  生命周期                                                             #
    # ------------------------------------------------------------------ #

    async def start(self) -> bool:
        """启动采集（自适应模式）。"""
        try:
            await self.history_db.connect()
        except Exception as e:
            logger.error("history_db_connect_failed", error=str(e))
            return False

        self._running = True

        # 启动批量写入任务
        self._flush_task = asyncio.create_task(self._flush_loop())

        # 启动心跳写入任务
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        # 启动云端实时同步任务（每秒写一次最新值到 TDSQL-C）
        self._cloud_sync_task = asyncio.create_task(self._cloud_sync_loop())

        # 启动活性探测（区分「数据静止」与「真断链」，避免误判重连）
        self._alive_task = asyncio.create_task(self._alive_probe_loop())

        # 启动历史数据保留清理（每天 03:30 删超过保留期的旧数据，滚动 365 天窗口）
        self._retention_task = asyncio.create_task(self._retention_loop())
        logger.info("history_retention_task_started",
                    retention_days=self.history_db.retention_days)

        # 启动采集循环
        self._collect_task = asyncio.create_task(self._collect_loop())
        logger.info("adaptive_collect_started", mode="default_subscribe",
                    push_timeout=PUSH_TIMEOUT,
                    heartbeat_interval=HEARTBEAT_INTERVAL)
        return True

    async def stop(self):
        """停止采集。"""
        self._running = False

        # 取消采集循环
        if self._collect_task and not self._collect_task.done():
            self._collect_task.cancel()
            try:
                await self._collect_task
            except asyncio.CancelledError:
                pass
            self._collect_task = None

        # 取消心跳循环
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass
            self._heartbeat_task = None

        # 取消活性探测任务
        if self._alive_task and not self._alive_task.done():
            self._alive_task.cancel()
            try:
                await self._alive_task
            except asyncio.CancelledError:
                pass
            self._alive_task = None

        # 取消云端同步任务
        if self._cloud_sync_task and not self._cloud_sync_task.done():
            self._cloud_sync_task.cancel()
            try:
                await self._cloud_sync_task
            except asyncio.CancelledError:
                pass
            self._cloud_sync_task = None

        # 取消历史数据保留清理任务
        if self._retention_task and not self._retention_task.done():
            self._retention_task.cancel()
            try:
                await self._retention_task
            except asyncio.CancelledError:
                pass
            self._retention_task = None

    async def _retention_loop(self):
        """历史数据保留清理（每日 03:30 低峰执行一次）。

        用户口径（2026-12-04 确认）：滚动 365 天窗口——始终保留最近
        HISTORY_RETENTION_DAYS 天的数据，超过窗口的最早数据删除；
        数据不满窗口时删除量为 0，即「从有数据那天算起保留 365 天」。
        启动时先跑一次（幂等），失败只记日志、次日自动重试（窗口有
        365 天余量，晚跑几小时无影响，不做复杂重试状态机）。
        注意：本方法必须挂在 client_v1_7（生产 main_v1_8 实际加载的
        client），改旧版 client.py 不会生效——2026-12-04 踩过。
        """
        # 启动先跑一次：幂等，不满窗口时删 0 行
        try:
            n = await self.history_db.cleanup()
            if n:
                logger.info("history_retention_cleanup", deleted=n, phase="startup")
        except Exception as e:
            logger.error("history_retention_cleanup_failed", error=str(e), phase="startup")

        while self._running:
            try:
                now = datetime.now()
                target = now.replace(hour=3, minute=30, second=0, microsecond=0)
                if target <= now:
                    target += timedelta(days=1)
                await asyncio.sleep((target - now).total_seconds())
                if not self._running:
                    break
                n = await self.history_db.cleanup()
                if n:
                    logger.info("history_retention_cleanup", deleted=n, phase="daily")
                # 大批量 DELETE 会撑大 WAL，主动收缩（失败不影响主流程）
                try:
                    await self.history_db._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("history_retention_cleanup_failed", error=str(e), phase="daily")

        # 取消 flush 循环
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
            self._flush_task = None

        # 最终 flush
        await self._flush_buffer()

        # 断开 OPC UA
        await self._disconnect_opc()

        OPC_CONNECTION_STATUS.set(0)
        await self.history_db.close()
        logger.info("adaptive_collect_stopped")

    # ------------------------------------------------------------------ #
    #  节点注册（由 API 层调用）                                              #
    # ------------------------------------------------------------------ #

    def _load_allowed_nodes(self) -> Optional[Set[str]]:
        """加载订阅白名单 = config/nodes.py 的 active_nodes()。

        改为每次从磁盘【独立加载】，不走 import_module 的模块缓存 ——
        点位同步后必须能读到新清单，否则软重载会拿到旧对象。
        返回 None 表示「不启用过滤」——清单缺失或加载异常时保持原有行为。
        """
        try:
            import importlib.util
            path = Path(__file__).resolve().parents[2] / "config" / "nodes.py"
            spec = importlib.util.spec_from_file_location(
                "opcua_allowed_%d" % (time.time_ns() % 10 ** 9), path)
            if spec is None or spec.loader is None:
                raise RuntimeError("无法加载 config/nodes.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            allowed = set(mod.active_nodes())
            if not allowed:
                logger.warning("allowed_nodes_empty", msg="config/nodes.py 返回空清单，不启用过滤")
                return None
            logger.info("allowed_nodes_loaded", count=len(allowed))
            return allowed
        except Exception as e:
            logger.warning(
                "allowed_nodes_load_failed",
                error=str(e),
                msg="订阅白名单未启用，保持原有行为",
            )
            return None

    def _get_allowed_nodes(self) -> Optional[Set[str]]:
        """惰性加载并缓存白名单（平时只加载一次；同步后由 reload 主动刷新）。"""
        if not self._allowed_loaded:
            self._allowed_loaded = True
            self._allowed_nodes = self._load_allowed_nodes()
        return self._allowed_nodes

    def reload_allowed_nodes(self) -> Dict[str, Any]:
        """点位清单同步后的【零中断软重载】，返回变更摘要。

        六处清理一次做完：
          1) 重新从磁盘加载新白名单（独立加载，避开模块缓存）
          2) 清 _value_cache 中已删点位的旧值 —— 否则心跳补点会持续写历史库
          3) _collect_nodes 以新白名单【全集】重建（不是取交集：整包替换时交集为空）
          4) 新增点位复用 _add_nodes_to_subscription() 动态入订阅
          5) 已删点位的推送由 datachange 白名单过滤直接丢弃
          6) 下次重连 connect() 按新集合重建订阅，残留 monitored items 自动消失
        全程不重启服务、不中断采集。
        """
        old = set(self._collect_nodes)
        new_allowed = self._load_allowed_nodes()
        if new_allowed is None:
            raise RuntimeError("新点位清单加载失败，保持原订阅状态不变")

        self._allowed_nodes = new_allowed
        self._allowed_loaded = True

        dropped_cache = [k for k in self._value_cache if k not in new_allowed]
        for k in dropped_cache:
            self._value_cache.pop(k, None)

        removed = old - new_allowed
        added = new_allowed - old
        self._collect_nodes = set(new_allowed)
        OPC_NODE_COUNT.set(len(self._collect_nodes))

        if added and self._subscription and self._client:
            # 从同步线程调用时可能没有运行中事件循环，退化为「下次重连时订阅」
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                loop.create_task(self._add_nodes_to_subscription(sorted(added)))
            else:
                logger.warning("reload_add_nodes_no_loop",
                               msg="无运行中事件循环，新增点位将在下次重连时订阅")

        logger.info("allowed_nodes_reloaded", total=len(new_allowed),
                    added=len(added), removed=len(removed),
                    cache_cleared=len(dropped_cache))
        return {"total": len(new_allowed), "added": len(added),
                "removed": len(removed), "cache_cleared": len(dropped_cache)}

    def add_nodes(self, node_ids: List[str]):
        """注册需要采集的节点。

        白名单守卫：不在 config/nodes.py 清单内的节点一律拒绝注册。
        目的——看板 batch-read 每次都会调 add_nodes，若不设限，
        已下线的位点（如 FIQ）会被前端硬编码清单重新拉回订阅，
        导致「配置里删了、运行时又活过来」。
        """
        allowed = self._get_allowed_nodes()
        if allowed is not None:
            rejected = [nid for nid in node_ids if nid not in allowed]
            if rejected:
                logger.warning(
                    "nodes_rejected_by_whitelist",
                    count=len(rejected),
                    sample=rejected[:5],
                )
            node_ids = [nid for nid in node_ids if nid in allowed]

        new_ids = [nid for nid in node_ids if nid not in self._collect_nodes]
        if new_ids:
            self._collect_nodes.update(new_ids)
            OPC_NODE_COUNT.set(len(self._collect_nodes))
            logger.info("nodes_registered", count=len(new_ids), total=len(self._collect_nodes))

            # 如果已连接，动态添加新节点到现有订阅
            if self._subscription and self._client:
                asyncio.create_task(self._add_nodes_to_subscription(new_ids))

    async def _add_nodes_to_subscription(self, node_ids: List[str]):
        """动态添加节点到现有订阅（不重建连接）。"""
        try:
            nodes = [self._client.get_node(nid) for nid in node_ids]
            await self._subscription.subscribe_data_change(nodes)
            logger.info("nodes_added_to_subscription", count=len(node_ids))
        except Exception as e:
            logger.warning("add_nodes_to_sub_failed", error=str(e))

    # ------------------------------------------------------------------ #
    #  OPC UA 连接 / 断开                                                    #
    # ------------------------------------------------------------------ #

    async def _check_network_reachable(self) -> bool:
        """
        TCP 级别检查 OPC UA 端点是否可达（异步，5s 超时）。
        用于区分"网络未就绪"（短退避 30s）和"真正的连接失败"（长退避 1800s）。
        开机后 Windows 网络栈和静态路由可能需要几十秒才能就绪，
        此预检确保不会因为 WinError 1232 等临时网络错误进入 30 分钟长退避。
        """
        import re
        try:
            m = re.match(r'opc\.tcp://([^:]+):(\d+)', self.endpoint)
            if not m:
                return True  # 无法解析 URL，假定可达
            host, port = m.group(1), int(m.group(2))
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=NETWORK_CHECK_TIMEOUT,
            )
            writer.close()
            await writer.wait_closed()
            return True
        except Exception:
            return False

    async def _connect_opc(self) -> bool:
        """建立 OPC UA 连接并创建订阅。"""
        # ── 网络可达性预检（避免 WinError 1232 触发 1800s 长退避）──
        if not await self._check_network_reachable():
            delay = self._next_network_backoff()
            self._retry_after = time.time() + delay
            logger.warning("opc_network_unreachable",
                           endpoint=self.endpoint,
                           retry_after=delay,
                           streak=self._net_fail_streak,
                           message=f"OPC UA 服务器网络不可达，{delay}秒后重试")
            self._client = None
            self._subscription = None
            OPC_CONNECTION_STATUS.set(0)
            return False

        client = None  # 预置，便于 except 分支关闭底层连接，避免残留幽灵会话
        try:
            client = AsyncClient(self.endpoint)
            if self.username:
                client.set_user(self.username)
            if self.password:
                client.set_password(self.password)
            self._configure_security(client)
            # 会话超时 180000ms(3 分钟)，2026-12-08 定版。
            # 该值决定「链路静默多久后服务器删除会话」：
            # - 600s(旧值)：异常断开后死会话在服务器占位满 10 分钟，把网卡闪断/
            #   掉电等 10 秒事故放大成 13 分钟数据黑洞（12-07/12-08 日志实锤）。
            # - 60s(更早)：比 PUSH_TIMEOUT(120s) 还短，事件循环卡顿即误杀活会话
            #   → BadSessionIdInvalid 频发，已被淘汰。
            # - 180s：大于 120s 判定线留 60s 余量——活会话必在我们自己重连前
            #   被处理，无误杀路径；TCP 重传超时 15~30s，不存在「静默 3 分钟
            #   但 TCP 不断」的场景，旧 600s 的"熬抖动"价值是伪需求。
            client.session_timeout = 180000

            await client.connect()
            self._client = client

            # 创建订阅 + handler（传入 self 引用，用于更新 _last_push_time）
            handler = _SubHandler(self._write_buffer, self)
            self._subscription = await client.create_subscription(500, handler)

            # 按新白名单重建订阅：重连时残留的旧 monitored items 在这里彻底消失
            allowed = self._get_allowed_nodes()
            subscribe_ids = [nid for nid in self._collect_nodes
                             if allowed is None or nid in allowed]
            if subscribe_ids:
                nodes = [client.get_node(nid) for nid in subscribe_ids]
                await self._subscription.subscribe_data_change(nodes)
                logger.info("opc_subscribed", count=len(subscribe_ids))

            # 连接成功，重置推送超时计时
            # 注意：不在这里设置 _last_push_time，等真正的推送来更新
            OPC_CONNECTION_STATUS.set(1)
            return True

        except Exception as e:
            err_str = str(e).lower()

            async def _close_partial():
                """清理半开连接：Session 满时 OpenSecureChannel 已成功、
                CreateSession 才被拒，不主动关闭会在 30s 敲门节奏下
                累积残留 SecureChannel 与客户端 socket（2026-12-08 补）。"""
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass

            is_session_full = "session" in err_str and "max" in err_str

            if is_session_full:
                # Session 满：绝大多数情况是上一次连接的会话尚未被服务器回收
                #（session_timeout=3min ⇒ 异常断开后最长 180s 才释放）。
                # 2026-12-07 定版：永不自杀，无限慢重试。
                # 旧逻辑软重试 2 次耗尽后 os._exit(2)，但 NSSM 实配 AppRestartDelay=60s
                # 无条件重启（代码注释"不重启"与现实相反，当日实锤），形成重启风暴：
                # 每轮 7 分钟还新增连接尝试，孤儿 × 10min 超时叠加，断链 16 分钟。
                # 现改为：前 2 次快速软重试（120/300s），耗尽后每 30s 慢重试一次，
                # 孤儿释放后最多 30s 内连上，恢复上界 ≈ 210s（2026-12-08 调优）。
                self._session_full_retry += 1
                if self._session_full_retry <= SESSION_FULL_MAX_RETRY:
                    idx = min(self._session_full_retry - 1,
                              len(SESSION_FULL_BACKOFF) - 1)
                    delay = SESSION_FULL_BACKOFF[idx]
                    self._retry_after = time.time() + delay
                    logger.warning("session_full_retry",
                                   error=str(e)[:100],
                                   attempt=self._session_full_retry,
                                   max_retry=SESSION_FULL_MAX_RETRY,
                                   retry_after=delay,
                                   message=f"OPC UA Session已满（旧会话待回收），"
                                           f"第{self._session_full_retry}/{SESSION_FULL_MAX_RETRY}次退避，"
                                           f"{delay}秒后重试")
                    OPC_CONNECTION_STATUS.set(0)
                    await _close_partial()
                    return False

                # 慢重试：进程保活，每 SESSION_FULL_SLOW_RETRY(30s) 试一次，直到孤儿释放。
                # 首条打 info 说明已转入慢重试，其后每 10 轮才打一条（30s 周期全天
                # 2880 条会刷屏，节流后每天最多 ~288 条且首条必现）。
                delay = SESSION_FULL_SLOW_RETRY
                self._retry_after = time.time() + delay
                if (self._session_full_retry == SESSION_FULL_MAX_RETRY + 1
                        or self._session_full_retry % 10 == 0):
                    logger.info("session_full_slow_retry",
                                error=str(e)[:100],
                                attempt=self._session_full_retry,
                                retry_after=delay,
                                message=f"OPC UA Session已满，软重试已耗尽，"
                                        f"转入{delay}秒周期慢重试（孤儿会话最迟180s自动回收），进程保活不退出")
                OPC_CONNECTION_STATUS.set(0)
                await _close_partial()
                return False
            else:
                # 防御层：即使 TCP 预检通过，实际连接仍可能因网络瞬断失败
                err_str = str(e).lower()
                is_network_error = any(kw in err_str for kw in [
                    "winerror 1232", "network location", "cannot reach",
                    "no route to host", "network is unreachable",
                ])
                if is_network_error:
                    delay = self._next_network_backoff()
                    self._retry_after = time.time() + delay
                    logger.warning("opc_connect_network_error",
                                   error=str(e)[:100],
                                   retry_after=delay,
                                   streak=self._net_fail_streak,
                                   message=f"连接时网络错误，{delay}秒后重试")
                else:
                    self._retry_after = time.time() + CONNECT_FAIL_BACKOFF
                    logger.error("opc_connect_failed",
                               error=str(e),
                               retry_after=CONNECT_FAIL_BACKOFF,
                               message=f"连接失败，{CONNECT_FAIL_BACKOFF}秒后重试")

            # 建连后半段失败（如订阅 309 个节点时出错）时底层连接可能已建立：
            # 必须主动关闭，否则服务器上会残留幽灵会话，累积后触发 Session 满
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass

            self._client = None
            self._subscription = None
            OPC_CONNECTION_STATUS.set(0)
            return False

    async def _disconnect_opc(self):
        """断开 OPC UA 连接。"""
        try:
            if self._subscription:
                await self._subscription.delete()
                self._subscription = None
        except Exception:
            pass

        try:
            if self._client:
                await self._client.disconnect()
        except Exception:
            pass
        finally:
            # 关键：无论 disconnect 是否成功都必须置空。
            # 链路已坏时 disconnect 大概率抛异常，若不置空，采集循环会误以为"还连着"
            # 而永远不走重连分支 —— 表现就是数据不动，只能人工重启。
            self._client = None

        OPC_CONNECTION_STATUS.set(0)

    def _next_push_backoff(self) -> int:
        """
        推送类失败（超时 / 连上后始终无推送）后的下一次退避秒数。
        连续失败才逐级加长，连接成功时由 _collect_loop 清零。

        首次 20s 用于覆盖「服务器重启」这类服务端 Session 已被清空、无需等回收的场景；
        若确实是旧 Session 未释放，20s 后重连会撞 Session 满，
        由 SESSION_FULL_* 软退避接手（不再致命），整体仍能自愈。
        """
        self._push_fail_streak += 1
        idx = min(self._push_fail_streak - 1, len(PUSH_BACKOFF_LADDER) - 1)
        return PUSH_BACKOFF_LADDER[idx]

    def _next_network_backoff(self) -> int:
        """
        网络不可达（TCP 预检失败 / WinError 1232 等）后的下一次退避秒数。

        前 NETWORK_FAST_RETRY 次保持 30s：开机网络未就绪、交换机重启这类场景
        通常在几分钟内恢复，短间隔能立刻咬住，恢复延迟上界只有 30s。
        超出后按 NETWORK_BACKOFF_LADDER(60/120/300) 逐级加长，
        避免服务器长时间宕机时每 30s 无脑重连一次。
        连接成功（真正拿到 OPC 会话）时由 _collect_loop 清零。
        """
        self._net_fail_streak += 1
        if self._net_fail_streak <= NETWORK_FAST_RETRY:
            return NETWORK_UNREACHABLE_BACKOFF
        idx = min(self._net_fail_streak - NETWORK_FAST_RETRY - 1,
                  len(NETWORK_BACKOFF_LADDER) - 1)
        return NETWORK_BACKOFF_LADDER[idx]

    # ------------------------------------------------------------------ #
    #  自适应采集循环                                                        #
    # ------------------------------------------------------------------ #

    async def _collect_loop(self):
        """
        自适应采集循环（分级退避版）：
        - _retry_after 统一控制重连时机，无多余状态变量
        - 普通连接失败：等 CONNECT_FAIL_BACKOFF 秒后重试（服务器不可用）
        - Session满：先按 SESSION_FULL_BACKOFF 软退避重试，耗尽后才终止进程
        - 推送超时/首次推送宽限期到：按 PUSH_BACKOFF_LADDER 分级退避，
          首次 20s 快速试探（覆盖服务器重启场景），连续失败才逐级加长到 500s
        """
        while self._running:
            try:
                # ── 1. 退避等待 ────────────────────────────────────────
                remaining = self._retry_after - time.time()
                if remaining > 0:
                    logger.info("backoff_waiting",
                               remaining=int(remaining),
                               message=f"退避中，{int(remaining)}秒后重试")
                    await asyncio.sleep(min(remaining, 5))
                    continue

                # ── 2. 未连接 → 尝试连接 ───────────────────────────────
                if self._client is None:
                    success = await self._connect_opc()
                    if success:
                        self._connected_at = time.time()
                        self._last_push_time = 0
                        # 网络层已恢复（TCP 预检通过且拿到会话）→ 网络退避计数清零
                        self._net_fail_streak = 0
                        # Session 已抢到 → 软重试次数清零
                        self._session_full_retry = 0
                        # ★ 这里刻意不清零 _push_fail_streak：
                        #   「能连上」不等于「数据流正常」。若连上后仍收不到推送，
                        #   必须继续累积，PUSH_BACKOFF_LADDER 才能真正逐级递增。
                        #   清零发生在真正收到 datachange 推送时（_SubHandler）。
                        logger.info("opc_connected",
                                   registered_nodes=len(self._collect_nodes),
                                   push_fail_streak=self._push_fail_streak)
                    # 失败时 _connect_opc 已设好 _retry_after、软退避或终止进程
                    continue

                # ── 3. 已连接 → 每2秒巡检推送状态 ────────────────────
                await asyncio.sleep(2)
                if not self._running:
                    break

                now = time.time()
                if self._last_push_time > 0:
                    # 已收到过推送，检查是否超时
                    # 取「数据推送」与「活性探测」两者中较新的存活证据：数据静止（值都没变）时
                    # 服务器只发 keepalive、不触发 datachange 回调，单看 push 时间会误判断链。
                    last_activity = max(self._last_push_time, self._last_alive_time)
                    push_age = now - last_activity
                    if push_age > PUSH_TIMEOUT:
                        delay = self._next_push_backoff()
                        logger.warning("push_timeout",
                                      push_age=int(push_age),
                                      streak=self._push_fail_streak,
                                      retry_after=delay,
                                      message=f"{PUSH_TIMEOUT}秒无推送，断开重连，{delay}秒后重连")
                        OPC_PUSH_TIMEOUT_COUNT.inc()
                        await self._disconnect_opc()
                        self._retry_after = time.time() + delay
                        continue
                else:
                    # 从未收到推送，检查宽限期
                    if now - self._connected_at > INITIAL_GRACE:
                        delay = self._next_push_backoff()
                        logger.warning("push_never_received",
                                      grace=INITIAL_GRACE,
                                      streak=self._push_fail_streak,
                                      retry_after=delay,
                                      message=f"连接后{INITIAL_GRACE}秒未收到推送，断开重连，{delay}秒后重连")
                        OPC_PUSH_TIMEOUT_COUNT.inc()
                        await self._disconnect_opc()
                        self._retry_after = time.time() + delay
                        continue

                # 一切正常
                OPC_COLLECT_COUNT.labels("active").inc()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("collect_loop_error", error=str(e))
                OPC_COLLECT_COUNT.labels("error").inc()
                await self._disconnect_opc()
                self._retry_after = time.time() + CONNECT_FAIL_BACKOFF

    # ------------------------------------------------------------------ #
    #  心跳写入（保证时间序列连续）                                           #
    # ------------------------------------------------------------------ #

    async def _heartbeat_loop(self):
        """
        定期将当前缓存值写入 SQLite，标记 source=heartbeat。
        保证时间序列连续，且能区分真实变化和死值。
        只在连接正常且有缓存数据时才写心跳。
        """
        while self._running:
            try:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
            except asyncio.CancelledError:
                break

            if not self._running:
                break

            # 只在连接正常时才写心跳
            if self.is_yielded() or self._client is None:
                continue

            # 链路真断时立刻停写心跳：活性探测连续失败即说明链路不可用，
            # 此时继续写缓存旧值会把死数据伪装成正常数据（既掩盖故障又污染历史）
            if self._alive_fail >= ALIVE_FAIL_THRESHOLD:
                continue

            # 推送超时期间不写心跳（说明连接已经异常了）
            if self._last_push_time > 0:
                last_activity = max(self._last_push_time, self._last_alive_time)
                push_age = time.time() - last_activity
                if push_age > PUSH_TIMEOUT:
                    continue  # 推送已超时，不写心跳

            # 将缓存中的值写入 SQLite，标记为 heartbeat
            if not self._value_cache:
                continue

            now_iso = datetime.now().isoformat()
            heartbeat_batch = []

            allowed = self._get_allowed_nodes()
            async with self._buffer_lock:
                for node_id, cached in self._value_cache.items():
                    # 防御：已删点位即使缓存里还有旧值也不写历史库
                    if allowed is not None and node_id not in allowed:
                        continue
                    # 跳过最近 3 秒内刚被推送更新的值（避免心跳和推送重复）
                    try:
                        cached_ts = datetime.fromisoformat(cached["timestamp"])
                        if (datetime.now() - cached_ts).total_seconds() < 3:
                            continue
                    except Exception:
                        pass

                    heartbeat_batch.append({
                        "node_id": node_id,
                        "value": cached["value"],
                        "quality": cached["quality"],
                        "timestamp": now_iso,
                        "source": "heartbeat",
                    })

            if heartbeat_batch:
                async with self._buffer_lock:
                    self._write_buffer.extend(heartbeat_batch)
                    self._buffer_event.set()

                OPC_HEARTBEAT_COUNT.inc()
                logger.debug("heartbeat_written",
                           nodes=len(heartbeat_batch),
                           interval=HEARTBEAT_INTERVAL)

    async def _alive_probe_loop(self):
        """
        活性探测循环：
        OPC UA 服务器在数据无变化时只发 keepalive，不触发 datachange_notification，
        因此 _last_push_time 不会更新。若只看推送时间，会把「值确实没变」误判为断链并
        白白断开重连一次。本循环每 ALIVE_PROBE_INTERVAL 秒读一次 ServerState，
        成功即证明链路存活并刷新 _last_alive_time；断链判定取两者的较新者。
        注意：OPC 值真的没变化时（正常静止）心跳照写，保证时间序列连续，这不是假数据。
        """
        while self._running:
            try:
                await asyncio.sleep(ALIVE_PROBE_INTERVAL)
            except asyncio.CancelledError:
                break
            if not self._running:
                break
            if self._client is None:
                continue
            try:
                await self._client.nodes.server_state.read_value()
                self._last_alive_time = time.time()
                if self._alive_fail:
                    logger.info("alive_probe_recovered",
                               message="活性探测恢复，链路可用")
                self._alive_fail = 0
            except Exception as e:
                self._alive_fail += 1
                logger.warning("alive_probe_failed",
                               fail_count=self._alive_fail,
                               error=str(e)[:120],
                               message="活性探测失败，链路可能已断开")

    # ------------------------------------------------------------------ #
    #  云端实时同步（秒级延迟）                                             #
    # ------------------------------------------------------------------ #

    # 云端同步间隔（秒）
    CLOUD_SYNC_INTERVAL = 1

    async def _cloud_sync_loop(self):
        """
        每 CLOUD_SYNC_INTERVAL 秒读取最新缓存值，实时写入云端 node_latest 表。
        延迟约 1 秒，比 SQLite 历史推送快 59 倍。
        """
        while self._running:
            try:
                await asyncio.sleep(self.CLOUD_SYNC_INTERVAL)
            except asyncio.CancelledError:
                break

            if not self._running:
                break

            # 读取当前缓存中的最新值
            cache_snapshot = dict(self._value_cache)
            if not cache_snapshot:
                continue

            # 在线程池里执行同步（避免阻塞事件循环）
            loop = asyncio.get_event_loop()
            try:
                await loop.run_in_executor(
                    None,
                    _sync_values_to_cloud,
                    cache_snapshot,
                    _get_cloud_mysql(),
                )
            except Exception as e:
                logger.warning("cloud_sync_failed", error=str(e))
            else:
                # 打印最新一条的 updated_at 做验证
                sample = next(iter(cache_snapshot.values()), {})
                logger.debug("cloud_sync_ok", node=next(iter(cache_snapshot)), 
                             updated_at=sample.get("timestamp","")[:23])

    # ------------------------------------------------------------------ #
    #  批量写入 SQLite                                                      #
    # ------------------------------------------------------------------ #

    async def _flush_loop(self):
        """后台定期 flush buffer 到 SQLite。"""
        while self._running:
            try:
                await asyncio.wait_for(self._buffer_event.wait(), timeout=WRITE_BUFFER_TIMEOUT)
                self._buffer_event.clear()
            except asyncio.TimeoutError:
                pass

            if self._write_buffer:
                await self._flush_buffer()

    async def _flush_buffer(self):
        """将 buffer 中的数据批量写入 SQLite 和缓存。"""
        async with self._buffer_lock:
            if not self._write_buffer:
                return

            batch = self._write_buffer[:]
            self._write_buffer.clear()

        # 更新缓存（只保留最新值，推送数据优先于心跳）
        for item in batch:
            # 推送数据总是覆盖心跳，心跳不覆盖推送
            existing = self._value_cache.get(item["node_id"])
            source = item.get("source", "push")
            existing_source = existing.get("source", "push") if existing else "push"

            if source == "push" or existing is None:
                self._value_cache[item["node_id"]] = {
                    "value": item["value"],
                    "quality": item["quality"],
                    "timestamp": item["timestamp"],
                    "source": source,
                }
            # source == "heartbeat" 且 existing 是 push → 不覆盖，跳过

        self._last_collect_time = time.time()

        # 写入 SQLite
        written = 0
        for item in batch:
            val = item.get("value")
            if val is None:
                continue
            try:
                await self.history_db.write(
                    node_id=item["node_id"],
                    value=float(val) if not isinstance(val, (int, float)) else val,
                    quality=item["quality"],
                    timestamp=item["timestamp"],
                    source=item.get("source", "push"),
                )
                written += 1
            except Exception as e:
                logger.warning("history_write_failed",
                             node_id=item["node_id"], error=str(e))

        if written > 0:
            logger.debug("history_db_flushed", count=written)

    # ------------------------------------------------------------------ #
    #  连接状态 / 缓存新鲜度                                                  #
    # ------------------------------------------------------------------ #

    def is_connected(self) -> bool:
        """返回是否有活跃的 OPC UA 连接。"""
        if self._client is None:
            return False
        if self._last_push_time > 0:
            # 必须与 _collect_loop 同口径：取「数据推送」与「活性探测」较新者。
            # 只看推送时间的话，工艺静止（值长时间不变）会被误判成断链。
            # PUSH_TIMEOUT 由 300s 收紧到 120s 后这个误报概率显著上升，故此处同步修正。
            last_activity = max(self._last_push_time, self._last_alive_time)
            if (time.time() - last_activity) > PUSH_TIMEOUT:
                return False
        return True

    def is_yielded(self) -> bool:
        """兼容旧接口：退避期间视为 yielded。"""
        return self._client is None and (self._retry_after - time.time()) > 0

    def get_cache_freshness(self) -> int:
        """返回上次数据更新距今的秒数。"""
        if not self._last_collect_time:
            return -1
        return int(time.time() - self._last_collect_time)

    def get_collect_status(self) -> str:
        """返回采集状态描述。"""
        if self._client is None:
            remaining = self._retry_after - time.time()
            if remaining > 0:
                return f"backoff({int(remaining)}s)"
            return "reconnecting"
        if self._last_push_time > 0:
            # 同 is_connected：取推送与活性探测的较新者，避免误报 push_timeout
            last_activity = max(self._last_push_time, self._last_alive_time)
            if (time.time() - last_activity) > PUSH_TIMEOUT:
                return "push_timeout"
        elif (time.time() - self._connected_at) <= INITIAL_GRACE:
            return "waiting_first_push"
        return "active"

    # ------------------------------------------------------------------ #
    #  浏览节点（临时短连接）                                                  #
    # ------------------------------------------------------------------ #

    async def browse_nodes(
        self,
        node_id: Optional[str] = None,
        namespace: Optional[int] = None,
        recursive: bool = False,
        max_nodes: int = 200,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """浏览节点列表（临时短连接，用完即释放 Session）。"""
        OPC_REQUEST_COUNT.labels("browse").inc()
        t0 = time.time()

        client: Optional[AsyncClient] = None
        try:
            client = AsyncClient(self.endpoint)
            if self.username:
                client.set_user(self.username)
            if self.password:
                client.set_password(self.password)
            self._configure_security(client)
            client.session_timeout = 60000
            await client.connect()

            start_node = (
                client.get_node(node_id)
                if node_id
                else client.get_objects_node()
            )
            children = await start_node.get_children()
            paginated = children[offset: offset + max_nodes]

            nodes = []
            for child in paginated:
                try:
                    nid = child.nodeid.to_string()
                    ns = child.nodeid.NamespaceIndex

                    if namespace is not None and ns != namespace:
                        continue

                    try:
                        browse_name = (await child.read_browse_name()).Name
                    except Exception:
                        browse_name = nid

                    try:
                        display_name = (await child.read_display_name()).Text
                    except Exception:
                        display_name = browse_name

                    try:
                        node_class = str(await child.read_node_class())
                    except Exception:
                        node_class = "Unknown"

                    cached = self._value_cache.get(nid)
                    node_info: Dict[str, Any] = {
                        "node_id": nid,
                        "namespace": ns,
                        "browse_name": browse_name,
                        "display_name": display_name,
                        "node_class": node_class,
                    }
                    if cached:
                        node_info["value"] = cached.get("value")
                        node_info["quality"] = cached.get("quality")
                        node_info["timestamp"] = cached.get("timestamp")

                    nodes.append(node_info)

                except Exception as e:
                    logger.warning("browse_child_failed", error=str(e))
                    continue

            OPC_REQUEST_DURATION.labels("browse").observe(time.time() - t0)
            return nodes

        except Exception as e:
            logger.error("browse_failed", error=str(e))
            raise
        finally:
            if client:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    # ------------------------------------------------------------------ #
    #  读值（从缓存读取）                                                     #
    # ------------------------------------------------------------------ #

    async def read_value(self, node_id: str) -> Dict[str, Any]:
        """读取节点当前值（从缓存读取，并注册到采集列表）。"""
        OPC_REQUEST_COUNT.labels("read_value").inc()

        self.add_nodes([node_id])

        cached = self._value_cache.get(node_id)
        if cached:
            return {
                "node_id": node_id,
                "value": cached["value"],
                "quality": cached["quality"],
                "timestamp": cached["timestamp"],
                "data_type": type(cached["value"]).__name__ if cached["value"] is not None else "None",
                "source": cached.get("source", "cache"),
            }

        return {
            "node_id": node_id,
            "value": None,
            "quality": OPCQuality.BAD,
            "timestamp": datetime.now().isoformat(),
            "data_type": "None",
            "source": "not_yet_collected",
        }

    async def batch_read(self, node_ids: List[str]) -> List[Dict[str, Any]]:
        """批量读取节点值（从缓存读取，并注册到采集列表）。"""
        OPC_REQUEST_COUNT.labels("batch_read").inc()
        self.add_nodes(node_ids)

        results = []
        for nid in node_ids:
            cached = self._value_cache.get(nid)
            if cached:
                results.append({
                    "node_id": nid,
                    "value": cached["value"],
                    "quality": cached["quality"],
                    "timestamp": cached["timestamp"],
                    "data_type": type(cached["value"]).__name__ if cached["value"] is not None else "None",
                    "source": cached.get("source", "cache"),
                    "error": None,
                })
            else:
                results.append({
                    "node_id": nid,
                    "value": None,
                    "quality": OPCQuality.BAD,
                    "timestamp": datetime.now().isoformat(),
                    "data_type": "None",
                    "source": "not_yet_collected",
                    "error": "节点尚未采集到数据",
                })
        return results

    # ------------------------------------------------------------------ #
    #  历史数据（从 SQLite 查询）                                              #
    # ------------------------------------------------------------------ #

    async def read_history(
        self,
        node_id: str,
        start_time: str,
        end_time: str,
        max_points: int = 1000,
    ) -> List[Dict[str, Any]]:
        """读取历史数据（从 SQLite 本地历史库查询）。"""
        OPC_REQUEST_COUNT.labels("read_history").inc()
        try:
            history = await self.history_db.read_history(
                node_id=node_id,
                start_time=start_time,
                end_time=end_time,
                max_points=max_points,
            )
            logger.debug("history_read", node_id=node_id, count=len(history))
            return history
        except Exception as e:
            logger.error("history_read_failed", node_id=node_id, error=str(e))
            return []

    # ------------------------------------------------------------------ #
    #  缓存查询                                                              #
    # ------------------------------------------------------------------ #

    def get_cache_snapshot(self) -> Dict[str, Any]:
        return dict(self._value_cache)

    def get_cache_size(self) -> int:
        return len(self._value_cache)

    def get_subscribed_count(self) -> int:
        return len(self._collect_nodes)

    def get_last_push_time(self) -> Optional[float]:
        """返回最后一次收到推送的时间戳，0 表示从未收到。"""
        return self._last_push_time

    def get_push_age(self) -> int:
        """返回最后一次推送距今的秒数。-1 表示从未收到。"""
        if self._last_push_time == 0:
            return -1
        return int(time.time() - self._last_push_time)
