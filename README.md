# OPC-UA-Bridge · 工厂数字化平台

## 关于作者

> **老张说自动化** —— 聚焦工厂自动化转型与数字化平台落地。
> 抖音：老张说自动化（624657534） · 微信公众号：老张说自动化（QWERDF_2009） · 个人微信：老张说自动化（QWERDF2009）
> 欢迎交流自动化与数字化相关问题。

---

## 项目定位

架在「工业 OPC UA 服务器」与「Web 应用」之间的**单向数据桥 + 本地历史底座**：通过一条常驻订阅（500ms）采集全厂 OPC UA 节点，数据落进本地 SQLite，对外提供 Web 看板、REST API、CSV/Excel 导出与电机预测性维护报告。**只采集、不回写**——平台对 PLC/DCS 绝不写任何值。

- **四条链路完全解耦**：采集落库 / 实时看板读内存 / 历史查询+CSV / 报表读库——任一链路上层故障不影响其他链路
- **看板完全本地化**：图表库随仓库托管，无互联网环境也能用全部功能
- **安全基线**：JWT+TOTP 双因子、默认密钥拒绝启动、/metrics Bearer 鉴权、公式注入防护、上传 ZIP 魔数校验

## 核心模块

| 模块 | 文件 | 职责 |
|---|---|---|
| 采集客户端 | `src/opcua_client/client_v1_7.py` | 订阅采集、内存缓存、心跳补点、分级退避、Session 满永不自杀重连 |
| API 主应用 | `src/api/main_v1_8.py` | JWT/TOTP 鉴权、用户管理、实时/历史接口、报表任务、点位同步、电机维护 |
| 历史存储 | `src/storage/` | SQLite 按节点分表、WAL、365 天滚动清理、表名白名单（零搭建，首启自动建库） |
| 数字化看板 | `dashboard_v4.html` | 实时卡片、历史查询/CSV、故障统计、点位同步、电机面板、用户管理 |
| Web 报表 | `reporter/web_report_v2.py` | 异步 xlsx 导出（时间桶对齐、公式注入防护） |
| 电机健康 | `scripts/motor_*.py` | 测点表导入、每日基线自动固化、周度健康报告、应急账号管理 |

## 快速开始

```bash
# 1. 拿代码（公开仓库，无需 GitHub 账号）
git clone https://github.com/opc-ua-bridge/OPC-UA-Bridge.git
cd OPC-UA-Bridge/opcua_api_bridge

# 2. 装 Python 3.13.x（禁 3.14）+ 隔离 venv + 依赖
python -m venv <venv路径>
<venv路径>\Scripts\python.exe -m pip install -r requirements.txt

# 3. 填配置
copy .env.example .env    # 参考 .env.example 注释逐项填写，SECRET_KEY 必须换随机值

# 4. 注册开机自启服务（管理员 PowerShell）
powershell -ExecutionPolicy Bypass -File .\install_service_v1_8.ps1 -PythonExe "<你的venv>\Scripts\python.exe"

# 5. 验证：浏览器打开 http://localhost:8000/dashboard
#    首次登录用出厂密码 000000，系统自动弹出改密页 + 绑定动态口令
```

**零搭建说明**：SQLite 数据库与采集客户端均无需安装配置——数据库是 Python 内置、首次启动自动建库；采集客户端随代码由服务进程自动拉起。

## 现场部署与迁移

- 换厂 / 换电脑的完整清单：[`opcua_api_bridge/docs/换厂同步项目代办.md`](opcua_api_bridge/docs/换厂同步项目代办.md)（场景判定 + P0/P1 全量清单 + 换机清单 + 验收标准）
- `.env` 字段含义：`.env.example` 每项有注释；OPC 连接与凭据填写规范同目录 docs
- **安全提醒**：平台机建议部署在 L3.5 层（工业 DMZ），经防火墙单向放行 OPC 端口连服务器，勿直插控制网；远程访问走 Tailscale，不开公网端口

## 目录结构

```
opcua_api_bridge/
├── src/            # 后端源码（api/opcua_client/storage/auth/config/monitoring）
├── reporter/       # Excel 报表引擎
├── scripts/        # 运维与工具脚本（导入/固化/周报/巡检/应急账号/加解密）
├── config/         # 点位清单、电机测点表、命名规则、健康阈值（随 git 分发的模板+示例）
├── tools/          # NSSM（仓库自带，Public Domain）
├── docs/           # 换厂/换机完整待办
├── dashboard_v4.html  # 数字化看板前端
└── install_service_v1_8.ps1  # NSSM 服务注册脚本（幂等）
```
