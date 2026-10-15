"""
OPC UA REST API 桥接器 - 主应用入口
Author: WorkBuddy SRE
Version: 3.0.0

v3.0.0 改动：
- 适配自适应采集模式（client.py v6.0.0）
- 记录启动时间供健康检查使用
- API 层只从缓存读取
"""

import os
import sys
import logging
import time
import asyncio
import io
import math
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List

from fastapi import FastAPI, Depends, HTTPException, status, Query, Form, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import structlog
from pydantic import BaseModel, Field
import openpyxl
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
import jwt

from src.config.settings import settings
from src.monitoring.metrics import metrics_registry
from src.monitoring.health import HealthCheck
from src.opcua_client.client import OPCUAClient

# 配置结构化日志
structlog.configure(
    processors=[
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer()
    ],
    # V1.5 日志降噪：过滤 DEBUG 级高频事件
    # (cloud_sync_ok / history_db_flushed / heartbeat_written 每秒多条，是 stdout 刷屏主因)，
    # 仅输出 INFO 及以上，避免日志无限增长。
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO)
)
logger = structlog.get_logger()


def _load_active_nodes() -> list:
    """从 config/nodes.py 加载当前启用的订阅位点。

    节点清单的唯一权威来源是 config/nodes.py（由位点清单 Excel 生成），
    与 reporter/config.py 共用同一份定义，避免订阅与报表口径不一致。
    """
    import importlib

    nodes_dir = Path(__file__).resolve().parents[2] / "config"
    if str(nodes_dir) not in sys.path:
        sys.path.insert(0, str(nodes_dir))
    try:
        mod = importlib.import_module("nodes")
        return list(mod.active_nodes())
    except Exception as e:
        logger.error("default_nodes_load_failed", error=str(e))
        raise RuntimeError(
            "无法加载 config/nodes.py（%s）。请运行 同步位点.bat 从位点清单表格重新生成。" % e
        )

# OPC UA 客户端实例
opcua_client: Optional[OPCUAClient] = None

# 认证
security = HTTPBearer()

# JWT 配置（生产环境请用环境变量存储 SECRET_KEY）
JWT_SECRET_KEY = settings.SECRET_KEY
JWT_ALGORITHM = settings.ALGORITHM
JWT_EXPIRE_MINUTES = settings.ACCESS_TOKEN_EXPIRE_MINUTES  # 30 分钟

def create_access_token(data: dict) -> str:
    """生成 JWT access token"""
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=JWT_EXPIRE_MINUTES)
    to_encode["exp"] = expire
    return jwt.encode(to_encode, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)

async def get_current_user(cred: HTTPAuthorizationCredentials = Depends(security)):
    """JWT 鉴权依赖：验证 token，失败抛 401"""
    try:
        payload = jwt.decode(cred.credentials, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise HTTPException(status_code=401, detail="Token 无效", headers={"WWW-Authenticate": "Bearer"})
        return username
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token 已过期", headers={"WWW-Authenticate": "Bearer"})
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token 无效", headers={"WWW-Authenticate": "Bearer"})

# 登录账号密码
# 2026-10-15 安全加固：原实现把默认密码硬编码在代码里，且用 os.environ.get 读取 ——
# 而 .env 由 pydantic-settings 加载、不会写入 os.environ，导致配置根本落不到代码上。
# 现改为统一从 settings 读取（走 .env），代码里不再出现任何密码。
LOGIN_USERNAME = settings.DASHBOARD_USERNAME
LOGIN_PASSWORD = settings.DASHBOARD_PASSWORD
TOTP_SECRET = settings.DASHBOARD_TOTP_SECRET  # 留空 = 关闭动态口令

# 登录防爆破：记录每个账号的失败次数与解锁时间
_LOGIN_FAILS: Dict[str, Dict[str, float]] = {}

def _login_remain_lock(username: str) -> int:
    """返回该账号尚需等待的秒数，0 表示未锁定"""
    rec = _LOGIN_FAILS.get(username)
    if not rec:
        return 0
    locked_until = rec.get("locked_until", 0.0)
    if locked_until <= 0:
        return 0  # 从未触发过锁定，必须保留记录，否则失败次数会被清掉、永远锁不上
    remain = locked_until - time.time()
    if remain <= 0:
        _LOGIN_FAILS.pop(username, None)  # 锁定期已过，清除
        return 0
    return int(remain)

def _verify_totp(code: str) -> bool:
    """校验 TOTP 动态口令（6 位，30 秒一变）。未启用时返回 True。"""
    if not TOTP_SECRET:
        return True
    if not code:
        return False
    try:
        import pyotp  # 仅启用动态口令时才需要
    except ImportError:
        logger.error("totp_not_installed",
                     message="已配置 DASHBOARD_TOTP_SECRET 但未安装 pyotp，无法校验动态口令")
        return False
    try:
        return pyotp.TOTP(TOTP_SECRET).verify(str(code).strip(), valid_window=1)
    except Exception:
        return False

# 启动自检：密钥仍是出厂默认值等于任何人可自签令牌，必须显式告警
if JWT_SECRET_KEY == "your-secret-key-here-change-in-production":
    logger.error("insecure_default_secret",
                 message="SECRET_KEY 仍是出厂默认值，任何人可伪造管理员令牌！请立即在 .env 中配置随机密钥")

# 应用启动时间
_start_time = time.time()

# 应用生命周期管理
@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global opcua_client
    logger.info("opcua_bridge_starting", version="3.0.0")
    
    # 初始化 OPC UA 客户端并启动自适应采集
    opcua_client = OPCUAClient(
        endpoint=settings.OPCUA_ENDPOINT,
        username=settings.OPCUA_USERNAME,
        password=settings.OPCUA_PASSWORD,
        security_policy=None,
        security_mode=None
    )
    opcua_client._start_time = _start_time

    # 预注册默认采集节点（必须在 start() 之前，否则无推送触发退避）
    # 节点来源：config/nodes.py（由位点清单 Excel 表格生成，勿手工编辑本段）
    # 与 reporter/config.py 共用同一份清单，保证订阅与报表口径一致。
    _DEFAULT_NODE_IDS = _load_active_nodes()
    logger.info("default_nodes_loaded", count=len(_DEFAULT_NODE_IDS))
    opcua_client.add_nodes(_DEFAULT_NODE_IDS)

    ok = await opcua_client.start()
    if ok:
        logger.info("opcua_adaptive_collect_started", endpoint=settings.OPCUA_ENDPOINT)
    else:
        logger.error("opcua_collect_start_failed")
    
    yield
    
    # 关闭时
    if opcua_client:
        try:
            await opcua_client.stop()
        except Exception:
            pass
    logger.info("opcua_bridge_shutdown")


# 创建 FastAPI 应用
app = FastAPI(
    title="OPC UA REST API Bridge",
    description="轻量级 OPC UA 到 REST API 的桥接器（自适应采集模式）",
    version="3.0.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.DEBUG else None,
    redoc_url="/redoc" if settings.DEBUG else None
)

# CORS 中间件
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ========== CharsetMiddleware：给所有响应加 charset=utf-8 ==========
class CharsetMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # 拦截 send，修改响应头
        original_send = send
        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = dict(message.get("headers", []))
                # 如果有 content-type 但没有 charset，自动追加
                ct = headers.get(b"content-type", b"").decode("utf-8", errors="ignore")
                if ct and "charset" not in ct.lower():
                    if ct.startswith("text/") or "application/json" in ct:
                        new_ct = ct + "; charset=utf-8"
                        headers[b"content-type"] = new_ct.encode("utf-8")
                        message["headers"] = list(headers.items())
            await original_send(message)

        await self.app(scope, receive, send_wrapper)

app.add_middleware(CharsetMiddleware)

# 全局异常处理
@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    """全局异常处理"""
    logger.error("unexpected_error", path=request.url.path, error=str(exc), exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error"}
    )

# 健康检查路由
@app.get("/health", tags=["监控"])
async def health_check():
    """系统健康检查"""
    if not opcua_client:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "unhealthy", "detail": "客户端未初始化"}
        )

    health = HealthCheck(opcua_client)
    status_result = await health.check_all()
    
    if status_result["status"] == "healthy":
        return status_result
    else:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=status_result
        )

# 登录端点（无需鉴权）
@app.post("/api/v1/auth/login", tags=["认证"], summary="用户登录，返回 JWT")
async def login(request: Request, username: str = Form(...), password: str = Form(...), totp: str = Form("")):
    """验证账号密码（+ 动态口令），返回 JWT access token"""
    client_ip = request.client.host if request.client else "unknown"

    # 1) 防爆破：账号处于锁定期则直接拒绝
    remain = _login_remain_lock(username)
    if remain > 0:
        logger.warning("login_locked", username=username, ip=client_ip, remain_seconds=remain)
        raise HTTPException(status_code=429, detail=f"尝试过于频繁，请 {remain} 秒后重试")

    # 2) 校验账号密码。未配置密码时一律拒绝，避免出现空密码被放行
    ok = bool(LOGIN_PASSWORD) and username == LOGIN_USERNAME and password == LOGIN_PASSWORD

    # 3) 动态口令（配置了 DASHBOARD_TOTP_SECRET 才启用）
    totp_bad = False
    if ok and TOTP_SECRET and not _verify_totp(totp):
        ok = False
        totp_bad = True

    if ok:
        _LOGIN_FAILS.pop(username, None)
        logger.info("login_success", username=username, ip=client_ip)
        token = create_access_token({"sub": username, "role": "admin"})
        return {"access_token": token, "token_type": "bearer", "expires_minutes": JWT_EXPIRE_MINUTES}

    # 4) 失败计数与锁定
    rec = _LOGIN_FAILS.setdefault(username, {"count": 0, "locked_until": 0.0})
    rec["count"] += 1
    if rec["count"] >= settings.LOGIN_MAX_FAILS:
        rec["locked_until"] = time.time() + settings.LOGIN_LOCK_SECONDS
        rec["count"] = 0
        logger.warning("login_locked_out", username=username, ip=client_ip,
                       lock_seconds=settings.LOGIN_LOCK_SECONDS)
        raise HTTPException(
            status_code=429,
            detail=f"连续失败 {settings.LOGIN_MAX_FAILS} 次，已锁定 {settings.LOGIN_LOCK_SECONDS} 秒")

    logger.warning("login_failed", username=username, ip=client_ip,
                   fail_count=rec["count"], totp_invalid=totp_bad)
    raise HTTPException(status_code=401,
                        detail="动态口令错误" if totp_bad else "账号或密码错误")


@app.get("/api/v1/auth/login-mode", tags=["认证"], summary="登录模式：是否需要动态口令")
async def login_mode():
    """供前端判断登录框要不要显示动态口令输入框（无需鉴权，不泄露密钥）"""
    return {
        "totp_enabled": bool(TOTP_SECRET),
        "expires_minutes": JWT_EXPIRE_MINUTES,
    }


# 节点管理路由
@app.get("/api/v1/nodes", tags=["节点管理"])
async def get_nodes(
    user: str = Depends(get_current_user),
    node_id: Optional[str] = Query(None, description="起始节点ID，不填则从 Objects 根节点开始"),
    namespace: Optional[int] = Query(None, description="命名空间过滤，如 1 只返回 ns=1 的节点"),
    recursive: bool = Query(False, description="是否递归（默认关闭，数据量大时容易超时）"),
    limit: int = Query(200, ge=1, le=1000, description="单次返回最大节点数"),
    offset: int = Query(0, ge=0, description="分页偏移量")
):
    """
    获取 OPC UA 节点列表（分页）
    - 临时短连接浏览，用完即释放 Session
    - 不传 node_id 默认从 Objects 节点（ns=0;i=85）开始
    """
    if not opcua_client:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OPC UA 客户端未初始化"
        )

    try:
        nodes = await opcua_client.browse_nodes(
            node_id=node_id,
            namespace=namespace,
            recursive=recursive,
            max_nodes=limit,
            offset=offset
        )
        return {"nodes": nodes, "count": len(nodes), "offset": offset, "limit": limit}
    except Exception as e:
        error_msg = str(e)
        if "BadTooManySessions" in error_msg or "maximum number of sessions" in error_msg:
            cache_data = opcua_client.get_cache_snapshot()
            nodes = [
                {
                    "node_id": nid,
                    "namespace": int(nid.split("ns=")[1].split(";")[0]) if "ns=" in nid else 0,
                    "browse_name": nid,
                    "display_name": nid,
                    "node_class": "Variable",
                    "value": info.get("value"),
                    "quality": info.get("quality"),
                    "timestamp": info.get("timestamp"),
                }
                for nid, info in cache_data.items()
            ]
            return {"nodes": nodes, "count": len(nodes), "offset": 0, "limit": len(nodes), "fallback": "cache"}
        logger.error("get_nodes_failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"获取节点失败: {str(e)}"
        )

# 读取节点值
@app.get("/api/v1/nodes/{node_id}/value", tags=["数据读取"])
async def read_node_value(node_id: str, user: str = Depends(get_current_user)):
    """
    读取指定节点的当前值（从缓存读取，并注册到采集列表）
    """
    if not opcua_client:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OPC UA 客户端未连接"
        )
    
    try:
        value = await opcua_client.read_value(node_id)
        return {
            "node_id": node_id,
            "value": value["value"],
            "timestamp": value["timestamp"],
            "quality": value["quality"],
            "data_type": value["data_type"]
        }
    except Exception as e:
        logger.error("read_node_value_failed", node_id=node_id, error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"读取节点值失败: {str(e)}"
        )

# 批量读取节点值
@app.post("/api/v1/nodes/batch-read", tags=["数据读取"])
async def batch_read_values(node_ids: list[str], user: str = Depends(get_current_user)):
    """
    批量读取多个节点的值（从缓存读取，并注册到采集列表）。
    首次请求时节点可能尚未采集到数据，订阅推送后即可获取。
    """
    if not opcua_client:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OPC UA 客户端未连接"
        )

    try:
        results = await opcua_client.batch_read(node_ids)
        return {"results": results, "count": len(results)}
    except Exception as e:
        logger.error("batch_read_failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"批量读取失败: {str(e)}"
        )

# 查看订阅缓存状态
@app.get("/api/v1/cache/stats", tags=["监控"])
async def cache_stats(user: str = Depends(get_current_user)):
    """查看订阅缓存统计"""
    if not opcua_client:
        raise HTTPException(status_code=503, detail="OPC UA 客户端未连接")
    return {
        "cache_size": opcua_client.get_cache_size(),
        "registered_nodes": opcua_client.get_subscribed_count(),
        "cache_freshness_seconds": opcua_client.get_cache_freshness(),
        "connected": opcua_client.is_connected(),
        "collect_status": opcua_client.get_collect_status(),
        "yielded": opcua_client.is_yielded(),
    }

# 读取历史数据
@app.get("/api/v1/nodes/{node_id}/history", tags=["历史数据"])
async def read_history(
    node_id: str,
    user: str = Depends(get_current_user),
    start_time: str = Query(..., description="开始时间 (ISO格式)"),
    end_time: str = Query(..., description="结束时间 (ISO格式)"),
    max_points: int = Query(1000, description="最大数据点数")
):
    """读取节点的历史数据"""
    if not opcua_client:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="OPC UA 客户端未连接"
        )
    
    try:
        history = await opcua_client.read_history(
            node_id=node_id,
            start_time=start_time,
            end_time=end_time,
            max_points=max_points
        )
        return {
            "node_id": node_id,
            "history": history,
            "count": len(history)
        }
    except Exception as e:
        logger.error("read_history_failed", node_id=node_id, error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"读取历史数据失败: {str(e)}"
        )

# ─── 位点配置（看板专用）─────────────────────────────────
# 仪表类型中文名：由用户确认的叫法；表里若出现新类型，回退显示为代码本身
KIND_LABELS = {
    "TIT": "温度",
    "FIT": "流量",
    "PIT": "压力",
    "ZZT": "SIS转速",
    "AIT": "分析仪",
    "IIAS": "电流",
    "TZT": "SIS温度",
    "GSH": "阀位反馈",
    "PZT": "SIS压力",
    "LIT": "液位",
}


def _load_node_config():
    """读取 config/nodes.py（由 Excel 位点表同步生成）"""
    bridge_root = Path(__file__).resolve().parents[2]
    if str(bridge_root) not in sys.path:
        sys.path.insert(0, str(bridge_root))
    from config import nodes as N
    return N


@app.get("/api/v1/config/nodes", tags=["节点管理"])
async def get_config_nodes(user: str = Depends(get_current_user)):
    """
    看板专用的位点配置：分组 + 单位 + 故障信号配对 + 仪表类型。

    与 /api/v1/nodes 的区别：那个是 browse OPC UA 服务器（受单会话限制、
    失败时降级返回缓存快照），本接口直接读 config/nodes.py —— 与 Excel
    位点表同步，是看板分组/单位/类型的唯一权威来源。

    返回结构：
      groups: [{name, order, nodes:[{id, unit, err, kind}]}]  只含实时值(PV/VALUE)
      kinds : [{code, label, count}]  仪表类型及其数量，供筛选下拉使用
      total : 实时值点位总数
    """
    try:
        N = _load_node_config()
    except Exception as e:
        logger.error("load_node_config_failed", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"读取位点配置失败: {str(e)}",
        )

    units = getattr(N, "UNITS", {}) or {}

    def unit_of(node):
        if node in units:
            return units[node]
        if node.endswith(".ERR"):
            return units.get(node[:-4] + ".PV", units.get(node[:-4] + ".VALUE", ""))
        return ""

    groups = []
    kind_counter = {}
    total = 0

    for gname in N.active_groups():
        d = N.GROUPS[gname]
        items = []
        for pv in d.get("pv", []):
            kind = pv.split("_")[0]
            items.append({
                "id": pv,
                "unit": unit_of(pv),
                "err": d.get("err", {}).get(pv),
                "kind": kind,
            })
            kind_counter[kind] = kind_counter.get(kind, 0) + 1
            total += 1
        groups.append({
            "name": gname,
            "order": d.get("order", len(groups) + 1),
            "nodes": items,
        })

    kinds = [
        {"code": k, "label": KIND_LABELS.get(k, k), "count": c}
        for k, c in sorted(kind_counter.items(), key=lambda x: -x[1])
    ]

    return {"groups": groups, "kinds": kinds, "total": total}


# Dashboard 看板
@app.get("/dashboard", tags=["可视化"])
async def dashboard():
    """OPC UA 可视化看板"""
    from fastapi.responses import FileResponse
    import os
    # V2 看板：点位/分组/单位全部由 GET /api/v1/config/nodes 驱动
    # 回退 V1.4 只需把文件名改回 dashboard.html
    dashboard_path = os.path.join(os.path.dirname(__file__), "..", "..", "dashboard_v2.html")
    return FileResponse(dashboard_path, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})

# 本地静态资源（Chart.js 等），避免依赖外部 CDN，断网也能渲染趋势图
_STATIC_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "static")
os.makedirs(_STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

# Prometheus 指标端点
@app.get("/metrics", tags=["监控"])
async def metrics():
    """Prometheus 指标端点"""
    from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
    from starlette.responses import Response
    
    return Response(
        content=generate_latest(metrics_registry),
        media_type=CONTENT_TYPE_LATEST
    )

# 根路由
@app.get("/")
async def root():
    """API 根路径 — 自动跳转到 Dashboard"""
    return RedirectResponse(url="/dashboard")

# ─── 批量历史查询 + Excel 导出 ──────────────────────────

class BatchHistoryRequest(BaseModel):
    node_ids: List[str] = Field(..., description="节点ID列表，如 ['ns=1;s=FIT_05R301F01.PV']")
    start_time: str = Field(..., description="起始时间 ISO格式")
    end_time: str = Field(..., description="结束时间 ISO格式")
    interval_seconds: int = Field(60, ge=0, le=86400, description="采样间隔（秒），默认60，0=全量原始数据")

class BatchHistoryResponse(BaseModel):
    series: List[Dict[str, Any]]
    interval_seconds: int
    total_points: int

def _sample_data(rows: List[Dict], interval_seconds: int, start_time: str, end_time: str) -> List[Dict]:
    """对原始数据按时间间隔采样，取每个窗口的第一个值"""
    if not rows or interval_seconds <= 0:
        return rows

    start_ts = datetime.fromisoformat(start_time).timestamp()
    end_ts = datetime.fromisoformat(end_time).timestamp()
    sampled = []

    for row in rows:
        try:
            ts = datetime.fromisoformat(row["timestamp"]).timestamp()
        except (ValueError, TypeError):
            continue
        if ts < start_ts or ts > end_ts:
            continue
        bucket = int((ts - start_ts) / interval_seconds)
        if not sampled or bucket != sampled[-1].get("_bucket", -1):
            row["_bucket"] = bucket
            sampled.append(row)

    # 清理内部字段
    for r in sampled:
        r.pop("_bucket", None)
    return sampled


def _guard_window_points(start_time: str, end_time: str, interval_seconds: int, limit: int = 1000000) -> None:
    """透明护栏：防止极端组合（长窗口 + 极小采样间隔）撑爆服务。
    SQLite 服务端桶聚合实测百万级窗口仅需亚秒级耗时，上限设为 100 万点/条；
    仅在校验超限时抛 400 并明确提示；非静默截断，正常长窗口（合理间隔）不受影响。"""
    if not interval_seconds or interval_seconds <= 0:
        return
    try:
        span = (datetime.fromisoformat(end_time) - datetime.fromisoformat(start_time)).total_seconds()
    except (ValueError, TypeError):
        return
    if span <= 0:
        return
    approx = int(span / interval_seconds)
    if approx > limit:
        raise HTTPException(
            status_code=400,
            detail=f"所选范围与采样间隔组合点数过多（约 {approx // 10000} 万点/条），请增大采样间隔或缩小时间范围"
        )


@app.post("/api/v1/history/query", response_model=BatchHistoryResponse, tags=["历史数据"])
async def batch_history_query(req: BatchHistoryRequest, user: str = Depends(get_current_user)):
    """
    批量查询多节点历史数据（从 SQLite），支持时间采样。
    - 返回每个节点按 interval_seconds 采样后的序列
    """
    if not opcua_client or not opcua_client.history_db:
        raise HTTPException(status_code=503, detail="历史数据库未就绪")
    _guard_window_points(req.start_time, req.end_time, req.interval_seconds)

    series = []
    total = 0

    for node_id in req.node_ids:
        rows = await opcua_client.history_db.read_history(
            node_id=node_id,
            start_time=req.start_time,
            end_time=req.end_time,
            interval_seconds=req.interval_seconds,
        )
        sampled = _sample_data(rows, req.interval_seconds, req.start_time, req.end_time)
        series.append({
            "node_id": node_id,
            "display_name": node_id.split("s=")[-1] if "s=" in node_id else node_id,
            "points": [{"timestamp": r["timestamp"], "value": r["value"]} for r in sampled],
            "count": len(sampled),
        })
        total += len(sampled)

    return {"series": series, "interval_seconds": req.interval_seconds, "total_points": total}


@app.post("/api/v1/history/export", tags=["历史数据"])
async def batch_history_export(req: BatchHistoryRequest, user: str = Depends(get_current_user)):
    """
    批量查询历史数据并导出为 Excel 文件。
    - 参数与 /api/v1/history/query 一致
    - 返回 .xlsx 文件流
    """
    if not opcua_client or not opcua_client.history_db:
        raise HTTPException(status_code=503, detail="历史数据库未就绪")
    _guard_window_points(req.start_time, req.end_time, req.interval_seconds)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "历史数据报表"

    # 样式
    header_font = Font(bold=True, size=11, color="FFFFFF")
    header_fill = PatternFill(start_color="2F5496", end_color="2F5496", fill_type="solid")
    header_align = Alignment(horizontal="center", vertical="center")
    thin_border = Border(
        left=Side(style="thin"), right=Side(style="thin"),
        top=Side(style="thin"), bottom=Side(style="thin"),
    )

    # 表头
    ws.cell(row=1, column=1, value="时间").font = header_font
    ws.cell(row=1, column=1).fill = header_fill
    ws.cell(row=1, column=1).alignment = header_align
    ws.cell(row=1, column=1).border = thin_border

    col_idx = 2
    for node_id in req.node_ids:
        display = node_id.split("s=")[-1] if "s=" in node_id else node_id
        # 表头备注单位
        if "FIQ" in display.upper():
            display = f"{display} (kg)"
        elif "FIT" in display.upper() and "ERR" not in display.upper():
            display = f"{display} (kg/h)"
        elif "IIAS" in display.upper() and "ERR" not in display.upper():
            display = f"{display} (A)"
        elif "ERR" in display.upper():
            display = f"{display} (0/1)"
        cell = ws.cell(row=1, column=col_idx, value=display)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
        cell.border = thin_border
        col_idx += 1

    # 数据：按固定时间桶对齐（解决不同节点时间戳毫秒差异导致匹配失败的问题）
    start_ts = datetime.fromisoformat(req.start_time).timestamp()
    end_ts = datetime.fromisoformat(req.end_time).timestamp()
    interval = req.interval_seconds
    # 生成固定时间桶序列
    bucket_ts_list = []
    t = start_ts
    while t <= end_ts:
        bucket_ts_list.append(t)
        t += interval

    # 收集各节点数据并分配桶
    all_series = {}
    for node_id in req.node_ids:
        rows = await opcua_client.history_db.read_history(
            node_id=node_id, start_time=req.start_time,
            end_time=req.end_time, interval_seconds=req.interval_seconds,
        )
        # 按桶分配：每个桶取离桶起始时间最近的值
        bucket_vals = {}
        bucket_min_dist = {}
        for row in rows:
            try:
                ts = datetime.fromisoformat(row["timestamp"]).timestamp()
            except (ValueError, TypeError):
                continue
            if ts < start_ts or ts > end_ts:
                continue
            bucket_idx = int((ts - start_ts) / interval)
            bucket_start = start_ts + bucket_idx * interval
            dist = abs(ts - bucket_start)
            if bucket_idx not in bucket_vals or dist < bucket_min_dist[bucket_idx]:
                bucket_vals[bucket_idx] = row["value"]
                bucket_min_dist[bucket_idx] = dist
        all_series[node_id] = bucket_vals

    for row_idx, bucket_ts in enumerate(bucket_ts_list, start=2):
        bucket_idx = row_idx - 2
        # 格式化显示时间（去掉毫秒）
        label = datetime.fromtimestamp(bucket_ts).strftime("%Y-%m-%d %H:%M:%S")
        ws.cell(row=row_idx, column=1, value=label).border = thin_border
        for col_offset, node_id in enumerate(req.node_ids):
            val = all_series.get(node_id, {}).get(bucket_idx)
            cell = ws.cell(row=row_idx, column=2 + col_offset, value=val)
            cell.border = thin_border
            if val is not None:
                cell.number_format = '0.00'

    # 调整列宽
    ws.column_dimensions["A"].width = 22
    for i in range(len(req.node_ids)):
        col_letter = openpyxl.utils.get_column_letter(2 + i)
        ws.column_dimensions[col_letter].width = 16

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)

    filename = f"opcua_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

class FaultQueryRequest(BaseModel):
    node_ids: List[str] = Field(..., description="ERR 节点ID列表，如 ['ns=1;s=FIT_05R301F01.ERR']")
    start_time: str = Field(..., description="起始时间 ISO格式")
    end_time: str = Field(..., description="结束时间 ISO格式")
    merge_seconds: int = Field(60, description="短暂回落容忍秒数：恢复后该秒数内又变 1 判定为信号抖动并整段丢弃")
    strict_min_seconds: float = Field(5, description="严格口径门槛秒数：0-1-0 持续时间不超过该值只算普通故障，不计入严格次数与时长")
    include_events: bool = Field(True, description="是否返回故障事件明细（逐条起止时间）")
    max_events: int = Field(5000, description="单节点最多返回的事件明细条数，超出截断")


@app.post("/api/v1/history/faults", tags=["历史数据"])
async def query_faults(req: FaultQueryRequest, user: str = Depends(get_current_user)):
    """
    仪表故障查询：对所选 ERR 节点在整段窗口内做聚合，
    返回每个节点是否出现过故障(ERR=1)、异常次数、首次/最近异常时间。
    长窗口（月/年）也 100% 准确，不会漏掉后期瞬时故障。
    故障次数口径：ERR 0→1→0 算 1 次（默认容忍 60 秒内短暂回落）。
    同时返回严格口径（非抖动且单段持续 > 5 秒；5 秒以内只算普通故障）的
    strict_event_count / strict_fault_seconds。
    events 为故障事件明细（窗口内每个连续 1 段一条：start/end/seconds/counted/strict），
    counted=false 表示该段被默认口径判为抖动丢弃；strict=true 表示计入严格口径。
    """
    if not opcua_client or not opcua_client.history_db:
        raise HTTPException(status_code=503, detail="历史数据库未就绪")

    results = []
    for node_id in req.node_ids:
        s = await opcua_client.history_db.read_fault_summary(
            node_id, req.start_time, req.end_time, merge_seconds=req.merge_seconds,
            include_events=req.include_events, max_events=req.max_events,
            strict_min_seconds=req.strict_min_seconds,
        )
        display = node_id.split("s=")[-1] if "s=" in node_id else node_id
        results.append({
            "node_id": node_id,
            "display_name": display,
            "has_fault": s["has_fault"],
            "fault_count": s["fault_count"],
            "event_count": s["event_count"],
            "fault_seconds": s["fault_seconds"],
            "longest_seconds": s["longest_seconds"],
            "longest_start": s.get("longest_start"),
            "longest_end": s.get("longest_end"),
            "strict_event_count": s.get("strict_event_count", 0),
            "strict_fault_seconds": s.get("strict_fault_seconds", 0),
            "strict_longest_seconds": s.get("strict_longest_seconds", 0),
            "strict_longest_start": s.get("strict_longest_start"),
            "strict_longest_end": s.get("strict_longest_end"),
            "events": s.get("events", []),
            "events_truncated": s.get("events_truncated", False),
            "first_fault": s["first_fault"],
            "last_fault": s["last_fault"],
        })
    return {"results": results, "total": len(results)}


# 启动说明
if __name__ == "__main__":
    import uvicorn
    
    logger.info("starting_opcua_bridge")
    uvicorn.run(
        "src.api.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG,
        log_level="info"
    )
