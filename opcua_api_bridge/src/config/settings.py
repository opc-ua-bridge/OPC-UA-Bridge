"""
应用配置管理
Author: WorkBuddy SRE
Version: 1.0.0
"""

import os
from typing import List
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    """应用配置"""
    
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False
    )
    
    # 应用配置
    APP_NAME: str = "opcua-api-bridge"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False
    
    # 服务器配置
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    WORKERS: int = 4
    
    # OPC UA 配置
    OPCUA_ENDPOINT: str = Field(default="opc.tcp://localhost:4840", description="OPC UA 服务器端点")
    OPCUA_USERNAME: str | None = None
    OPCUA_PASSWORD: str | None = None
    # 同构厂保持留空 = None/NoSecurity。目标厂要求安全策略时再填，
    # 并配套填写证书 / 私钥路径；历史版本把这些字段写死但从未生效（P2-18）。
    OPCUA_SECURITY_POLICY: str | None = None
    OPCUA_SECURITY_MODE: str | None = None
    OPCUA_CERT_PATH: str | None = None
    OPCUA_KEY_PATH: str | None = None
    OPCUA_RECONNECT_DELAY: int = 5  # 秒
    OPCUA_MAX_RECONNECT_ATTEMPTS: int = 3
    
    # 安全配置
    SECRET_KEY: str = Field(
        default="your-secret-key-here-change-in-production",
        description="JWT 密钥"
    )
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30

    # 看板登录凭据（2026-10-15 新增）
    # 原实现把默认密码硬编码在 main_v1_5.py 里，且用 os.environ.get 读取 —— 而 .env 由
    # pydantic-settings 加载、不会写入 os.environ，导致配置根本落不到代码上。现统一走 settings。
    # 这三个只在「data/users.db 的 users 表为空」时用于建出第一个管理员，之后彻底失效。
    # 即：密码不再走 .env，而是存在 users.db 里的 scrypt 哈希。
    # 好处：不存在"两套凭据并存"的缝隙；users.db 被误删时重启还能自动重建、不把自己锁在门外。
    DASHBOARD_USERNAME: str = Field(default="admin", description="首次引导用的管理员账号")
    DASHBOARD_PASSWORD: str = Field(default="", description="首次引导用的管理员密码，建号后失效")
    DASHBOARD_TOTP_SECRET: str = Field(default="", description="首次引导时一并写入的 TOTP 密钥，之后按用户单独存")

    # 报表调度器（reporter）调桥接器 API 用的账号密码。
    # 代码里不得出现任何密码字面量，一律从这里读（即 .env）。
    # 留空 = 跳过预热订阅：桥接器启动时已自行订阅全部节点，预热本就是冗余步骤。
    REPORTER_BRIDGE_USER: str = Field(default="", description="报表服务调 API 的账号，留空则跳过预热")
    REPORTER_BRIDGE_PASSWORD: str = Field(default="", description="报表服务调 API 的密码，留空则跳过预热")

    # 登录防爆破：同一账号连续失败达到阈值后锁定
    LOGIN_MAX_FAILS: int = Field(default=5, description="连续失败次数上限")
    LOGIN_LOCK_SECONDS: int = Field(default=300, description="锁定时长（秒）")

    # 历史数据保留天数：滚动 365 天窗口，每天 03:30 删除超出窗口的旧数据
    # （2026-12-04 用户确认口径：从有数据那天算起保留 365 天，超过就删最早的；
    #   数据不满窗口时删除量为 0。此前 cleanup() 是死代码，从未被调用。）
    HISTORY_RETENTION_DAYS: int = Field(default=365, description="历史数据保留天数，每日 03:30 清理超出窗口的旧数据")
    
    # CORS 配置
    ALLOWED_ORIGINS: List[str] = ["http://localhost:8080", "http://127.0.0.1:8080"]
    
    # 数据库配置
    DATABASE_URL: str = "sqlite:///./opcua_bridge.db"
    
    # Redis 配置
    REDIS_URL: str = Field(default="redis://localhost:6379", description="Redis 连接URL")
    REDIS_CACHE_TTL: int = 300  # 秒
    
    # 监控配置
    PROMETHEUS_ENABLED: bool = True
    LOG_LEVEL: str = "INFO"
    
    # API 配置
    API_V1_PREFIX: str = "/api/v1"
    DEFAULT_PAGE_SIZE: int = 100
    MAX_PAGE_SIZE: int = 1000
    
    # 性能配置
    REQUEST_TIMEOUT: int = 30  # 秒
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_PER_MINUTE: int = 60
    
    # 历史查询护栏（P1-1 配套，2026-12-03）：
    # 上限依据「浏览器接得住」而非「SQLite 查得动」——JSON 每点约 55 字节，
    # 100 万点 ≈ 55MB 响应，parse 1~2 秒；调参改 .env，重启服务生效。
    # interval=0（原始查询）按 span/10 秒/条 估算行数，复用 QUERY_MAX_TOTAL_POINTS。
    QUERY_MAX_BUCKETS_PER_SERIES: int = Field(default=300_000, description="单序列桶数上限（放行 30天×10秒=25.9万 的最大合理组合）")
    QUERY_MAX_TOTAL_POINTS: int = Field(default=1_000_000, description="单次查询总点数/行数上限（采样=桶数×点位数；原始查询=精确 COUNT 实际行数）")
    
    # Grafana 配置（docker-compose 用）
    GRAFANA_PASSWORD: str = "admin"

    # 企业微信群机器人 Webhook key（周度仪表故障报告推送用）。
    # 推送脚本 scripts/wecom_webhook_push.py 自行读取 .env 的该变量；
    # 这里声明仅为让 pydantic-settings 加载 .env 时不因 extra_forbidden 报错（2026-12-05）。
    WECOM_WEBHOOK_KEY: str | None = None

    @property
    def is_production(self) -> bool:
        """是否生产环境"""
        return self.ENVIRONMENT.lower() == "production"
    
    @property
    def is_development(self) -> bool:
        """是否开发环境"""
        return self.ENVIRONMENT.lower() == "development"
    
    @property
    def is_testing(self) -> bool:
        """是否测试环境"""
        return self.ENVIRONMENT.lower() == "test"
    
    def get_redis_connection_kwargs(self):
        """获取 Redis 连接参数"""
        from urllib.parse import urlparse
        
        if not self.REDIS_URL:
            return {}
        
        parsed = urlparse(self.REDIS_URL)
        
        kwargs = {
            "host": parsed.hostname or "localhost",
            "port": parsed.port or 6379,
            "db": int(parsed.path.strip('/') or 0),
            "decode_responses": True
        }
        
        if parsed.password:
            kwargs["password"] = parsed.password
            
        if self.is_production:
            kwargs["socket_keepalive"] = True
            kwargs["retry_on_timeout"] = True
            
        return kwargs
    
    def get_database_connection_kwargs(self):
        """获取数据库连接参数"""
        kwargs = {}
        
        if self.is_production and "sqlite" not in self.DATABASE_URL.lower():
            kwargs.update({
                "pool_size": 20,
                "max_overflow": 30,
                "pool_recycle": 3600,
                "pool_pre_ping": True
            })
            
        return kwargs
    
    @staticmethod
    def _clean_security_value(value: str | None) -> str | None:
        """None / 空串 / off 都视为不启用安全策略。"""
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() in {"none", "no", "off", "false"}:
            return None
        return text

    def get_opcua_security_kwargs(self):
        """获取 OPC UA 安全参数（未配置时不注入安全策略）"""
        kwargs = {}

        if self.OPCUA_USERNAME and self.OPCUA_PASSWORD:
            kwargs.update({
                "username": self.OPCUA_USERNAME,
                "password": self.OPCUA_PASSWORD
            })

        policy = self._clean_security_value(self.OPCUA_SECURITY_POLICY)
        mode = self._clean_security_value(self.OPCUA_SECURITY_MODE)
        if policy:
            kwargs.update({
                "security_policy": policy,
                "security_mode": mode or "SignAndEncrypt",
            })
            if self.OPCUA_CERT_PATH:
                kwargs["cert_path"] = self.OPCUA_CERT_PATH
            if self.OPCUA_KEY_PATH:
                kwargs["key_path"] = self.OPCUA_KEY_PATH

        return kwargs

# 全局配置实例
settings = Settings()

# 环境变量映射（用于文档）
ENV_VAR_MAPPING = {
    "OPCUA_ENDPOINT": {
        "description": "OPC UA 服务器端点 URL",
        "default": "opc.tcp://localhost:4840",
        "example": "opc.tcp://192.168.1.100:4840"
    },
    "OPCUA_USERNAME": {
        "description": "OPC UA 认证用户名",
        "default": None,
        "required": False
    },
    "OPCUA_PASSWORD": {
        "description": "OPC UA 认证密码",
        "default": None,
        "required": False,
        "secret": True
    },
    "SECRET_KEY": {
        "description": "JWT 密钥",
        "required": True if not settings.is_development else False
    },
    "ENVIRONMENT": {
        "description": "运行环境",
        "options": ["development", "staging", "production"],
        "default": "development"
    }
}

def print_config_summary():
    """打印配置摘要（安全地）"""
    summary = {
        "app": {
            "name": settings.APP_NAME,
            "environment": settings.ENVIRONMENT,
            "debug": settings.DEBUG
        },
        "server": {
            "host": settings.HOST,
            "port": settings.PORT
        },
        "opcua": {
            "endpoint": settings.OPCUA_ENDPOINT,
            "has_auth": bool(settings.OPCUA_USERNAME and settings.OPCUA_PASSWORD)
        },
        "security": {
            "cors_origins": len(settings.ALLOWED_ORIGINS)
        },
        "monitoring": {
            "prometheus_enabled": settings.PROMETHEUS_ENABLED,
            "log_level": settings.LOG_LEVEL
        }
    }
    
    return summary