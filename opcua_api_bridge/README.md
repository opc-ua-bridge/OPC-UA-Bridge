# OPC UA REST API Bridge

轻量级 **OPC UA → REST API** 桥接器，让任何 HTTP 客户端（包括 WorkBuddy）都能安全地读取工业设备数据。

## 架构总览

```
[OPC UA Server]
      │  opc.tcp://
      ▼
[opcua-bridge]  ──── /health /metrics
      │  REST / JSON
      ▼
[WorkBuddy 分析 / 其他客户端]

看板: /dashboard （V4）
生产部署: Windows NSSM（install_service.ps1）；Docker 仅作实验性验证。
```

## 快速启动

### 方式一：本地开发 / 验证

```bash
# 1. 安装依赖（Python 3.13.x，禁用 3.14）
pip install -r requirements.txt

# 2. 复制并编辑配置
cp .env.example .env
# 修改 OPCUA_ENDPOINT；同构厂 OPCUA_SECURITY_* 留空即可

# 3. 启动（监听所有网卡，局域网可直接访问）
python -m uvicorn src.api.main_v1_7:app --host 0.0.0.0 --port 8000 --reload
```

浏览器打开 http://127.0.0.1:8000/dashboard 进入看板；
局域网内其它设备用 http://<本机局域网IP>:8000/dashboard（如 http://<IP>:8000/dashboard）；
http://127.0.0.1:8000/docs 查看交互式 API 文档。
> 本机局域网 IP 可用 `ipconfig` 查「IPv4 地址」；确保对应网卡为「已连接」状态，防火墙放行 TCP 8000。
`src.api.main:app` 是稳定别名，等同于 `src.api.main_v1_7:app`，供历史文档/测试兼容。

### 方式二：Windows 生产部署（推荐）

以管理员身份运行：

```powershell
powershell -ExecutionPolicy Bypass -File .\install_service.ps1
```

脚本会幂等注册 / 更新 `OPCUABridge` 与 `OPCUAScheduler`，并显式使用
`src.api.main_v1_7:app` + `0.0.0.0:8000`（监听所有网卡，局域网可直接访问）。已有服务只更新参数，不删除重建。
如需改回仅本机访问，把安装脚本与 NSSM 参数中的 `--host 0.0.0.0` 改回 `--host 127.0.0.1` 并重启服务。

### 方式三：Docker Compose（实验性，不替代 NSSM）

```bash
SECRET_KEY=... DASHBOARD_PASSWORD=... docker compose up -d --build
docker compose logs -f opcua-bridge
```

| 服务 | 地址 |
|------|------|
| API（本机） | http://127.0.0.1:8000 |
| API（局域网） | http://<本机局域网IP>:8000 |
| API 文档 | http://127.0.0.1:8000/docs |
| 看板（本机） | http://127.0.0.1:8000/dashboard |
| 看板（局域网） | http://<本机局域网IP>:8000/dashboard |

## 主要 API

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/health` | 健康检查 |
| GET | `/metrics` | Prometheus 指标 |
| GET | `/api/v1/nodes` | 浏览节点树 |
| GET | `/api/v1/nodes/{node_id}/value` | 读取当前值 |
| POST | `/api/v1/nodes/batch-read` | 批量读取 |
| GET | `/api/v1/nodes/{node_id}/history` | 读取历史数据 |

### 读取示例

```bash
# 读取单个节点
curl http://localhost:8000/api/v1/nodes/ns=2;s=Temperature/value

# 批量读取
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

## 运行测试

```bash
# 安装测试依赖
pip install pytest pytest-asyncio httpx

# 运行全部测试
pytest

# 带覆盖率
pip install pytest-cov
pytest --cov=src --cov-report=term-missing
```

## 目录结构

```
opcua_api_bridge/
├── src/
│   ├── api/
│   │   ├── main.py          # 稳定入口别名 → main_v1_7.py
│   │   └── main_v1_7.py     # 当前活跃 FastAPI 应用、路由
│   ├── opcua_client/
│   │   └── client.py        # OPC UA 异步客户端
│   ├── monitoring/
│   │   ├── health.py        # 健康检查
│   │   └── metrics.py       # Prometheus 指标
│   └── config/
│       └── settings.py      # 配置（pydantic-settings）
├── tests/
│   ├── test_health.py
│   ├── test_opcua_client.py
│   └── test_api.py
├── install_service.ps1      # NSSM 幂等注册脚本
├── config/
│   ├── 点位清单.xlsx        # 点位唯一来源
│   ├── 点位清单_空白模板.xlsx
│   ├── naming_rules.json    # 仪表前缀 / 故障语义 / ns
│   └── motors.json          # 电机清单 + 铭牌参数（可任意增减）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── .env.example
```

## 安全说明

- **只读**：桥接器不对 OPC UA 服务器执行任何写操作
- **网络隔离**：建议将桥接器部署在 OPC UA 网络与办公网之间的 DMZ
- **JWT**：生产环境请配置有效的 `SECRET_KEY`
- **TLS**：生产环境建议在 nginx/traefik 前置层配置 HTTPS

## 常见问题

**Q: 连接 OPC UA 服务器失败？**
- 检查防火墙是否开放 4840 端口（TCP）
- 确认 `OPCUA_ENDPOINT` 格式：`opc.tcp://ip:port`
- 如服务器需要认证，填写 `OPCUA_USERNAME` / `OPCUA_PASSWORD`

**Q: 历史数据接口返回空？**
- 需要服务器支持 OPC UA Historical Access（HA）
- 在 `src/opcua_client/client.py` 的 `read_history` 方法中按服务器类型实现具体调用

**Q: Docker 容器无法访问宿主机上的 OPC UA 服务器？**
- 将 `OPCUA_ENDPOINT` 中的 `localhost` 改为 `host.docker.internal`（Windows/Mac）
- 或使用宿主机实际 IP 地址
