"""
SQLite 历史数据存储模块
Author: WorkBuddy SRE
Version: 1.0.0

设计要点：
- 使用 aiosqlite 异步写入，不阻塞订阅回调
- 按 node_id 分表存储（每节点一张表），避免单表过大
- 自动清理过期数据（默认保留 7 天）
- 每次写入带 buffer，批量 INSERT 提升性能
"""

import aiosqlite
import asyncio
import os
import logging
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any
from pathlib import Path

import structlog

logger = structlog.get_logger()

# 默认配置
DEFAULT_DB_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "data", "history.db")
DEFAULT_RETENTION_DAYS = 365
DEFAULT_FLUSH_INTERVAL = 5  # 秒，buffer 满 N 秒后写入
DEFAULT_FLUSH_SIZE = 100    # 条，buffer 满 N 条后写入


def _merge_fault_events(transitions, first_fault_dt, last_fault_dt, merge_seconds: int):
    """把 ERR 跳变序列归并为故障事件列表 [(起始, 结束), ...]。

    transitions：窗口内值跳变点（timestamp, value），已按时间排序。
    每个极大连续 1 段即一次候选故障；merge_seconds 为短暂回落容忍：
    0→1 距上次 1→0 不超过该秒数的 1 段判定为抖动，整段丢弃
    （不计次数、不计时长——恢复后立刻抖几下不算新故障）。
    merge_seconds=0 即严格口径：每个 1 段都计为一次故障。
    窗口起始即处于故障（首个跳变是 1→0，或整窗无跳变）时从窗内首个故障点起算；
    窗口结束仍未恢复的故障以窗内最后一个故障点闭合。
    """
    events = []          # 每次故障的 [起始, 结束]
    cur_start = None     # 当前未闭合故障的起始
    last_zero_at = None  # 最近一次 1→0 的时间

    if transitions and float(transitions[0]["value"]) == 0:
        cur_start = first_fault_dt
    elif not transitions:
        cur_start = first_fault_dt

    for tr in transitions:
        ts = datetime.fromisoformat(tr["timestamp"])
        v = float(tr["value"])
        if v == 0:  # 1→0：当前故障结束
            if cur_start is not None:
                events.append([cur_start, ts])
                cur_start = None
            last_zero_at = ts
        else:       # 0→1：距上次恢复不超过容忍值 → 抖动段，整段丢弃
            if cur_start is None:
                if (last_zero_at is not None
                        and (ts - last_zero_at).total_seconds() <= merge_seconds):
                    pass  # 抖动：忽略该 0→1；其后 1→0 因 cur_start=None 也不会记入
                else:
                    cur_start = ts
    if cur_start is not None:  # 窗口结束时故障仍未恢复
        events.append([cur_start, last_fault_dt])
    return events


class HistoryDB:
    """SQLite 异步历史数据库"""

    DEFAULT_DB_PATH = DEFAULT_DB_PATH
    DEFAULT_RETENTION_DAYS = DEFAULT_RETENTION_DAYS

    def __init__(
        self,
        db_path: Optional[str] = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        flush_size: int = DEFAULT_FLUSH_SIZE,
    ):
        self.db_path = db_path or self.DEFAULT_DB_PATH
        self.retention_days = retention_days
        self.flush_interval = flush_interval
        self.flush_size = flush_size

        self._db: Optional[aiosqlite.Connection] = None
        self._buffer: List[tuple] = []
        self._last_flush = time.monotonic()
        self._tables_created: set = set()

    # ------------------------------------------------------------------ #
    #  连接 / 初始化                                                        #
    # ------------------------------------------------------------------ #

    async def connect(self) -> None:
        """初始化数据库连接和目录"""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row

        # 性能优化：WAL 模式 + 同步 NORMAL
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        await self._db.execute("PRAGMA cache_size=-20000")  # 20MB 缓存

        logger.info("history_db_connected", path=self.db_path)

    async def close(self) -> None:
        """关闭连接前刷新 buffer"""
        await self.flush()
        if self._db:
            await self._db.close()
            self._db = None
            logger.info("history_db_closed")

    # ------------------------------------------------------------------ #
    #  表管理                                                              #
    # ------------------------------------------------------------------ #

    def _safe_table_name(self, node_id: str) -> str:
        """将 node_id 转为安全的 SQLite 表名（S1-1 注入面加固，2026-12-07）。

        白名单正则：字母、数字、下划线、点、等号、分号、横线、#、/、全角及半角括号、
        中文（\\u4e00-\\u9fff）。不同厂位点命名习惯不同（下划线/横线/中文/#/括号等），
        全部纳入白名单；这些字符在 SQLite 方括号标识符 [...] 内均为字面量、无注入风险。
        实际 node_id 如 ns=1;s=FIT_05R301F01.PV 全在白名单内。
        其余字符（尤其 [ ] 可闭合 SQL 标识符、引号、空格、换行）一律替换成下划线；
        _ensure_table 用 executescript 允许多语句，必须杜绝标识符逃逸。
        替换后再做既有映射（=→_eq_ 等），合法输入的表名完全不变、零兼容影响。
        """
        import re as _re
        safe = _re.sub(r"[^A-Za-z0-9_.=;\-#/（）()\u4e00-\u9fff]", "_", str(node_id or ""))
        safe = safe.replace("=", "_eq_").replace(";", "_sc_").replace(".", "_dot_")
        return f"h_{safe}"

    async def _ensure_table(self, node_id: str) -> str:
        """确保节点的历史表存在"""
        safe_name = self._safe_table_name(node_id)
        if safe_name in self._tables_created:
            return safe_name

        sql = f"""
            CREATE TABLE IF NOT EXISTS [{safe_name}] (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                value REAL,
                quality TEXT,
                source_timestamp TEXT,
                source TEXT DEFAULT 'push'
            );
            CREATE INDEX IF NOT EXISTS idx_{safe_name}_ts ON [{safe_name}](timestamp);
        """
        await self._db.executescript(sql)
        self._tables_created.add(safe_name)

        # 兼容旧表：如果表已存在但没有 source 列，自动添加
        try:
            await self._db.execute(
                f"ALTER TABLE [{safe_name}] ADD COLUMN source TEXT DEFAULT 'push'"
            )
        except Exception:
            pass  # 列已存在，忽略

        return safe_name

    # ------------------------------------------------------------------ #
    #  写入（带 buffer）                                                    #
    # ------------------------------------------------------------------ #

    async def write(
        self,
        node_id: str,
        value: Any,
        quality: str,
        timestamp: str,
        source_timestamp: Optional[str] = None,
        source: str = "push",
    ) -> None:
        """写入一条历史数据（先进 buffer，满足条件后批量刷盘）"""
        self._buffer.append((node_id, timestamp, value, quality, source_timestamp, source))

        # 检查是否该 flush
        now = time.monotonic()
        if (
            len(self._buffer) >= self.flush_size
            or (now - self._last_flush) >= self.flush_interval
        ):
            await self.flush()

    async def flush(self) -> None:
        """将 buffer 中的数据批量写入数据库"""
        if not self._buffer:
            return

        buffer_copy = self._buffer[:]
        self._buffer.clear()
        self._last_flush = time.monotonic()

        if not self._db:
            logger.warning("history_db_not_connected")
            return

        try:
            # 按 node_id 分组，批量写入各自表
            by_node: Dict[str, List[tuple]] = {}
            for node_id, ts, val, quality, src_ts, source in buffer_copy:
                by_node.setdefault(node_id, []).append((ts, val, quality, src_ts, source))

            for node_id, rows in by_node.items():
                table_name = await self._ensure_table(node_id)
                await self._db.executemany(
                    f"INSERT INTO [{table_name}] (timestamp, value, quality, source_timestamp, source) VALUES (?, ?, ?, ?, ?)",
                    rows,
                )

            await self._db.commit()
            logger.debug("history_db_flushed", count=len(buffer_copy))

        except Exception as e:
            logger.error("history_db_flush_failed", error=str(e), count=len(buffer_copy))
            # 写回 buffer，下次重试
            self._buffer.extend(buffer_copy)

    # ------------------------------------------------------------------ #
    #  查询                                                                #
    # ------------------------------------------------------------------ #

    async def read_history(
        self,
        node_id: str,
        start_time: str,
        end_time: str,
        max_points: int = 1000,
        interval_seconds: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        查询节点的历史数据（覆盖所选时间窗的整段范围，不再截断）
        - start_time / end_time: ISO 格式时间字符串
        - max_points: 仅保留的兼容参数，已不再用于截断（整窗覆盖）
        - interval_seconds: 采样间隔（秒）
            > 0 : 按整段窗口做时间桶聚合（每桶按窗口起点对齐、取最早一条），
                  返回约 (窗长/间隔) 个点，覆盖全周期、点数可控；
            <= 0: 返回窗口内全部原始点（无 LIMIT），适合短窗口/弹窗原始趋势
        """
        await self.flush()  # 先刷新 buffer 确保最新数据

        table_name = self._safe_table_name(node_id)
        # 检查表是否存在
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        if not await cursor.fetchone():
            return []

        if interval_seconds and interval_seconds > 0:
            # 整窗时间桶聚合：每桶（按窗口起点对齐）取最早一条，长窗口不会丢后期数据
            try:
                start_epoch = int(datetime.fromisoformat(start_time).timestamp())
            except (ValueError, TypeError):
                start_epoch = 0
            bucket_sql = f"""
                WITH ranked AS (
                    SELECT timestamp, value, quality, source_timestamp, source,
                           CAST((CAST(strftime('%s', timestamp) AS INTEGER) - ?) / ? AS INTEGER) AS bucket
                    FROM [{table_name}]
                    WHERE timestamp >= ? AND timestamp <= ?
                ),
                first_ts AS (
                    SELECT bucket, MIN(timestamp) AS ts FROM ranked GROUP BY bucket
                )
                SELECT r.timestamp, r.value, r.quality, r.source_timestamp, r.source
                FROM first_ts f
                JOIN ranked r ON r.timestamp = f.ts
                ORDER BY r.timestamp ASC
            """
            cursor = await self._db.execute(bucket_sql, (start_epoch, interval_seconds, start_time, end_time))
            rows = await cursor.fetchall()
            return [
                {
                    "timestamp": row["timestamp"],
                    "value": round(row["value"], 2) if row["value"] is not None else None,
                    "quality": row["quality"],
                    "source_timestamp": row["source_timestamp"],
                    "source": row["source"],
                }
                for row in rows
            ]

        # interval_seconds <= 0：返回窗口内全部原始点（无 LIMIT，覆盖整段窗口）
        sql = f"""
            SELECT timestamp, value, quality, source_timestamp, source
            FROM [{table_name}]
            WHERE timestamp >= ? AND timestamp <= ?
            ORDER BY timestamp ASC
        """
        cursor = await self._db.execute(sql, (start_time, end_time))
        rows = await cursor.fetchall()

        return [
            {
                "timestamp": row["timestamp"],
                "value": round(row["value"], 2) if row["value"] is not None else None,
                "quality": row["quality"],
                "source_timestamp": row["source_timestamp"],
                "source": row["source"],
            }
            for row in rows
        ]

    async def count_rows(self, node_id: str, start_time: str, end_time: str) -> int:
        """统计窗口内实际行数（COUNT 走 timestamp 覆盖索引，月窗口实测 0.1~0.5 秒）。
        供查询护栏做精确限量——时间估算模型会被实际写入密度（约 2.6 秒/条）严重低估。"""
        if not self._db:
            return 0
        table_name = self._safe_table_name(node_id)
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        if not await cursor.fetchone():
            return 0
        cursor = await self._db.execute(
            f"SELECT COUNT(*) AS c FROM [{table_name}] WHERE timestamp >= ? AND timestamp <= ?",
            (start_time, end_time),
        )
        row = await cursor.fetchone()
        return int(row["c"] or 0)

    async def count_rows_many(
        self,
        node_ids: List[str],
        start_time: str,
        end_time: str,
        interval_seconds: int = 0,
        max_workers: int = 8,
    ) -> Dict[str, int]:
        """并行统计各节点窗口内的真实数据点数（2026-12-03 统一护栏）。

        - interval<=0：COUNT(*) 原始行数（实时卡片原始趋势的真实点数）
        - interval>0 ：COUNT(DISTINCT bucket) —— 与 read_history 的桶聚合口径完全一致，
                       即查询真正会返回给前端的点数，而非原始行数。
        实测酸化 19 点 / 3 天窗口：原始 0.14s，桶数 0.58s（8 线程独立只读连接）。
        """
        result: Dict[str, int] = {nid: 0 for nid in node_ids}
        if not self._db:
            return result
        await self.flush()  # 与查询同口径：先刷 buffer，避免护栏与查询看到的数据不一致

        loop = asyncio.get_running_loop()

        def _count_one(args) -> int:
            table_name, iv = args
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                cur = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
                )
                if not cur.fetchone():
                    return 0
                if iv and iv > 0:
                    try:
                        epoch = int(datetime.fromisoformat(start_time).timestamp())
                    except (ValueError, TypeError):
                        epoch = 0
                    sql = (
                        "SELECT COUNT(DISTINCT CAST((CAST(strftime('%s', timestamp) AS INTEGER) - ?) / ? AS INTEGER)) "
                        f"FROM [{table_name}] WHERE timestamp >= ? AND timestamp <= ?"
                    )
                    cur = conn.execute(sql, (epoch, iv, start_time, end_time))
                else:
                    cur = conn.execute(
                        f"SELECT COUNT(*) FROM [{table_name}] WHERE timestamp >= ? AND timestamp <= ?",
                        (start_time, end_time),
                    )
                return int(cur.fetchone()[0] or 0)
            finally:
                conn.close()

        sem = asyncio.Semaphore(max(1, int(max_workers)))

        async def _one(nid: str):
            async with sem:
                return nid, await loop.run_in_executor(
                    None, _count_one, (self._safe_table_name(nid), interval_seconds)
                )

        pairs = await asyncio.gather(*[_one(nid) for nid in node_ids])
        for nid, n in pairs:
            result[nid] = n
        return result

    async def read_history_many(
        self,
        node_ids: List[str],
        start_time: str,
        end_time: str,
        interval_seconds: int = 0,
        max_workers: int = 8,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """批量并行查询多节点历史数据（P1-1 查询性能配套，2026-12-03）。

        旧路径：API 层 await 循环逐表调 read_history —— aiosqlite 单连接串行执行，
        20 张表 × 月窗口冷缓存实测 ≈ 5.6 秒。WAL 允许多读并发，本方法在先统一
        flush 之后，用线程池 + 每任务独立只读 sqlite3 连接并行查询，
        总耗时 ≈ 最慢单张表。查询逻辑与 read_history 完全同构（桶聚合口径一致）。
        返回 {node_id: rows}，rows 结构与 read_history 单表返回一致。
        """
        result: Dict[str, List[Dict[str, Any]]] = {nid: [] for nid in node_ids}
        if not self._db:
            logger.warning("history_db_not_connected")
            return result
        await self.flush()  # 先统一刷一次 buffer，确保并行读时数据最新

        loop = asyncio.get_running_loop()

        def _query_one(table_name: str) -> List[Dict[str, Any]]:
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                cur = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                )
                if not cur.fetchone():
                    return []
                if interval_seconds and interval_seconds > 0:
                    try:
                        start_epoch = int(datetime.fromisoformat(start_time).timestamp())
                    except (ValueError, TypeError):
                        start_epoch = 0
                    sql = """
                        WITH ranked AS (
                            SELECT timestamp, value, quality, source_timestamp, source,
                                   CAST((CAST(strftime('%s', timestamp) AS INTEGER) - ?) / ? AS INTEGER) AS bucket
                            FROM [{}] WHERE timestamp >= ? AND timestamp <= ?
                        ),
                        first_ts AS (
                            SELECT bucket, MIN(timestamp) AS ts FROM ranked GROUP BY bucket
                        )
                        SELECT r.timestamp, r.value, r.quality, r.source_timestamp, r.source
                        FROM first_ts f JOIN ranked r ON r.timestamp = f.ts
                        ORDER BY r.timestamp ASC
                    """.format(table_name)
                    cur = conn.execute(sql, (start_epoch, interval_seconds, start_time, end_time))
                else:
                    cur = conn.execute(
                        f"SELECT timestamp, value, quality, source_timestamp, source"
                        f" FROM [{table_name}] WHERE timestamp >= ? AND timestamp <= ?"
                        f" ORDER BY timestamp ASC",
                        (start_time, end_time),
                    )
                return [
                    {
                        "timestamp": row["timestamp"],
                        "value": round(row["value"], 2) if row["value"] is not None else None,
                        "quality": row["quality"],
                        "source_timestamp": row["source_timestamp"],
                        "source": row["source"],
                    }
                    for row in cur.fetchall()
                ]
            finally:
                conn.close()

        sem = asyncio.Semaphore(max(1, int(max_workers)))

        async def _one(nid: str):
            async with sem:
                return nid, await loop.run_in_executor(
                    None, _query_one, self._safe_table_name(nid)
                )

        pairs = await asyncio.gather(*[_one(nid) for nid in node_ids])
        for nid, rows in pairs:
            result[nid] = rows
        return result

    async def read_fault_summary(
        self, node_id: str, start_time: str, end_time: str,
        merge_seconds: int = 60, include_events: bool = True,
        max_events: int = 5000, strict_min_seconds: float = 5.0,
    ) -> Dict[str, Any]:
        """
        全窗口故障聚合（针对 ERR 布尔量 0/1）：扫描整段窗口，
        统计是否出现过 1、异常次数、首次/最近异常时间。
        不使用 LIMIT，长窗口（月/年）也不会漏掉后期瞬时故障。

        故障次数口径（event_count）：ERR 由 0 变 1 再变 0 算 1 次故障
        （即数 0→1 上升沿；窗口起始即为 1 的计 1 次）。
        merge_seconds：短暂回落容忍，恢复后 60 秒内又变 1 的判定为信号抖动，
        该 1 段整段丢弃（不计次数、不计时长）。
        严格口径：仅统计「非抖动且单段持续 > strict_min_seconds 秒」的故障段
        （0-1-0 持续时间 5 秒以内只算普通故障，不计入严格次数与时长）；
        strict_min_seconds 默认 5 秒。
        因此严格口径次数 ≤ 默认口径次数。
        另返回累计故障时长 fault_seconds 与最长单次 longest_seconds（秒）；
        以及严格口径的
        strict_event_count / strict_fault_seconds / strict_longest_seconds。

        事件明细 events：窗口内每个连续 1 段一行（含被判定为抖动的段），
        每条含 start / end / seconds / counted / strict；
        counted=false 表示该段被默认口径判定为抖动；
        strict=true 表示计入严格口径（非抖动且持续 > strict_min_seconds 秒）。
        longest_start / longest_end 为默认口径最长单次故障的起止时间，
        strict_longest_start / strict_longest_end 为严格口径的。
        max_events 限制单节点返回条数，超出时截断并置 events_truncated=True。
        """
        await self.flush()  # 先刷新 buffer 确保最新数据

        table_name = self._safe_table_name(node_id)
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        if not await cursor.fetchone():
            return {"has_fault": False, "fault_count": 0, "event_count": 0,
                    "fault_seconds": 0, "longest_seconds": 0,
                    "longest_start": None, "longest_end": None,
                    "strict_event_count": 0, "strict_fault_seconds": 0, "strict_longest_seconds": 0,
                    "strict_longest_start": None, "strict_longest_end": None,
                    "events": [], "events_truncated": False,
                    "first_fault": None, "last_fault": None}

        sql = f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN value <> 0 THEN 1 ELSE 0 END) AS fault_count,
                MIN(CASE WHEN value <> 0 THEN timestamp END) AS first_fault,
                MAX(CASE WHEN value <> 0 THEN timestamp END) AS last_fault,
                MAX(value) AS max_val
            FROM [{table_name}]
            WHERE timestamp >= ? AND timestamp <= ?
        """
        cursor = await self._db.execute(sql, (start_time, end_time))
        row = await cursor.fetchone()
        fault_count = int(row["fault_count"] or 0)
        result = {
            "has_fault": fault_count > 0,
            "fault_count": fault_count,
            "event_count": 0,
            "fault_seconds": 0,
            "longest_seconds": 0,
            "longest_start": None,
            "longest_end": None,
            "strict_event_count": 0,
            "strict_fault_seconds": 0,
            "strict_longest_seconds": 0,
            "strict_longest_start": None,
            "strict_longest_end": None,
            "events": [],
            "events_truncated": False,
            "first_fault": row["first_fault"],
            "last_fault": row["last_fault"],
        }
        if fault_count == 0:
            return result

        # 事件统计：取窗口内所有值跳变点（0→1 / 1→0），按上升沿归并故障次数
        trans_sql = f"""
            WITH f AS (
                SELECT timestamp, value,
                       LAG(value) OVER (ORDER BY timestamp) AS prev_v
                FROM [{table_name}]
                WHERE timestamp >= ? AND timestamp <= ?
            )
            SELECT timestamp, value FROM f
            WHERE prev_v IS NOT NULL AND value <> prev_v
            ORDER BY timestamp
        """
        cursor = await self._db.execute(trans_sql, (start_time, end_time))
        transitions = await cursor.fetchall()

        first_fault_dt = datetime.fromisoformat(result["first_fault"])
        last_fault_dt = datetime.fromisoformat(result["last_fault"])

        # 默认口径（容忍 merge_seconds 秒内回落）
        events = _merge_fault_events(transitions, first_fault_dt, last_fault_dt, merge_seconds)
        durations = [(e - s).total_seconds() for s, e in events]
        result["event_count"] = len(events)
        result["fault_seconds"] = int(sum(durations))
        result["longest_seconds"] = int(max(durations)) if durations else 0

        # 严格口径：非抖动 且 单段持续 > strict_min_seconds 秒
        # （0-1-0 持续时间 5 秒以内只算普通故障，不计入严格次数与时长）
        strict_pairs = [(s, e) for s, e in events
                        if (e - s).total_seconds() > strict_min_seconds]
        strict_durations = [(e - s).total_seconds() for s, e in strict_pairs]
        result["strict_event_count"] = len(strict_pairs)
        result["strict_fault_seconds"] = int(sum(strict_durations))
        result["strict_longest_seconds"] = int(max(strict_durations)) if strict_durations else 0

        # 最长单次故障的起止时间（两套口径各一组）
        if durations:
            li = durations.index(max(durations))
            result["longest_start"] = events[li][0].isoformat(sep=" ")
            result["longest_end"] = events[li][1].isoformat(sep=" ")
        if strict_durations:
            sli = strict_durations.index(max(strict_durations))
            result["strict_longest_start"] = strict_pairs[sli][0].isoformat(sep=" ")
            result["strict_longest_end"] = strict_pairs[sli][1].isoformat(sep=" ")

        # 事件明细：窗口内每个连续 1 段一行（含被判定为抖动的段），
        # counted=默认口径是否计入；strict=是否计入严格口径（非抖动且持续>strict_min_seconds）
        if include_events:
            all_segments = _merge_fault_events(transitions, first_fault_dt, last_fault_dt, 0)
            counted_keys = {(s.isoformat(), e.isoformat()) for s, e in events}
            out = []
            for s, e in all_segments:
                sec = (e - s).total_seconds()
                counted = (s.isoformat(), e.isoformat()) in counted_keys
                out.append({
                    "start": s.isoformat(sep=" "),
                    "end": e.isoformat(sep=" "),
                    "seconds": round(sec, 3),
                    "counted": counted,
                    "strict": counted and sec > strict_min_seconds,
                })
            if len(out) > max_events:
                out = out[:max_events]
                result["events_truncated"] = True
            result["events"] = out
        return result

    async def read_fault_summary_many(
        self,
        node_ids: List[str],
        start_time: str,
        end_time: str,
        merge_seconds: int = 60,
        include_events: bool = True,
        max_events: int = 5000,
        strict_min_seconds: float = 5.0,
        max_workers: int = 8,
    ) -> Dict[str, Dict[str, Any]]:
        """批量并行查询多节点故障聚合（2026-12-06，与 read_history_many 同款套路）。

        旧路径：API 层 await 循环逐表调 read_fault_summary —— aiosqlite 单连接
        串行执行，ERR 表年窗口单表聚合+LAG 实测约 1.5s，5 节点串行 7.4s。
        本方法先统一 flush，再用线程池 + 每任务独立只读连接并行，
        总耗时 ≈ 最慢单表（5 节点年窗口实测 1.9s，约 4 倍提速）。
        查询与归并逻辑与 read_fault_summary 完全同构（聚合口径/抖动归并/严格口径一致）。
        返回 {node_id: summary_dict}，结构同 read_fault_summary 单表返回。
        """
        def _empty() -> Dict[str, Any]:
            return {"has_fault": False, "fault_count": 0, "event_count": 0,
                    "fault_seconds": 0, "longest_seconds": 0,
                    "longest_start": None, "longest_end": None,
                    "strict_event_count": 0, "strict_fault_seconds": 0,
                    "strict_longest_seconds": 0,
                    "strict_longest_start": None, "strict_longest_end": None,
                    "events": [], "events_truncated": False,
                    "first_fault": None, "last_fault": None}

        result: Dict[str, Dict[str, Any]] = {nid: _empty() for nid in node_ids}
        if not self._db:
            logger.warning("history_db_not_connected")
            return result
        await self.flush()  # 先统一刷一次 buffer

        loop = asyncio.get_running_loop()
        sem = asyncio.Semaphore(max(1, int(max_workers)))

        def _summary_one(table_name: str) -> Dict[str, Any]:
            """同步函数：独立只读连接跑单节点完整故障聚合（逻辑同 read_fault_summary）。"""
            conn = sqlite3.connect(self.db_path, timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                cur = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                )
                if not cur.fetchone():
                    return _empty()

                agg_sql = f"""
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN value <> 0 THEN 1 ELSE 0 END) AS fault_count,
                        MIN(CASE WHEN value <> 0 THEN timestamp END) AS first_fault,
                        MAX(CASE WHEN value <> 0 THEN timestamp END) AS last_fault,
                        MAX(value) AS max_val
                    FROM [{table_name}]
                    WHERE timestamp >= ? AND timestamp <= ?
                """
                row = conn.execute(agg_sql, (start_time, end_time)).fetchone()
                fault_count = int(row["fault_count"] or 0)
                out = _empty()
                out["fault_count"] = fault_count
                out["has_fault"] = fault_count > 0
                out["first_fault"] = row["first_fault"]
                out["last_fault"] = row["last_fault"]
                if fault_count == 0:
                    return out

                trans_sql = f"""
                    WITH f AS (
                        SELECT timestamp, value,
                               LAG(value) OVER (ORDER BY timestamp) AS prev_v
                        FROM [{table_name}]
                        WHERE timestamp >= ? AND timestamp <= ?
                    )
                    SELECT timestamp, value FROM f
                    WHERE prev_v IS NOT NULL AND value <> prev_v
                    ORDER BY timestamp
                """
                transitions = conn.execute(trans_sql, (start_time, end_time)).fetchall()

                first_fault_dt = datetime.fromisoformat(out["first_fault"])
                last_fault_dt = datetime.fromisoformat(out["last_fault"])

                events = _merge_fault_events(transitions, first_fault_dt, last_fault_dt, merge_seconds)
                durations = [(e - s).total_seconds() for s, e in events]
                out["event_count"] = len(events)
                out["fault_seconds"] = int(sum(durations))
                out["longest_seconds"] = int(max(durations)) if durations else 0

                strict_pairs = [(s, e) for s, e in events
                                if (e - s).total_seconds() > strict_min_seconds]
                strict_durations = [(e - s).total_seconds() for s, e in strict_pairs]
                out["strict_event_count"] = len(strict_pairs)
                out["strict_fault_seconds"] = int(sum(strict_durations))
                out["strict_longest_seconds"] = int(max(strict_durations)) if strict_durations else 0

                if durations:
                    li = durations.index(max(durations))
                    out["longest_start"] = events[li][0].isoformat(sep=" ")
                    out["longest_end"] = events[li][1].isoformat(sep=" ")
                if strict_durations:
                    sli = strict_durations.index(max(strict_durations))
                    out["strict_longest_start"] = strict_pairs[sli][0].isoformat(sep=" ")
                    out["strict_longest_end"] = strict_pairs[sli][1].isoformat(sep=" ")

                if include_events:
                    all_segments = _merge_fault_events(transitions, first_fault_dt, last_fault_dt, 0)
                    counted_keys = {(s.isoformat(), e.isoformat()) for s, e in events}
                    ev_out = []
                    for s, e in all_segments:
                        sec = (e - s).total_seconds()
                        counted = (s.isoformat(), e.isoformat()) in counted_keys
                        ev_out.append({
                            "start": s.isoformat(sep=" "),
                            "end": e.isoformat(sep=" "),
                            "seconds": round(sec, 3),
                            "counted": counted,
                            "strict": counted and sec > strict_min_seconds,
                        })
                    if len(ev_out) > max_events:
                        ev_out = ev_out[:max_events]
                        out["events_truncated"] = True
                    out["events"] = ev_out
                return out
            finally:
                conn.close()

        async def _one(nid: str):
            async with sem:
                return nid, await loop.run_in_executor(
                    None, _summary_one, self._safe_table_name(nid)
                )

        pairs = await asyncio.gather(*[_one(nid) for nid in node_ids])
        for nid, summary in pairs:
            result[nid] = summary
        return result

    async def read_latest(self, node_id: str) -> Optional[Dict[str, Any]]:
        """读取节点的最新一条历史记录"""
        await self.flush()

        table_name = self._safe_table_name(node_id)
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        if not await cursor.fetchone():
            return None

        cursor = await self._db.execute(
            f"SELECT timestamp, value, quality FROM [{table_name}] ORDER BY id DESC LIMIT 1"
        )
        row = await cursor.fetchone()
        if not row:
            return None

        return {
            "timestamp": row["timestamp"],
            "value": round(row["value"], 2) if row["value"] is not None else None,
            "quality": row["quality"],
        }

    async def get_node_stats(self, node_id: str) -> Dict[str, Any]:
        """获取节点的历史数据统计"""
        table_name = self._safe_table_name(node_id)
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        if not await cursor.fetchone():
            return {"count": 0, "first": None, "last": None}

        cursor = await self._db.execute(
            f"SELECT COUNT(*) as cnt, MIN(timestamp) as first_ts, MAX(timestamp) as last_ts FROM [{table_name}]"
        )
        row = await cursor.fetchone()
        return {
            "count": row["cnt"],
            "first": row["first_ts"],
            "last": row["last_ts"],
        }

    async def list_stored_nodes(self) -> List[Dict[str, Any]]:
        """列出所有有历史数据的节点"""
        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'h_%'"
        )
        tables = await cursor.fetchall()

        nodes = []
        for row in tables:
            table_name = row["name"]
            cursor2 = await self._db.execute(
                f"SELECT COUNT(*) as cnt FROM [{table_name}]"
            )
            cnt_row = await cursor2.fetchone()
            # 反向解析 node_id（去掉 h_ 前缀）
            nodes.append({
                "table_name": table_name,
                "count": cnt_row["cnt"],
            })

        return sorted(nodes, key=lambda x: x["count"], reverse=True)

    # ------------------------------------------------------------------ #
    #  维护                                                                #
    # ------------------------------------------------------------------ #

    async def cleanup(self) -> int:
        """清理过期数据（超过 retention_days）"""
        cutoff = (datetime.now() - timedelta(days=self.retention_days)).isoformat()
        total_deleted = 0

        cursor = await self._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'h_%'"
        )
        tables = await cursor.fetchall()

        for row in tables:
            table_name = row["name"]
            cursor2 = await self._db.execute(
                f"SELECT COUNT(*) as cnt FROM [{table_name}] WHERE timestamp < ?",
                (cutoff,),
            )
            cnt_row = await cursor2.fetchone()
            if cnt_row["cnt"] > 0:
                await self._db.execute(
                    f"DELETE FROM [{table_name}] WHERE timestamp < ?",
                    (cutoff,),
                )
                total_deleted += cnt_row["cnt"]

        await self._db.commit()
        if total_deleted > 0:
            logger.info("history_db_cleanup", deleted=total_deleted, cutoff=cutoff)

        return total_deleted

    async def get_db_size(self) -> int:
        """获取数据库文件大小（字节）"""
        try:
            return os.path.getsize(self.db_path)
        except FileNotFoundError:
            return 0
