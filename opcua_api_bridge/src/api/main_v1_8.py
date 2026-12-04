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

from fastapi import FastAPI, Depends, HTTPException, status, Query, Form, Request, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
import structlog
from pydantic import BaseModel, Field
import openpyxl
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
import jwt

from src.config.settings import settings
from src.auth import users as user_store
from src.monitoring.metrics import metrics_registry
from src.monitoring.health import HealthCheck
from src.opcua_client.client_v1_7 import OPCUAClient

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

    节点清单的唯一权威来源是 config/nodes.py（由点位清单 Excel 生成），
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
            "无法加载 config/nodes.py（%s）。请在看板前端「🔄 点位同步」重新导入点位清单。" % e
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

async def get_current_user(cred: HTTPAuthorizationCredentials = Depends(security)) -> Dict[str, Any]:
    """JWT 鉴权依赖：验证 token，失败抛 401。

    返回 ``{"username": str, "role": "admin"|"viewer"}``。
    注：历史端点里写的 ``user: str = Depends(...)`` 只是类型标注，实际不消费该值，
    因此改成返回 dict 不会破坏已有接口（已全量核过，无一处读取 user 变量）。
    """
    try:
        payload = jwt.decode(cred.credentials, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise HTTPException(status_code=401, detail="Token 无效", headers={"WWW-Authenticate": "Bearer"})
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token 已过期", headers={"WWW-Authenticate": "Bearer"})
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token 无效", headers={"WWW-Authenticate": "Bearer"})

    # 令牌本身合法还不够：账号可能已被删除或停用。
    # 不查的话，被删掉的账号拿旧令牌还能刷 8 小时数据（令牌有效期），这是真缝隙。
    # 角色也以库里的为准，改了权限 10 秒内生效，不用等令牌过期。
    u = await asyncio.to_thread(_user_state_cached, username)
    if not u or not u["active"]:
        raise HTTPException(status_code=401, detail="账号已被删除或停用",
                            headers={"WWW-Authenticate": "Bearer"})
    return {"username": username, "role": u["role"]}

async def get_current_user_report_view(request: Request) -> Dict[str, Any]:
    """报告在线打开专用鉴权：新标签无法带 Header，故允许 ?token= 传入。

    校验逻辑与 get_current_user 完全一致（含账号删除/停用检查），只是 token 来源
    兼容 query 与 Authorization Header 两种。仅用于 HTML 报告在线预览。
    """
    token = request.query_params.get("token")
    if not token:
        auth = request.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
    if not token:
        raise HTTPException(status_code=401, detail="未登录", headers={"WWW-Authenticate": "Bearer"})
    try:
        payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise HTTPException(status_code=401, detail="Token 无效")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token 已过期")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token 无效")
    u = await asyncio.to_thread(_user_state_cached, username)
    if not u or not u["active"]:
        raise HTTPException(status_code=401, detail="账号已被删除或停用")
    return {"username": username, "role": u["role"]}


async def require_admin(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """管理员依赖：只有 role=admin 能过。

    权限分工：看板查看、历史查询、报表导出等只读/导出端点用 get_current_user，
    操作员（viewer）登录即可使用；点位同步（会改生产配置）与账号管理这两类
    才走本依赖。新增端点时按此划分，不要把报表类接口误加进来。
    """
    if user.get("role") != user_store.ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user

# ==================== 账号体系（多用户） ====================
# 2026-10-15：单账号（.env）升级为多账号（data/users.db）。
# .env 里的 DASHBOARD_USERNAME / DASHBOARD_PASSWORD 只用于"users 表为空"时建出
# 第一个管理员，之后彻底失效 —— 不留两套凭据并存的缝隙。
# 若 users.db 被误删，重启服务会用 .env 重建管理员，不会把自己锁在门外。
try:
    _bootstrap = user_store.init_user_db()
    if _bootstrap["bootstrapped"]:
        logger.info("user_db_bootstrapped", username=_bootstrap["username"],
                    message="已从 .env 建出第一个管理员账号，.env 明文密码自此失效")
    else:
        logger.info("user_db_ready", user_count=_bootstrap["user_count"])
except Exception as e:  # pragma: no cover - 启动期兜底，失败必须留下日志而不是静默
    logger.error("user_db_init_failed", error=str(e),
                 message="账号库初始化失败，所有登录都会失败")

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

def _verify_totp(secret: str, code: str) -> bool:
    """校验某人的 TOTP 动态口令（6 位，30 秒一变，容忍 ±30 秒时钟偏差）。

    该账号未绑动态口令（secret 为空）时返回 True —— 不强制全员绑定。
    """
    if not secret:
        return True
    if not code:
        return False
    try:
        import pyotp  # 仅有人绑定动态口令时才需要
    except ImportError:
        logger.error("totp_not_installed",
                     message="账号已绑定动态口令但未安装 pyotp，无法校验")
        return False
    try:
        return pyotp.TOTP(secret).verify(str(code).strip(), valid_window=1)
    except Exception:
        return False


def _new_totp_secret() -> str:
    """生成一把新的 TOTP 密钥（base32）。pyotp 是可选依赖，缺了就明确报错而不是悄悄跳过。"""
    try:
        import pyotp
    except ImportError:
        raise HTTPException(status_code=500,
                            detail="服务端未安装 pyotp，无法使用动态口令（pip install pyotp segno）")
    return pyotp.random_base32()


def _totp_provisioning(secret: str, username: str) -> Dict[str, str]:
    """生成绑定用材料：otpauth 文本 + 二维码 data URI（供前端 img src 直接用）。"""
    import pyotp
    uri = pyotp.TOTP(secret).provisioning_uri(
        name=username, issuer_name="OPC-UA-Bridge")
    qr = ""
    try:
        import segno
        qr = segno.make(uri).png_data_uri(scale=6)
    except ImportError:
        logger.error("segno_not_installed", message="未安装 segno，无法显示绑定二维码")
    except Exception as e:
        logger.error("qr_make_failed", error=str(e))
    return {"otpauth_uri": uri, "qr_data_uri": qr}


# 账号状态缓存：令牌有效期 8 小时，若不查库，被删/被停用的账号能继续刷 8 小时数据。
# 每次请求都查库没必要（看板 2 秒一轮），缓存 10 秒 —— 既及时又把 sqlite 读降到 0.1 次/秒。
_USER_STATE_TTL = 10.0
_USER_STATE_CACHE: Dict[str, Any] = {}


def _user_state_cached(username: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    rec = _USER_STATE_CACHE.get(username)
    if rec is not None and now - rec[1] < _USER_STATE_TTL:
        return rec[0]
    try:
        u = user_store.get_user(username)
    except Exception as e:
        logger.error("user_state_read_failed", username=username, error=str(e))
        u = None
    _USER_STATE_CACHE[username] = (u, now)
    return u


def _invalidate_user_state(username: str) -> None:
    """账号被删/被禁用/角色被改后立刻清缓存，让旧令牌马上失效。"""
    _USER_STATE_CACHE.pop(username, None)


def _json_401(detail: str, **extra) -> JSONResponse:
    """登录失败的统一返回：前端靠 body 里的标志位决定下一步动作。"""
    return JSONResponse(status_code=401, content={"detail": detail, **extra})

# 启动自检（v1_8 加固）：密钥仍是出厂默认值等于任何人可自签令牌。
# 不再仅告警后继续运行——直接拒绝启动，避免 .env 丢失时以弱密钥暴露服务。
# 注意：本判断在模块导入期执行，生产服务若用默认密钥将启动失败并留下明确日志，
# 需运维在 .env 配置随机密钥后重启（生成命令见 .env.example）。
if JWT_SECRET_KEY == "your-secret-key-here-change-in-production":
    import os as _os
    _os.environ["DIGENT_INSECURE_SECRET"] = "1"
    raise RuntimeError(
        "拒绝启动：SECRET_KEY 仍是出厂默认值 your-secret-key-here-change-in-production。"
        "任何人可伪造管理员令牌。请在 .env 中配置随机密钥（python -c "
        "\"import secrets;print(secrets.token_urlsafe(48))\") 后重启服务。"
    )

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
        security_policy=settings.OPCUA_SECURITY_POLICY,
        security_mode=settings.OPCUA_SECURITY_MODE,
        cert_path=settings.OPCUA_CERT_PATH,
        key_path=settings.OPCUA_KEY_PATH,
        # 历史数据保留天数（滚动窗口，每日 03:30 清理；2026-12-04 接线，
        # 此前 cleanup() 无人调用、数据只增不减）
        history_retention_days=settings.HISTORY_RETENTION_DAYS,
    )
    opcua_client._start_time = _start_time

    # 预注册默认采集节点（必须在 start() 之前，否则无推送触发退避）
    # 节点来源：config/nodes.py（由点位清单 Excel 表格生成，勿手工编辑本段）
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

# GZip 压缩（P1-1 查询性能配套，2026-12-03）：82 万点响应 ≈ 45MB JSON，
# gzip 后约 6MB，局域网/Tailscale 传输时间降 5~8 倍，浏览器自动解压零感知
app.add_middleware(GZipMiddleware, minimum_size=10_000)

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

    # 2) 校验账号密码（查 data/users.db，scrypt 比对约 110ms，丢线程池别堵事件循环）
    ok = False
    totp_bad = False
    user = await asyncio.to_thread(user_store.verify_password, username, password)

    if user is not None:
        # 3) 该账号绑了动态口令就必须出示。两步走：先只交密码拿到 totp_required，
        #    前端弹出动态码框后再整体提交一次。密码已对，不计入防爆破失败计数。
        if user["totp_secret"] and not totp.strip():
            logger.info("login_totp_required", username=username, ip=client_ip)
            return _json_401("请输入手机认证器上的 6 位动态口令", totp_required=True)
        if _verify_totp(user["totp_secret"], totp):
            ok = True
        else:
            totp_bad = True

    if ok:
        _LOGIN_FAILS.pop(username, None)
        await asyncio.to_thread(user_store.touch_login, username)
        logger.info("login_success", username=username, ip=client_ip, role=user["role"])
        token = create_access_token({"sub": username, "role": user["role"]})
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_minutes": JWT_EXPIRE_MINUTES,
            "role": user["role"],
            "display_name": user["display_name"],
            "must_change_pw": user["must_change_pw"],
        }

    # 4) 失败计数与锁定（"缺动态码"已在上面提前返回，不走到这里）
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
    """供前端判断登录框要不要显示动态口令输入框（无需鉴权，只说"有人绑了"，不泄露密钥）"""
    return {
        "totp_enabled": await asyncio.to_thread(user_store.any_totp_bound),
        "expires_minutes": JWT_EXPIRE_MINUTES,
    }


# ==================== 账号自助（任何登录用户都能用） ====================
class PasswordChangeRequest(BaseModel):
    old_password: str = Field(..., description="当前密码")
    new_password: str = Field(..., min_length=user_store.MIN_PASSWORD_LEN, description="新密码")


class TotpBindRequest(BaseModel):
    password: str = Field(..., description="本人密码，二次确认身份后才发密钥")
    code: str = Field("", description="6 位动态码，绑定确认时提交")


class TotpConfirmRequest(BaseModel):
    secret: str = Field(..., description="bind 步骤返回的密钥")
    code: str = Field(..., description="手机认证器上的 6 位动态码")


class TotpUnbindRequest(BaseModel):
    password: str = Field(..., description="本人密码")


@app.get("/api/v1/auth/me", tags=["认证"], summary="当前登录者信息")
async def auth_me(user: Dict[str, Any] = Depends(get_current_user)):
    """前端据此渲染"用户管理"入口（仅管理员可见）与个人设置。"""
    u = await asyncio.to_thread(user_store.get_user, user["username"])
    if not u:
        raise HTTPException(status_code=401, detail="账号已被删除")
    return user_store.public_user(u)


@app.post("/api/v1/auth/password", tags=["认证"], summary="修改自己的密码")
async def change_own_password(req: PasswordChangeRequest,
                              user: Dict[str, Any] = Depends(get_current_user)):
    me = user["username"]
    if not await asyncio.to_thread(user_store.verify_password, me, req.old_password):
        raise HTTPException(status_code=400, detail="当前密码不正确")
    await asyncio.to_thread(user_store.set_password, me, req.new_password)
    await asyncio.to_thread(user_store.clear_must_change_pw, me)
    logger.info("password_changed_self", username=me)
    return {"message": "密码已修改"}


@app.post("/api/v1/auth/totp/bind", tags=["认证"], summary="绑定动态口令第一步：拿密钥和二维码")
async def totp_bind(req: TotpBindRequest, user: Dict[str, Any] = Depends(get_current_user)):
    """必须先验本人密码 —— 否则别人路过你没锁屏的电脑就能把你的动态口令绑到他手机上。

    返回的密钥只是"待生效"，需下一步 confirm 才算绑定成功。
    """
    me = user["username"]
    if not await asyncio.to_thread(user_store.verify_password, me, req.password):
        raise HTTPException(status_code=400, detail="密码不正确")
    secret = _new_totp_secret()
    info = _totp_provisioning(secret, me)
    return {"secret": secret, **info}


@app.post("/api/v1/auth/totp/confirm", tags=["认证"], summary="绑定动态口令第二步：用 6 位码确认")
async def totp_confirm(req: TotpConfirmRequest,
                       user: Dict[str, Any] = Depends(get_current_user)):
    """先用验证码证明"你手机上的码和这把密钥对得上"，再落库，避免绑错密钥被锁死。"""
    if not _verify_totp(req.secret, req.code):
        raise HTTPException(status_code=400, detail="动态口令不正确，请重新扫描二维码")
    await asyncio.to_thread(user_store.set_totp_secret, user["username"], req.secret)
    logger.info("totp_bound", username=user["username"])
    return {"message": "动态口令已绑定，下次登录需输入 6 位动态码"}


@app.post("/api/v1/auth/totp/unbind", tags=["认证"], summary="解绑自己的动态口令")
async def totp_unbind(req: TotpUnbindRequest,
                      user: Dict[str, Any] = Depends(get_current_user)):
    me = user["username"]
    if not await asyncio.to_thread(user_store.verify_password, me, req.password):
        raise HTTPException(status_code=400, detail="密码不正确")
    await asyncio.to_thread(user_store.set_totp_secret, me, "")
    logger.info("totp_unbound_self", username=me)
    return {"message": "动态口令已解绑"}


# ==================== 用户管理（仅管理员） ====================
class UserCreateRequest(BaseModel):
    username: str = Field(..., description="登录账号")
    password: str = Field(..., min_length=user_store.MIN_PASSWORD_LEN, description="初始密码")
    role: str = Field(user_store.ROLE_VIEWER, description="admin 或 viewer")
    display_name: str = Field("", description="显示名，如岗位/班组")


class UserPasswordResetRequest(BaseModel):
    new_password: str = Field(..., min_length=user_store.MIN_PASSWORD_LEN, description="新密码")
    force_change: bool = Field(True, description="是否要求该账号下次登录后改密码")


class UserActiveRequest(BaseModel):
    active: bool = Field(..., description="true 启用 / false 禁用")


@app.get("/api/v1/users", tags=["用户管理"], summary="账号列表（仅管理员）")
async def list_accounts(admin: Dict[str, Any] = Depends(require_admin)):
    return {"users": await asyncio.to_thread(user_store.list_users)}


@app.post("/api/v1/users", tags=["用户管理"], summary="新建账号（仅管理员）")
async def create_account(req: UserCreateRequest,
                         admin: Dict[str, Any] = Depends(require_admin)):
    try:
        await asyncio.to_thread(
            user_store.create_user, req.username, req.password, req.role, req.display_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info("user_created", by=admin["username"], username=req.username, role=req.role)
    return {"message": f"账号 {req.username} 已创建"}


@app.delete("/api/v1/users/{username}", tags=["用户管理"], summary="删除账号（仅管理员）")
async def delete_account(username: str, admin: Dict[str, Any] = Depends(require_admin)):
    if username == admin["username"]:
        raise HTTPException(status_code=400, detail="不能删除自己")
    target = await asyncio.to_thread(user_store.get_user, username)
    if not target:
        raise HTTPException(status_code=404, detail=f"账号 {username} 不存在")
    if target["role"] == user_store.ROLE_ADMIN:
        if await asyncio.to_thread(user_store.admin_count) <= 1:
            raise HTTPException(status_code=400, detail="至少保留一个管理员")
    try:
        await asyncio.to_thread(user_store.delete_user, username)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _invalidate_user_state(username)   # 让该账号手上的旧令牌立刻失效，不用等 8 小时
    logger.warning("user_deleted", by=admin["username"], username=username)
    return {"message": f"账号 {username} 已删除"}


@app.post("/api/v1/users/{username}/password", tags=["用户管理"], summary="重置他人密码（仅管理员）")
async def reset_account_password(username: str, req: UserPasswordResetRequest,
                                 admin: Dict[str, Any] = Depends(require_admin)):
    try:
        await asyncio.to_thread(
            user_store.set_password, username, req.new_password, req.force_change)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.warning("password_reset_by_admin", by=admin["username"],
                   username=username, force_change=req.force_change)
    return {"message": f"账号 {username} 密码已重置"}


@app.post("/api/v1/users/{username}/active", tags=["用户管理"], summary="启用/禁用账号（仅管理员）")
async def set_account_active(username: str, req: UserActiveRequest,
                             admin: Dict[str, Any] = Depends(require_admin)):
    if username == admin["username"] and not req.active:
        raise HTTPException(status_code=400, detail="不能禁用自己")
    try:
        await asyncio.to_thread(user_store.set_active, username, req.active)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _invalidate_user_state(username)
    logger.warning("user_active_changed", by=admin["username"],
                   username=username, active=req.active)
    return {"message": f"账号 {username} 已{'启用' if req.active else '禁用'}"}


@app.post("/api/v1/users/{username}/totp/unbind", tags=["用户管理"],
          summary="强制解绑他人动态口令（仅管理员，手机丢了用）")
async def admin_unbind_totp(username: str, admin: Dict[str, Any] = Depends(require_admin)):
    try:
        await asyncio.to_thread(user_store.set_totp_secret, username, "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.warning("totp_unbound_by_admin", by=admin["username"], username=username)
    return {"message": f"账号 {username} 的动态口令已解绑"}


# ==================== 搜索历史（按账号隔离，永久保留） ====================
# 每个账号只看得到自己的搜索记录：隔离键一律取 get_current_user 的 username，
# 绝不相信前端传来的用户名。admin 搜过的词 ope1 看不到，反之亦然。
class SearchKeywordRequest(BaseModel):
    keyword: str = Field(..., description="搜索过的位号或描述关键词")


@app.get("/api/v1/search-history", tags=["搜索历史"], summary="我的搜索历史（按最近使用倒序）")
async def get_search_history(user: Dict[str, Any] = Depends(get_current_user)):
    items = await asyncio.to_thread(user_store.list_search_history, user["username"])
    return {"items": items, "count": len(items)}


@app.post("/api/v1/search-history", tags=["搜索历史"], summary="记录一次搜索")
async def add_search_history(req: SearchKeywordRequest,
                             user: Dict[str, Any] = Depends(get_current_user)):
    kw = (req.keyword or "").strip()
    if not kw:
        return {"message": "空关键词已忽略", "recorded": False}
    await asyncio.to_thread(user_store.add_search_history, user["username"], kw)
    return {"message": "已记录", "recorded": True, "keyword": kw[:100]}


@app.delete("/api/v1/search-history", tags=["搜索历史"], summary="删除我的单条搜索记录")
async def delete_search_history(keyword: str, user: Dict[str, Any] = Depends(get_current_user)):
    await asyncio.to_thread(user_store.delete_search_history, user["username"], keyword)
    return {"message": "已删除该条记录"}


@app.delete("/api/v1/search-history/all", tags=["搜索历史"], summary="清空我的全部搜索记录")
async def clear_search_history(user: Dict[str, Any] = Depends(get_current_user)):
    await asyncio.to_thread(user_store.clear_search_history, user["username"])
    return {"message": "搜索历史已清空"}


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
    """每次从磁盘独立加载 config/nodes.py，避开 Python 模块缓存。

    V1.7 点位同步走零中断软重载，不重启服务；若沿用 from config import nodes，
    前端刷新拿到的永远是旧清单。
    """
    import importlib.util
    bridge_root = Path(__file__).resolve().parents[2]
    path = bridge_root / "config" / "nodes.py"
    spec = importlib.util.spec_from_file_location(
        "opcua_nodes_api_%d" % (time.time_ns() % 10 ** 9), path)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 config/nodes.py")
    N = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(N)
    return N


@app.get("/api/v1/config/nodes", tags=["节点管理"])
async def get_config_nodes(user: str = Depends(get_current_user)):
    """
    看板专用的位点配置：分组 + 单位 + 故障信号配对 + 仪表类型。

    与 /api/v1/nodes 的区别：那个是 browse OPC UA 服务器（受单会话限制、
    失败时降级返回缓存快照），本接口直接读 config/nodes.py —— 与 Excel
    位点表同步，是看板分组/单位/类型的唯一权威来源。

    返回结构：
      groups: [{name, order, nodes:[{id, unit, desc, err, kind}]}]  只含实时值(PV/VALUE)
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

    # 单位一律用生成物的 unit_of()（靠 ERR_TO_PV 反查，不拼后缀）；
    # 旧版 nodes.py 没有语义集合时退回本地最小实现，保证可回退。
    unit_of = getattr(N, "unit_of", None) or (
        lambda node: (getattr(N, "UNITS", {}) or {}).get(node, ""))
    desc_of = getattr(N, "desc_of", None) or (
        lambda node: (getattr(N, "DESCRIPTIONS", {}) or {}).get(node, ""))
    sep = getattr(N, "KIND_SEPARATOR", "_")
    labels = getattr(N, "KIND_LABELS", None) or KIND_LABELS
    ns = getattr(N, "NS", "ns=1;s=")
    fault_semantics = getattr(N, "FAULT_SEMANTICS", None) or {
        "active_values": [1, True, "1"], "quality_good": "Good",
        "normal_label": "Good", "fault_label": "Bad",
    }

    groups = []
    kind_counter = {}
    total = 0

    for gname in N.active_groups():
        d = N.GROUPS[gname]
        items = []
        for pv in d.get("pv", []):
            kind = pv.split(sep)[0]
            items.append({
                "id": pv,
                "unit": unit_of(pv),
                "desc": desc_of(pv),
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
        {"code": k, "label": labels.get(k, k), "count": c}
        for k, c in sorted(kind_counter.items(), key=lambda x: -x[1])
    ]

    return {
        "groups": groups, "kinds": kinds, "total": total,
        "ns": ns, "fault_semantics": fault_semantics,
        # 查询护栏限额下发：前端 updateEstimate 用它做提交前预估，单一事实源在 .env
        "limits": {
            "perSeries": settings.QUERY_MAX_BUCKETS_PER_SERIES,
            "totalPoints": settings.QUERY_MAX_TOTAL_POINTS,
        },
    }


# Dashboard 看板
@app.get("/dashboard", tags=["可视化"])
async def dashboard():
    """OPC UA 可视化看板"""
    from fastapi.responses import FileResponse
    import os
    # V4 看板：在 V3 基础上新增「点位同步」按钮与零中断软重载
    # 回退：把 NSSM 模块名改回 src.api.main_v1_6:app（V3 看板一并回来）
    dashboard_path = os.path.join(os.path.dirname(__file__), "..", "..", "dashboard_v4.html")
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


async def _guard_window_points(start_time: str, end_time: str, interval_seconds: int,
                               node_ids: List[str], history_db=None) -> None:
    """统一真实数据护栏（2026-12-03 用户定版）。

    两个入口（实时值卡片原始查询 / 历史数据采样查询）一律按【真实返回点数】检测，
    不再用任何时间估算（估算模型已被实际写入密度打穿过两次）：
    - interval>0：COUNT(DISTINCT bucket) 真实桶数，与 read_history 桶聚合口径一致；
    - interval<=0：COUNT(*) 窗口内真实原始行数。

    逐点位判定：单点 > QUERY_MAX_BUCKETS_PER_SERIES（默认 30 万）→ 400；
    累计 > QUERY_MAX_TOTAL_POINTS（默认 100 万）→ 400。超限一律明确拒绝，非静默截断。
    计数走 8 线程并行独立只读连接（酸化 19 点实测 0.6 秒），不构成新的性能瓶颈。
    """
    lim_series = settings.QUERY_MAX_BUCKETS_PER_SERIES
    lim_total = settings.QUERY_MAX_TOTAL_POINTS
    try:
        span = (datetime.fromisoformat(end_time) - datetime.fromisoformat(start_time)).total_seconds()
    except (ValueError, TypeError):
        return
    if span <= 0:
        return
    if history_db is None:
        return

    # 一次并行统计全部点位的真实点数（采样查桶数 / 原始查行数）
    counts = await history_db.count_rows_many(
        node_ids, start_time, end_time, interval_seconds
    )
    total = 0
    for nid in node_ids:
        n = counts.get(nid, 0)
        if n > lim_series:
            raise HTTPException(
                status_code=400,
                detail=f"点位 {nid.split('s=')[-1] if 's=' in nid else nid} 窗口内实际数据 {n:,} 行，"
                       f"超过单条 {lim_series:,} 行上限，请缩小时间范围或加大采样间隔",
            )
        total += n
    if total > lim_total:
        raise HTTPException(
            status_code=400,
            detail=f"窗口内实际数据共 {total:,} 行，超过总量上限 {lim_total:,}："
                   f"请缩小时间范围、减少点位或加大采样间隔（可在 .env 调大 QUERY_MAX_TOTAL_POINTS）",
        )


@app.post("/api/v1/history/query", response_model=BatchHistoryResponse, tags=["历史数据"])
async def batch_history_query(req: BatchHistoryRequest, user: str = Depends(get_current_user)):
    """
    批量查询多节点历史数据（从 SQLite），支持时间采样。
    - 返回每个节点按 interval_seconds 采样后的序列
    """
    if not opcua_client or not opcua_client.history_db:
        raise HTTPException(status_code=503, detail="历史数据库未就绪")
    await _guard_window_points(req.start_time, req.end_time, req.interval_seconds,
                               node_ids=req.node_ids, history_db=opcua_client.history_db)

    series = []
    total = 0

    # P1-1 查询性能配套（2026-12-03）：并行查询替代 await 逐表串行
    # （20 表月窗口冷查询实测 5.6s → 并行后 ≈ 最慢单表），并删掉 _sample_data 冗余二次采样
    # （interval>0 时 read_history 已在 SQL 层桶聚合；interval=0 时其本身返回全量原样，二次采样均为空操作）
    rows_map = await opcua_client.history_db.read_history_many(
        node_ids=req.node_ids,
        start_time=req.start_time,
        end_time=req.end_time,
        interval_seconds=req.interval_seconds,
    )
    for node_id in req.node_ids:
        rows = rows_map.get(node_id, [])
        series.append({
            "node_id": node_id,
            "display_name": node_id.split("s=")[-1] if "s=" in node_id else node_id,
            "points": [{"timestamp": r["timestamp"], "value": r["value"]} for r in rows],
            "count": len(rows),
        })
        total += len(rows)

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
    await _guard_window_points(req.start_time, req.end_time, req.interval_seconds,
                               node_ids=req.node_ids, history_db=opcua_client.history_db)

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


# ─── 看板报表导出（V1.6 新增，替代 生成月报表.bat）─────────────────
# 整月 309 点位最坏约 1300 万单元格 / 47MB / 1~2 分钟，因此采用
# 「创建任务 → 轮询进度 → 下载文件」三段式：避免 HTTP 长连接被浏览器或
# Tailscale 反代超时，重活放进线程池，不占用 uvicorn 事件循环与采集写入连接。
import threading
import uuid
from dataclasses import dataclass as _dc, field as _df
from fastapi.responses import FileResponse as _FileResponse

from reporter import web_report_v2 as _web_report


class WebReportRequest(BaseModel):
    year: int = Field(..., ge=2000, le=2100, description="年，必填")
    month: int = Field(..., ge=1, le=12, description="月，必填")
    day: Optional[int] = Field(None, ge=1, le=31, description="日，可选；不填=整月")
    interval_minutes: int = Field(..., ge=1, le=120, description="数据时间间隔(分钟)，1~120")


@_dc
class _ReportJob:
    id: str
    owner: str
    status: str = "pending"          # pending | running | done | error
    progress: int = 0
    message: str = "排队中"
    filename: str = ""
    path: str = ""
    error: str = ""
    sheets: List[str] = _df(default_factory=list)
    rows: int = 0
    created_at: float = _df(default_factory=time.time)
    finished_at: float = 0.0


_REPORT_JOBS: Dict[str, _ReportJob] = {}
_REPORT_JOBS_LOCK = threading.Lock()
_REPORT_FUTURES = set()
_REPORT_JOB_TTL = 7200              # 任务完成后保留 2 小时
_REPORT_JOB_MAX_KEEP = 20           # 最多保留 20 个已完成任务


def _prune_report_jobs_locked():
    """清理过期任务及生成的 xlsx（调用方须已持有锁）。"""
    now = time.time()
    finished = [j for j in _REPORT_JOBS.values() if j.finished_at]
    if len(finished) > _REPORT_JOB_MAX_KEEP:
        victims = sorted(finished, key=lambda j: j.finished_at)[:len(finished) - _REPORT_JOB_MAX_KEEP]
    else:
        victims = [j for j in finished if now - j.finished_at > _REPORT_JOB_TTL]
    for job in victims:
        if job.path and os.path.isfile(job.path):
            try:
                os.remove(job.path)
            except OSError:
                pass
        _REPORT_JOBS.pop(job.id, None)


def _report_progress(job_id: str, pct: int, msg: str):
    with _REPORT_JOBS_LOCK:
        job = _REPORT_JOBS.get(job_id)
        if job:
            job.progress = pct
            job.message = msg


def _run_report_job(job_id: str, req: dict):
    """在线程池中执行：同步阻塞的 SQLite 查询 + openpyxl 流式写。"""
    with _REPORT_JOBS_LOCK:
        job = _REPORT_JOBS.get(job_id)
        if job:
            job.status = "running"
            job.message = "开始生成"
    try:
        path = _web_report.generate(
            year=req["year"], month=req["month"], day=req.get("day"),
            interval_minutes=req["interval_minutes"],
            db_path=_web_report.DEFAULT_DB,
            outdir=_web_report.DEFAULT_OUTDIR,
            on_progress=lambda pct, msg: _report_progress(job_id, pct, msg),
        )
        with _REPORT_JOBS_LOCK:
            job = _REPORT_JOBS.get(job_id)
            if job:
                job.status = "done"
                job.progress = 100
                job.message = "生成完成"
                job.path = str(path)
                job.filename = path.name
                job.finished_at = time.time()
    except Exception as exc:
        logger.error("web_report_failed", job_id=job_id, error=str(exc))
        with _REPORT_JOBS_LOCK:
            job = _REPORT_JOBS.get(job_id)
            if job:
                job.status = "error"
                job.error = str(exc)
                job.message = "生成失败"
                job.finished_at = time.time()


@app.post("/api/v1/reports", tags=["报表导出"])
async def create_web_report(req: WebReportRequest,
                            user: Dict[str, Any] = Depends(get_current_user)):
    """创建报表生成任务，返回 job_id；同一时间只允许一个任务在跑。"""
    try:
        params = _web_report.resolve_params(req.year, req.month, req.day, req.interval_minutes)
        specs = _web_report.build_sheet_specs()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    total_cols = sum(len(s.columns) for s in specs)
    cells = params.rows * total_cols
    if cells > _web_report.MAX_CELLS:
        raise HTTPException(
            status_code=400,
            detail=f"导出量过大（约 {cells // 10000} 万单元格），请增大时间间隔或改为按日导出",
        )

    with _REPORT_JOBS_LOCK:
        _prune_report_jobs_locked()
        if any(j.status in ("pending", "running") for j in _REPORT_JOBS.values()):
            raise HTTPException(status_code=409, detail="已有报表任务正在生成，请等它完成后再试")
        job_id = uuid.uuid4().hex[:16]
        _REPORT_JOBS[job_id] = _ReportJob(
            id=job_id, owner=user["username"],
            sheets=[s.name for s in specs], rows=params.rows,
        )

    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, _run_report_job, job_id, req.model_dump())
    _REPORT_FUTURES.add(future)
    future.add_done_callback(_REPORT_FUTURES.discard)

    return {
        "job_id": job_id, "status": "pending",
        "label": params.label, "interval_minutes": req.interval_minutes,
        "rows": params.rows, "columns": total_cols, "cells": cells,
        "sheets": [s.name for s in specs],
        "start": params.start.strftime("%Y-%m-%d %H:%M:%S"),
        "end": params.end.strftime("%Y-%m-%d %H:%M:%S"),
    }


@app.get("/api/v1/reports/{job_id}", tags=["报表导出"])
async def get_web_report_status(job_id: str,
                                user: Dict[str, Any] = Depends(get_current_user)):
    """轮询任务进度：pending / running / done / error。"""
    with _REPORT_JOBS_LOCK:
        job = _REPORT_JOBS.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在或已过期，请重新生成")
        if job.owner != user["username"]:
            raise HTTPException(status_code=403, detail="无权查看该任务")
        return {
            "job_id": job.id, "status": job.status, "progress": job.progress,
            "message": job.message, "filename": job.filename,
            "error": job.error, "sheets": job.sheets, "rows": job.rows,
        }


@app.get("/api/v1/reports/{job_id}/download", tags=["报表导出"])
async def download_web_report(job_id: str,
                              user: Dict[str, Any] = Depends(get_current_user)):
    """下载已生成的 xlsx；校验登录态与任务归属。"""
    with _REPORT_JOBS_LOCK:
        job = _REPORT_JOBS.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="任务不存在或已过期，请重新生成")
        if job.owner != user["username"]:
            raise HTTPException(status_code=403, detail="无权下载该报表")
        if job.status != "done" or not job.path:
            raise HTTPException(status_code=409, detail="报表尚未生成完成")
        path, filename = job.path, job.filename

    if not os.path.isfile(path):
        raise HTTPException(status_code=410, detail="报表文件已被清理，请重新生成")
    return _FileResponse(
        path, filename=filename,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ==================== V1.7：点位清单 Web 同步（零中断软重载）====================
def _node_sync_service():
    """延迟导入同步服务层，避免启动期额外依赖影响采集。"""
    bridge_root = Path(__file__).resolve().parents[2]
    scripts_dir = str(bridge_root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import web_node_sync as svc
    return svc


class NodeSyncApplyRequest(BaseModel):
    preview_id: str = Field(..., description="preview 返回的 preview_id")
    confirm_large_drop: bool = Field(False, description="勾选「我确认大幅删减点位」")
    project_name: str = Field("", description="整包替换时必填的新项目名")
    confirm: bool = Field(False, description="整包替换的二次确认")


class NodeSyncRegisterKindsRequest(BaseModel):
    kind_labels: Dict[str, str] = Field(..., description="未登记仪表前缀 -> 用户填写的中文名，如 {'YL': '运行信号'}")


class NodeSyncRollbackRequest(BaseModel):
    backup_name: Optional[str] = Field(None, description="留空 = 回滚到最近一次备份")


def _soft_reload() -> Dict[str, Any]:
    """清白名单 / 缓存 / 订阅集合，不重启服务、不中断采集。"""
    try:
        if opcua_client is None:
            return {"skipped": "采集客户端未就绪；nodes.py 已落盘，下次重启自动生效"}
        return opcua_client.reload_allowed_nodes()
    except Exception as e:
        logger.error("node_sync_soft_reload_failed", error=str(e))
        return {"error": str(e),
                "hint": "nodes.py 已正确落盘，可用回滚接口或重启服务恢复"}


@app.post("/api/v1/nodes/sync/preview", tags=["点位同步"])
async def node_sync_preview(
    file: UploadFile = File(...),
    mode: str = Form("incremental"),
    user: Dict[str, Any] = Depends(require_admin),
):
    """上传点位清单 → 结构化 diff + 诊断 + 一次性 preview_id。不写任何生产文件。"""
    svc = _node_sync_service()
    data = await file.read()
    if len(data) > svc.MAX_UPLOAD:
        raise HTTPException(413, "文件超过 5 MB 上限")
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, lambda: svc.create_preview(
                data, file.filename or "upload.xlsx",
                user.get("username", "unknown"), mode))
    except svc.SyncError as e:
        raise HTTPException(e.status_code, e.message)


@app.post("/api/v1/nodes/sync/apply", tags=["点位同步"])
async def node_sync_apply(req: NodeSyncApplyRequest,
                          user: Dict[str, Any] = Depends(require_admin)):
    """确认应用：备份 → 原子写 → 写后校验 → 零中断软重载。"""
    svc = _node_sync_service()
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None, lambda: svc.apply_preview(
                req.preview_id, user.get("username", "unknown"),
                confirm_large_drop=req.confirm_large_drop,
                project_name=req.project_name, confirm=req.confirm))
    except svc.SyncError as e:
        raise HTTPException(e.status_code, e.message)
    if result.get("reload_required"):
        result["reload"] = _soft_reload()
    return result


@app.post("/api/v1/nodes/sync/register-kinds", tags=["点位同步"])
async def node_sync_register_kinds(req: NodeSyncRegisterKindsRequest,
                                   user: Dict[str, Any] = Depends(require_admin)):
    """登记预览中发现的未登记仪表前缀中文名，写回命名规则并即时生效。"""
    svc = _node_sync_service()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, lambda: svc.register_kinds(
                req.kind_labels, user.get("username", "unknown")))
    except svc.SyncError as e:
        raise HTTPException(e.status_code, e.message)


@app.post("/api/v1/nodes/sync/rollback", tags=["点位同步"])
async def node_sync_rollback(req: NodeSyncRollbackRequest,
                             user: Dict[str, Any] = Depends(require_admin)):
    """恢复备份（默认最近一次）+ 软重载。"""
    svc = _node_sync_service()
    try:
        result = svc.rollback(user.get("username", "unknown"), req.backup_name)
    except svc.SyncError as e:
        raise HTTPException(e.status_code, e.message)
    result["reload"] = _soft_reload()
    return result


@app.get("/api/v1/nodes/sync/status", tags=["点位同步"])
async def node_sync_status(user: Dict[str, Any] = Depends(require_admin)):
    """最近备份列表，供回滚选择与排障。"""
    svc = _node_sync_service()
    return {"backups": svc.list_backups()[:10]}


# ==================== 电机预测性维护：测点同步 + 健康报告 ====================
def _motor_service():
    """延迟导入服务层；与点位同步同构，不增加启动期依赖。"""
    bridge_root = Path(__file__).resolve().parents[2]
    scripts_dir = str(bridge_root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import motor_health_service as svc
    return svc


class MotorApplyRequest(BaseModel):
    preview_id: str = Field(..., description="preview 返回的 preview_id")
    confirm_large_drop: bool = Field(False, description="勾选「我确认删除多台电机」")


# 报告生成任务（复用报表 job 模式：线程池执行 + 轮询 + 归属校验）
@_dc
class _MotorReportJob:
    id: str
    owner: str
    status: str = "pending"          # pending | running | done | error
    message: str = "排队中"
    filename: str = ""
    path: str = ""
    error: str = ""
    created_at: float = _df(default_factory=time.time)


_MOTOR_JOBS: Dict[str, _MotorReportJob] = {}
_MOTOR_JOBS_LOCK = threading.Lock()
_MOTOR_FUTURES = set()


def _run_motor_report_job(job_id: str, username: str):
    svc = _motor_service()
    with _MOTOR_JOBS_LOCK:
        job = _MOTOR_JOBS.get(job_id)
        if job is None:
            return
        job.status = "running"
        job.message = "正在扫描历史数据并生成健康报告..."
    try:
        result = svc.generate_report(username)
        with _MOTOR_JOBS_LOCK:
            job.status = "done"
            job.filename = result["filename"]
            job.path = result["path"]
            job.message = result["message"]
    except Exception as exc:
        logger.error("motor_report_failed", error=str(exc))
        with _MOTOR_JOBS_LOCK:
            job.status = "error"
            job.error = str(exc)
            job.message = "生成失败：" + str(exc)


@app.get("/api/v1/motor/status", tags=["电机维护"])
async def motor_status(user: Dict[str, Any] = Depends(get_current_user)):
    """当前电机清单（测点/铭牌）与配置备份列表。"""
    return _motor_service().current_status()


@app.post("/api/v1/motor/points/preview", tags=["电机维护"])
async def motor_points_preview(
    file: UploadFile = File(...),
    user: Dict[str, Any] = Depends(require_admin),
):
    """上传电机测点表 -> 结构化 diff 预览。不写生产 motors.json。"""
    svc = _motor_service()
    data = await file.read()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, lambda: svc.create_preview(data, file.filename or "upload.xlsx",
                                             user.get("username", "unknown")))
    except svc.MotorServiceError as e:
        raise HTTPException(e.status_code, e.message)


@app.post("/api/v1/motor/points/apply", tags=["电机维护"])
async def motor_points_apply(req: MotorApplyRequest,
                             user: Dict[str, Any] = Depends(require_admin)):
    """确认应用：备份 -> 原子写 motors.json -> 写后校验 -> 审计。"""
    svc = _motor_service()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, lambda: svc.apply_preview(
                req.preview_id, user.get("username", "unknown"),
                confirm_large_drop=req.confirm_large_drop))
    except svc.MotorServiceError as e:
        raise HTTPException(e.status_code, e.message)


@app.post("/api/v1/motor/health/report", tags=["电机维护"])
async def motor_health_generate(user: Dict[str, Any] = Depends(require_admin)):
    """创建健康报告生成任务（后台线程），返回 job_id。"""
    with _MOTOR_JOBS_LOCK:
        if any(j.status in ("pending", "running") for j in _MOTOR_JOBS.values()):
            raise HTTPException(status_code=409, detail="已有报告任务正在生成，请稍候")
        job_id = uuid.uuid4().hex[:16]
        _MOTOR_JOBS[job_id] = _MotorReportJob(
            id=job_id, owner=user["username"])
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, _run_motor_report_job, job_id, user["username"])
    _MOTOR_FUTURES.add(future)
    future.add_done_callback(_MOTOR_FUTURES.discard)
    return {"job_id": job_id, "status": "pending", "message": "报告任务已提交"}


@app.get("/api/v1/motor/health/report/{job_id}", tags=["电机维护"])
async def motor_health_report_status(job_id: str,
                                     user: Dict[str, Any] = Depends(get_current_user)):
    """轮询报告生成进度。"""
    with _MOTOR_JOBS_LOCK:
        job = _MOTOR_JOBS.get(job_id)
        if job is None:
            raise HTTPException(404, "任务不存在或已过期")
        if job.owner != user["username"]:
            raise HTTPException(403, "无权查看该任务")
        return {"job_id": job.id, "status": job.status, "message": job.message,
                "filename": job.filename, "error": job.error}


@app.get("/api/v1/motor/health/reports", tags=["电机维护"])
async def motor_health_reports(user: Dict[str, Any] = Depends(get_current_user)):
    """已生成的健康报告列表（倒序）。"""
    return {"reports": _motor_service().list_reports()}


@app.get("/api/v1/motor/health/reports/{filename}/view", tags=["电机维护"])
async def motor_health_report_view(filename: str,
                                   user: Dict[str, Any] = Depends(get_current_user_report_view)):
    """在线打开健康报告（HTML，不缓存）。"""
    svc = _motor_service()
    try:
        path = svc.resolve_report(filename)
    except svc.MotorServiceError as e:
        raise HTTPException(e.status_code, e.message)
    return _FileResponse(path, media_type="text/html; charset=utf-8",
                         headers={"Cache-Control": "no-store"})


@app.get("/api/v1/motor/health/reports/{filename}/download", tags=["电机维护"])
async def motor_health_report_download(filename: str,
                                       user: Dict[str, Any] = Depends(get_current_user)):
    """远程下载健康报告到用户电脑。"""
    svc = _motor_service()
    try:
        path = svc.resolve_report(filename)
    except svc.MotorServiceError as e:
        raise HTTPException(e.status_code, e.message)
    return _FileResponse(path, filename=filename,
                         media_type="text/html; charset=utf-8")


# ==================== 基线管理（仅管理员；2026-12-04 新增） ====================

@app.get("/api/v1/motor/baseline", tags=["电机维护"],
         summary="基线现状（每台电机一条，仅管理员）")
async def motor_baseline_status(user: Dict[str, Any] = Depends(require_admin)):
    return _motor_service().baseline_status()


@app.post("/api/v1/motor/baseline/{motor_id}/{code}/reset", tags=["电机维护"],
          summary="单台单测点重置基线（设基线起点=今天从零累积，旧基线可撤销，仅管理员）")
async def motor_baseline_reset(motor_id: str, code: str,
                               user: Dict[str, Any] = Depends(require_admin)):
    svc = _motor_service()
    try:
        return await asyncio.to_thread(svc.baseline_reset_one, motor_id, code,
                                       user["username"])
    except svc.MotorServiceError as e:
        raise HTTPException(e.status_code, e.message)


@app.post("/api/v1/motor/baseline/{motor_id}/{code}/undo", tags=["电机维护"],
          summary="撤销该测点上一次基线操作（历史栈弹栈，栈空兜底恢复装机基线，仅管理员）")
async def motor_baseline_undo(motor_id: str, code: str,
                              user: Dict[str, Any] = Depends(require_admin)):
    svc = _motor_service()
    try:
        return await asyncio.to_thread(svc.baseline_undo_one, motor_id, code,
                                       user["username"])
    except svc.MotorServiceError as e:
        raise HTTPException(e.status_code, e.message)


# 启动说明
if __name__ == "__main__":
    import uvicorn
    
    logger.info("starting_opcua_bridge")
    uvicorn.run(
        "src.api.main_v1_8:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=settings.DEBUG,
        log_level="info"
    )
