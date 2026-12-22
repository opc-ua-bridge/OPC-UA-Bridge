# opcua_api_bridge · 工厂数字化平台主目录

## 关于作者

> **老张说自动化** —— 聚焦工厂自动化转型与数字化平台落地。
> 抖音：老张说自动化（624657534） · 微信公众号：老张说自动化（QWERDF_2009） · 个人微信：老张说自动化（QWERDF2009）
> 欢迎交流自动化与数字化相关问题。

---

轻量级 **OPC UA → REST API** 桥接器 + 本地历史底座，让任何 HTTP 客户端都能安全地读取工业设备数据。**只采集、不回写**——对 PLC/DCS 绝不执行任何写操作。

> 📌 项目总览见上一级 [README.md](../README.md)；**换厂/换电脑完整待办**见 [docs/换厂同步项目代办.md](docs/换厂同步项目代办.md)。

## 架构总览

```
[OPC UA Server]
      │  opc.tcp://（单向订阅，500ms）
      ▼
[OPCUABridge 服务]  ── /health /metrics /dashboard
      │  采集 client_v1_7.py → 内存缓存 → SQLite（WAL 分表）
      │  REST API main_v1_8.py（JWT+TOTP）
      ▼
[看板 / 报表 / 电机健康 / 任意 HTTP 客户端]
```

- 生产部署：Windows **NSSM 单服务 `OPCUABridge`**（`install_service_v1_8.ps1`）；Docker 仅实验性验证，勿用于生产
- 实时读走内存缓存，**绝不新开第二个 OPC 会话**；历史读走本地 SQLite

## 快速启动

### 方式一：本地开发 / 验证

```bash
# 1. 安装依赖（Python 3.13.x，禁用 3.14）
pip install -r requirements.txt

# 2. 复制并编辑配置
cp .env.example .env
# 修改 OPCUA_ENDPOINT；同构厂 OPCUA_SECURITY_* 留空即可；
# SECRET_KEY 必须换随机值（默认密钥会启动即拒绝）

# 3. 启动
python -m uvicorn src.api.main_v1_8:app --host 0.0.0.0 --port 8000
```

浏览器打开 http://127.0.0.1:8000/dashboard 进入看板；局域网其它设备用 http://<本机局域网IP>:8000/dashboard；http://127.0.0.1:8000/docs 查看交互式 API 文档。
> **首次登录**：users 表为空时自动建 admin（出厂密码 000000）→ 首登强制改密 + 绑定动态口令 TOTP。改密+TOTP 完成前不要配对外远程访问。
> `src.api.main:app` 是稳定别名，等同于 `src.api.main_v1_8:app`；生产 NSSM 显式指定 `main_v1_8:app`。

### 方式二：Windows 生产部署（推荐）

管理员 PowerShell，**必须传 `-PythonExe`**（默认路径在新机必失败）：

```powershell
powershell -ExecutionPolicy Bypass -File .\install_service_v1_8.ps1 -PythonExe "<你的venv>\Scripts\python.exe"
```

脚本幂等注册 / 更新 **`OPCUABridge` 单服务**（没有第二个服务），显式使用 `src.api.main_v1_8:app` + `0.0.0.0:8000`。已有服务只更新参数，不删除重建。
仓库根的 `启动桥接器.bat` / `停止桥接器.bat` 是等价 `net start/stop OPCUABridge` 的便捷启停。

### 方式三：Docker Compose（实验性，不替代 NSSM）

```bash
SECRET_KEY=... DASHBOARD_PASSWORD=... docker compose up -d --build
docker compose logs -f opcua-bridge
```

## 零搭建三项

1. **SQLite 不用装**：Python 内置，首次启动自动建 `data/history.db` + `data/users.db`；WAL、按节点分表、365 天滚动清理（每天 03:30）全自动
2. **采集客户端不用装**：`src/opcua_client/client_v1_7.py` 随代码由服务进程自动拉起；Session 满永不自杀、分级退避自愈
3. **NSSM 不用下**：`tools/nssm.exe` 仓库自带（Public Domain，64 位）

⚠️ **断连期间数据无法事后补**：采集只订阅实时、不做历史回读，断链时段 SQLite 就是空白；CSV 导出的空白行即断链区间。

## 主要 API

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/health` | 健康检查（只看 `push_age` ≤2s；免鉴权） |
| GET | `/metrics` | Prometheus 指标（需 Bearer 令牌） |
| GET | `/api/v1/nodes` | 浏览节点树 |
| GET | `/api/v1/nodes/{node_id}/value` | 读取当前值 |
| POST | `/api/v1/nodes/batch-read` | 批量读取（看板轮询用） |
| GET | `/api/v1/nodes/{node_id}/history` | 历史数据（本地 SQLite） |
| POST | `/api/v1/reports` | 报表导出异步任务（job_id 轮询） |

### 读取示例

```bash
curl http://localhost:8000/api/v1/nodes/ns=2;s=Temperature/value

curl -X POST http://localhost:8000/api/v1/nodes/batch-read \
  -H "Content-Type: application/json" \
  -d '["ns=2;s=Temperature", "ns=2;s=Pressure"]'
```

响应格式：

```json
{
  "node_id": "ns=2;s=Temperature",
  "value": 25.6,
  "timestamp": "2026-03-26T14:00:00Z",
  "quality": "Good",
  "data_type": "Double"
}
```

## 目录结构

```
opcua_api_bridge/
├── src/
│   ├── api/
│   │   ├── main.py          # 稳定入口别名 → main_v1_8.py（勿用于生产启动）
│   │   └── main_v1_8.py     # 当前活跃 FastAPI 应用、48 路由
│   ├── opcua_client/
│   │   └── client_v1_7.py   # 现役采集客户端（旧版 client.py 仅历史留档）
│   ├── storage/             # SQLite 历史库（分表/WAL/保留清理/表名白名单）
│   ├── auth/users.py        # 账号库、密码哈希(scrypt)、TOTP、首登强制改密
│   ├── monitoring/          # health.py / metrics.py
│   └── config/settings.py   # 配置（pydantic-settings，新增 .env 键必须在此声明）
├── reporter/web_report_v2.py  # xlsx 报表引擎（异步任务、公式注入防护）
├── scripts/                 # 导入/基线固化/周报/巡检/账号应急 user_admin.py/.env 加解密 env_crypto.py
├── config/                  # 点位清单.xlsx / 电机测点表.xlsx / naming_rules.json / motors.json
├── tools/nssm.exe           # NSSM（仓库自带）
├── docs/                    # 换厂/换机完整待办
├── install_service_v1_8.ps1 # NSSM 幂等注册脚本
├── requirements.txt         # 依赖按实际 import 核对，照单安装
└── .env.example             # 配置模板（每项有注释）
```

> `motor_baseline_tool.py`、`sync_nodes.py` 为仓库留档的禁用旧工具（勿用）；`tests/` 目录已清理，无有效用例。

## 安全说明

- **只读**：桥接器不对 OPC UA 服务器执行任何写操作
- **网络分层**：平台机部署在 **L3.5 层（工业 DMZ）**，经防火墙单向放行 OPC 端口，勿直插控制网；频繁闪断先关网卡 EEE/绿色节能
- **JWT**：`SECRET_KEY` 用默认值会**启动即拒绝**（fail-fast）；登录有效期由 `ACCESS_TOKEN_EXPIRE_MINUTES` 控制（模板 480 分钟）
- **TLS**：远程访问走 Tailscale Serve（HTTPS），不开公网端口
- **应急账号**：`python scripts/user_admin.py list|reset|add|del|disable|enable|untotp` 直接改 `data/users.db`，立即生效
- **公共电脑/车间大屏机**：不要让浏览器保存看板密码（否则谁都能点登录进去）——投屏用无痕窗口或改用未保存凭据的账号；**绑定 TOTP 的账号不受浏览器回填影响**（动态码每次手输）

## 常见问题

**Q: 连接 OPC UA 服务器失败？**
- 确认 `OPCUA_ENDPOINT` 格式：`opc.tcp://ip:port`；如需认证填 `OPCUA_USERNAME` / `OPCUA_PASSWORD`
- 用 UaExpert 或开源客户端独立测试区分"服务器/网络问题"与"本平台配置问题"
- 平台侧只看 `/health` 的 `opcua_connected` + `push_age_seconds ≤2s`

**Q: 历史数据查不到 / CSV 里有空白行？**
- 新测点必须先进点位清单并完成一次看板「点位同步」，SQLite 才有历史表
- 断连时段数据**无法事后补**（只订阅实时、无历史回读），空白行即断链区间
