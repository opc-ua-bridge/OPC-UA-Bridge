# OPC-UA-Bridge 项目记忆（历史快照 · 截至 2026-10-23）

> ⚠️ **本文件已过时，仅作历史考古，不要按其中的配置/路径/版本操作。**
> **当前唯一权威记忆**：`opcua_api_bridge/.workbuddy/memory/MEMORY.md`（内含最新版本、脚本名、配置口径与踩坑）。
> 2026-12-19 审查发现本文件大量条目与现网不符：生产 API `main_v1_5`→`main_v1_8`、Dashboard `v2`→`v4`、采集客户端 `client.py`→`client_v1_7.py`、监听 `127.0.0.1`→`0.0.0.0`、服务脚本 `install_service.ps1`→`install_service_v1_8.ps1`、多个 bat/月报脚本已删。以内层 MEMORY.md 为准。
>
> 原更新时间：2026-10-23 15:2x（二次精简：1247 行 / 89.9 KB → 508 行 / 38.1 KB）
> 备份：同目录 `MEMORY.md.bak.20261023-1010`（归档前完整版，可回溯）

---

## 0. 速查表

| 项 | 值 |
|---|---|
| 项目根 | `C:\Users\Administrator\WorkBuddy\2026-05-21-10-09-10\OPC-UA-Bridge\opcua_api_bridge` |
| 生产 API | **`src/api/main_v1_5.py`**（唯一入口） |
| 生产 Dashboard | **`dashboard_v2.html`** → 路由 `/dashboard`（V1.4 `dashboard.html` 冻结） |
| 采集客户端 | `src/opcua_client/client.py` |
| 位点数 | **309**（磺化 162 + 酸化 35 + 中和碱熔 112） |
| 历史库 | `data/history.db`（WAL，**365 天**保留，约 17 GB） |
| 账号库 | `data/users.db`（与 history.db 隔离） |
| 观测工具 | `scripts/reconnect_watch.py`（默认增量，靠 `data/.reconnect_watch_state.json`） |
| Python | 生产用 `D:\opcua_venv\Scripts\python.exe` |

---

## 1. 用户画像

| 维度 | 描述 |
|---|---|
| 领域背景 | 工业自动化 / 工控系统，熟悉 OPC UA 协议 |
| 技术偏好 | 倾向可落地的架构方案，不要理论空谈 |
| 工作风格 | 问题导向，直接切入技术细节 |
| 回答偏好 | **第一句给结论**，再给 3 行以内依据；自我纠错一句带过；按用户关心的场景组织，不要技术分析链条当主角 |

## 2. 用户习惯偏好（AI 必须遵守）

| 规则 | 说明 |
|---|---|
| 报表时间戳 | 精确到秒（`YYYY-MM-DD HH:MM:SS`），不要毫秒/微秒 |
| 报表数值 | 浮点保留 2 位（`round(v, 2)`） |
| 节点显示 | 只显示位号（去掉 `ns=1;s=`），如 `FIT_05R201F01.PV` |
| 先想后做 | 大操作前评估影响范围，列出受影响的依赖和服务 |
| 遇错先查 | 库兼容报错先查 GitHub Issues / 官方文档 |
| 新增节点预热 | 新加入 `config.py` 的节点须经 API 预热，否则 SQLite 无数据 |
| Dashboard 测试 | 改页面后用 `?test` 参数模拟边界（如 ERR=1），验完删测试代码 |

> 表头单位、git push 范围、交付前自检、成功版本冻结（复制新版再改）、简单验证不写模拟脚本、记忆同步等规则已在跨项目长期记忆中，此处不重复。

---

## 3. 系统环境

| 项目 | 值 |
|---|---|
| OS | Windows 10 22H2 (19045)，用户 Administrator |
| GitHub | `<维护者账号>/OPC-UA-Bridge` |
| Git | **PortableGit 路径已失效**（`.workbuddy\vendor\` 为空）。可用：Git Bash 内置 `/mingw64/bin/git`（2.55.0）或 `D:\Program Files\Git\cmd\git.exe`。push 需 `dangerouslyDisableSandbox: true` |
| NSSM | `D:\Tools\nssm.exe`（v2.24） |
| Chrome | `C:\Program Files\Google\Chrome\Application\chrome.exe` |
| OPC 本机 IP | `<IP>`，永久路由 `***/24 → <IP>` |
| Tailscale | 本机 `chinami-2rjmba3` / `<IP>`；第二设备 `v2405a` / `<IP>` |

---

## 4. 项目架构

### 4.1 概况

| 项 | 值 |
|---|---|
| 技术栈 | FastAPI + asyncua + SQLite + openpyxl + Chart.js |
| 版本 | v3.1.0 / API `main_v1_5.py` / Dashboard V2.0 |
| 云端部署 | 已停用（TDSQL-C MySQL 上海实例为历史参考，代码已移出主仓库） |

### 4.2 OPC UA 服务器硬约束

| 项 | 值 |
|---|---|
| 服务器地址 | `opc.tcp://***`（唯一明文位置 `.env` 的 `OPCUA_ENDPOINT`） |
| 安全策略 | 无安全连接 |
| **Session 限制** | **最大 1 个**，`session_timeout` 已放宽到 **600000ms（10 分钟）** |
| Read 支持 | ❌ 必须用 Subscription |
| 历史数据 | ❌ 不支持，桥接器自建 SQLite |
| 写值 | ❌ 服务器端一律拒绝（详见 §11） |

> **1-session 是所有保守退避的物理前提**：异常断开后旧 Session 最长 600s 才被回收。
> 任何临时连接（browse、临时会话）都会 `BadTooManySessions`，必须复用主会话或读缓存。

### 4.3 Windows 服务

| 服务名 | 命令 | 端口 | 启动类型 |
|---|---|---|---|
| OPCUABridge | `D:\opcua_venv\Scripts\python.exe -m uvicorn src.api.main_v1_5:app --host 127.0.0.1 --port 8000` | 8000 | AUTO_START |
| OPCUAScheduler | `D:\opcua_venv\Scripts\python.exe reporter/scheduler_v3.py` | — | AUTO_START |

> ⚠️ 目录下另有 `main.py` / `main1.py` / `main_v1.3.py`，**均不在生产链路**。
> 改 API 前先 `nssm get OPCUABridge AppParameters` 确认实际生效文件。

> ⚠️ `--host` 实为 **`127.0.0.1`**（2026-10-23 核实：NSSM 参数、进程命令行、netstat 三方一致），
> 不是早期记录的 `0.0.0.0`。对外经 Tailscale Serve 反代（见 §8.3）。

### 4.4 NSSM 恢复策略（2026-10-23 实测更正）

> 注册表 `HKLM\SYSTEM\CurrentControlSet\Services\OPCUABridge\Parameters\AppExit` **为空** ——
> 从未为任何退出码配置"不重启"。NSSM 无显式 `AppExit` 时默认 **Restart**，`AppRestartDelay=60000ms`。

| 退出码 | 实际行为 |
|---|---|
| 0 | 不重启 |
| 非 0（含 **2**） | **60 秒后重启** |

实证：10-22 16:45:34 `session_full_fatal` 以 exit(2) 终止 → 16:46:35 被拉起。

**因此 `os._exit(2)` 的真实语义是「60s 后自愈」，不是「停服叫人」。**
该副作用是正面的：进程退出让服务端**立即释放**唯一 Session，不必等 600s。
若将来真要"退出码 2 不重启"，须显式 `nssm set OPCUABridge AppExit 2 Ignore`。

### 4.5 模块清单

| 模块 | 文件 | 说明 |
|---|---|---|
| API 主应用 | **`src/api/main_v1_5.py`** | FastAPI + Dashboard + 历史查询/导出 + 鉴权；JWT 三件套读 `settings` |
| OPC UA 客户端 | `src/opcua_client/client.py` | v7.1.0 极简退避版 + TCP 预检：网络未就绪 → 30s，协议失败 → 1800s |
| 配置 | `src/config/settings.py` | pydantic-settings，读 `.env` |
| 健康检查 | `src/monitoring/health.py` | v3.0.0，采集状态 + 缓存新鲜度 + 推送年龄 |
| 历史存储 | `src/storage/__init__.py` | `HistoryDB` 类本体在此（334 行）；WAL、buffer 批量写、365 天清理、分表 |
| 调度器 | **`reporter/scheduler_v3.py`** | 整分钟分桶 + 对齐整分 + 断连留空 + 启动补缺口；V2 冻结 |
| Excel 报表 | **`reporter/excel_report_v3.py`** | 外部传入时间列 + `append_rows()` 批量追加 + `get_last_row_time()` |
| 月报表 V1 | `reporter/monthly_report.py` | 单表，`--month YYYY-MM` 整月重算 |
| 月报表分组版 | `reporter/monthly_report_v2.py` | 每工序一 sheet（163/36/113 列）；默认后缀 `_分组版`，覆盖 V1 需 `--overwrite` |
| 月报表入口 | `OPC-UA-Bridge\生成月报表.bat` | **唯一入口**。`9` 单月 / `5 6 7` 多月 / `5..9` 范围 / `2026-05` 指定年 / `q` 退出。年份取 `%date:~0,4%` 自动跟随；范围不支持跨年 |
| 报表配置 | `reporter/config.py` | 不硬编码位点，`import nodes`（309 个） |
| **订阅端节点源** | `main_v1_5.py` 的 `_load_active_nodes()` | **真正控制订阅的是这里**，与 `config.py` 共用 `config/nodes.py` |
| **位点权威源** | `config/位点清单.xlsx` | 309 个，每 sheet = 一个工序分组；`--apply` 时自动同步基准表，旧版归档 `config/history/` |
| 生产基线 | `config/active_baseline.txt` | `--keep-current` 的唯一依据（不可读 config.py，会自我累积） |
| 同步工具 | `scripts/sync_nodes.py` + `同步位点.bat` | 4 步向导：选分组 → 对账 → 应用 → 重启。支持拖表格到 bat。**只管位点订阅，不管报表** |
| 分组清单 | `config/nodes.py` | 自动生成勿手改。`ONLY_NODES` 优先于 `ACTIVE_GROUPS`；`EXTRA_KEEP` 过渡保留 |

### 4.6 当前退避参数（`client.py` 常量区）

| 参数 | 值 | 说明 |
|---|---|---|
| `PUSH_TIMEOUT` | 120s | 与 `ALIVE_PROBE_INTERVAL=60s` 构成 **2 倍容错**，容忍连续 2 次探测失败 |
| `PUSH_BACKOFF_LADDER` | (20, 60, 180, 500) | 推送类失败逐级加长。**2026-10-23 修**：清零点从"TCP 连上"改为"收到 datachange 推送"（`_SubHandler.datachange_notification` 是唯一清零点） |
| `NETWORK_UNREACHABLE_BACKOFF` | 30s | 网络不可达首档（TCP 5s 预检失败 / WinError 1232） |
| `NETWORK_FAST_RETRY` | 3 | 前 3 次仍用 30s（约 90s 快试窗口，覆盖开机与瞬断） |
| `NETWORK_BACKOFF_LADDER` | (60, 120, 300) | 第 4 次起递增，300s 封顶。**2026-10-23 修**：原来固定 30s 无限重试 |
| `SESSION_FULL_MAX_RETRY` | 2 | 超出才 `os._exit(2)` |
| `SESSION_FULL_BACKOFF` | (120, 300) | Session 满软重试退避 |
| `CONNECT_FAIL_BACKOFF` | 1800s | 协议类失败长退避 |

> ⚠️ `PUSH_TIMEOUT` **不得小于 `ALIVE_PROBE_INTERVAL` 的 2 倍**，否则数据静止会被误判断链。

---

## 5. Dashboard

### 5.1 现状

| 项 | 值 |
|---|---|
| 生产文件 | `dashboard_v2.html`（V2.0）；`dashboard.html` = V1.4 冻结版 |
| 回退 | 改 `main_v1_5.py` 里 `/dashboard` 的 `dashboard_path` 文件名 |
| 数据源 | `GET /api/v1/config/nodes`（读 `config/nodes.py`），不走 browse，不受单会话限制 |
| 卡片 | 171 个实时值（PV/VALUE）；138 个 ERR 不出卡片，只做红边 + Bad 标记 |
| 历史数据密度 | **秒级**（平均 3.1 秒/点），单表 886 万行。推荐 1h→30s、今天→5min、7天→30min |
| 静态资源 | `/dashboard` = FileResponse + `no-store` 每次读盘，**改 HTML 不用重启服务** |
| 已知依赖 | Chart.js 走 CDN `cdn.jsdelivr.net/npm/chart.js@4.4.8`（本机可达，206KB）——**别删**。注意：电机预测报告改用内嵌 base64 是因为该 CDN 曾整体不可达，两者不冲突 |
| 同步路径 | 改完需同步 `~/.node-red/dashboard.html`（Node-RED 独立副本） |

### 5.2 功能要点

- 实时看板：`setTimeout` 递归轮询（**不用 `setInterval`**），200 点滑动窗口
- 筛选：状态（单）+ 工序（多）+ 仪表类型（多）+ 搜索；查询篮上限 20，**切换筛选不清空**
- 卡片弹窗：实时图 + 历史图；`value=null` 时 push `NaN` 让 Chart.js 断线
- 导出：CSV BOM UTF-8；时间列用 `="YYYY-MM-DD HH:MM:SS"` 包裹防 Excel 截断；下载三要素 `href + download + appendChild`

**仪表类型中文名（用户确认，别改）**：
TIT 温度 / FIT 流量 / PIT 压力 / IIAS 电流 / LIT 液位 / AIT 分析仪 / GSH 阀位反馈 / TZT SIS温度 / PZT SIS压力 / ZZT SIS转速

**两个易踩坑**：
1. `active_nodes()` 返回值**已含 `ns=1;s=` 前缀**，别再加（重复前缀会被白名单拦截，全表 Bad）
2. ERR 点位值是**布尔**（False/True）不是 0/1，用 `Number(v) !== 0` 判定

### 5.3 单位规范

- 单位唯一来源：`/api/v1/config/nodes` → 前端 `UNIT_MAP`/`pointUnit()`，底层 `config/nodes.py` 的 `UNITS`
- **严禁按仪表类型硬编码单位**（FIT 有 kg/h、L/h、m³/h、Nm³/h 四种，曾全显示成 A）
- 无单位（GSH 10 个点）显示为空，不臆造
- `UNITS` 不参与 `active_nodes()`，**改单位不触发报表重建**

### 5.4 位点清单表结构与订阅规则

表头格式（三个 sheet 统一）：`序号 / 仪表实时值 / 单位 / 仪表故障信号`

> **铁律：带「仪表」两字的列才订阅；叫「单位」的列不是仪表单位，绝不订阅。**
> 用户原话："只有单位，不是仪表单位，带仪表两个字是需要订阅的。"

| 列 | 表头 | 用途 | 订阅 |
|---|---|---|---|
| 2 | 仪表实时值 | PV | ✅ |
| 3 | 单位 | 显示元信息 | ❌ |
| 4 | 仪表故障信号 | ERR | ✅ |

**必须按列名定位，不能按列号**：`sync_nodes.py` 曾按 `row[1]/row[2]` 硬读，插入单位列后把 `kg/h`、`℃` 当 ERR 订阅（实测污染 161 行）。已落地两道防护：`col_roles(header)` 按表头名定位；闸门 `NODE_RE = ^[A-Za-z0-9_]+\.[A-Za-z0-9_]+$`，不匹配打印 `[拦截]`。

---

## 6. 报表体系

### 6.1 取值口径（重要，不用再查代码）

| 报表 | 取值 SQL | 时间列含义 |
|---|---|---|
| 月报表 `monthly_report.py` | `GROUP BY substr(timestamp,1,16)` + `MIN(timestamp)` → 桶内**最早一条** | 整分钟标签（数据时刻） |
| 分钟报表 V3 `scheduler_v3.py` | **复用月报表 `query_node`，口径 100% 一致** | 整分钟标签 |
| ~~分钟报表 V2~~（停用） | `ORDER BY id DESC LIMIT 1` | `datetime.now()` 写入时刻，晚 0~11s |

- 309 个节点各自独立分桶 → 同一行各格实际时刻不同（跨度约 3 秒）
- **单一时间列无法表达精确时刻**，只能做"分钟标签"（用户已否决"直接用 SQLite 时间"方案）
- 每分钟桶内平均 8.2 条，只取第 1 条

### 6.2 分钟报表写入机制（长期约定）

| 项 | 约定 | 位置 |
|---|---|---|
| 写入方式 | **先写同目录 `.tmp.xlsx` 再 `os.replace` 原子替换**，禁止 `wb.save()` 直写目标 | `excel_report_v3.py` `_atomic_save()` |
| 写入间隔 | 默认 **5 分钟**（`--interval-min`），报表延后 ≤5 分钟；SQLite 仍逐分钟采集，**数据一行不少** | `scheduler_v3.py` |
| 单实例互斥 | Windows 文件独占锁 `output/.scheduler.lock`，拿不到锁的进程**热备待命（不退出）** | `_acquire_file_lock()` |
| 月末 | 跨月先补齐上月到 23:59 再切新月文件 | `main()` |
| 数据源 | **SQLite 唯一权威**，写报表失败只是延后，下轮按 `get_last_row_time` 自动补齐 |

**「孪生进程」已结案**：不是两份主循环，而是 **venv 两层启动**——父进程是启动器（1 线程/3MB，不跑业务），子进程才跑业务（25+ 线程/1~2.4GB），两者 `CommandLine` 完全相同。
**看进程要看 `ExecutablePath + ThreadCount + 内存`，别只看命令行。** 按"PID 最小当领导"是错的，已废弃。

**改这套东西前必须知道**：
- `msvcrt` 文件锁**是有效的**。致命陷阱：`locking()` 成功后必须**先把句柄赋给全局再写 PID**；先写 PID 会因 `PermissionError` 让句柄成局部变量、函数返回即 GC，**锁当场失效**
- 待命进程**绝不能用 `sys.exit()`**：NSSM 见进程退出就判服务失败，会把整个进程树连写报表的一起杀
- 停/启服务会撞写入窗口留残文件；关键产物动手前先备份
- `rebuilt/` 里出现 2KB 级文件是**结果不是原因**（归档撞上写入窗口）
- `reporter/output/` 全部不进 Git

**V3 验证结果**：与月报表重叠 70 分钟 **100% 一致**（值与类型均同）；间隔严格 60.0s、秒位全 00；断连 53 行且时段与月报表一致；1440 行回填仅 3.9 秒。

### 6.3 电机预测性维护报告（独立 HTML，V4.7）

脚本：`scripts/motor_predictive_maintenance_report_v2.py` → 输出到 `reports/`，文件名含时间戳。

- **架构**：已删除五维度评分（全周期中位数会被好数据掩盖后期退化，框架内无法修复），改为纯 **DI（退化指标）特征趋势分析**
- **9 维特征**：均值 / 标准差 / RMS / 偏度 / 峰峰值 / 零交叉率 / 样本熵 / 自相关 / 异常点频率
- **稳态提取**：四阶段状态机 `STOPPED → STARTING → TRANSITION → STEADY`，返回 `(timestamp, value)` 元组
- **基线 / 分析期**：基线 = 前 7 天稳态特征中位数（固定）；分析期 = 第 8 天 ~ 最新（**自适应长度**）；数据 <7 天 → `data_insufficient: True`
- **两道门槛串联**：先过 `eng_meaningful`（绝对变化 ≥ `ENG_MIN_TOTAL_CHANGE`：均值/RMS ≥0.3A、标准差 ≥0.05A、偏度 ≥0.15 等），通过后才按 `change_pct` 判退化等级
- **停机过滤**：`_find_stopped_threshold()` 按双峰分布 `median × 0.25`；连续 ≥10 点低于阈值才确认停机
- **停机缓存冻结三层**：L1 前端 `mhMotorStopped` 跳过 `loadMotorHealth()` / L2 后端双重检测 / L3 模块级 `_mh_cache`
- 报告 HTML **内嵌 Chart.js，不依赖外部 CDN**（cdn.jsdelivr.net 国内被墙）

**算法坑（改这套前必读）**：EWMA λ=0.15 只记 ~20 点终点过度敏感 → 评分改用**分析中位数**、稳态提取必须覆盖启动爬升；DI 好方向趋势也扣分 → 融合加 `is_bad_direction`；自相关分母用 `max(均值, 首窗, 0.005)` 防零爆炸；样本熵均匀采样 + 排序滑窗降为 `O(n log n + n×w)`（实测 7x 加速）；异常点 2σ 误报高 → 改 **3σ**；偏度/自相关方向用 `abs_up_bad`/`abs_down_bad` 基于绝对值变化；趋势阈值**分特征设闸**（先过绝对变化门槛再过百分比）；改版本/架构必须同步 `REPORT_HTML` 模板头部。

---

## 7. 账号与鉴权

- 账号库 `data/users.db`（与 history.db 隔离）；表：`username / password_hash(scrypt) / role(admin|viewer) / display_name / totp_secret / active / must_change_pw / created_at / last_login_at`
- 密码 `hashlib.scrypt`（n=2^14, r=8, p=1, dklen=32, 随机盐，约 110ms，零第三方依赖）；**不用 passlib[bcrypt]**（72 字节截断坑）
- JWT HS256；`settings.py` 默认 30 分钟，**`.env` 覆盖为 480 分钟（8 小时）**；首个管理员 `.env` 的 `DASHBOARD_USERNAME/PASSWORD` **仅在 users 表为空时**生效，之后彻底失效
- 权限：普通用户与管理员完全一致，**唯一区别是进不了「用户管理」**；保护规则：不能删/禁用自己，至少留 1 个管理员
- 令牌失效：`get_current_user` 必须查库（`_user_state_cached()` 10s TTL），否则被删/停用账号的旧令牌还能刷 8 小时数据
- TOTP 按账号单独绑定，**刻意不加密存储**（用 SECRET_KEY 派生会导致轮换时全员静默失效），users.db 须与 `.env` 同级保护；reporter 账号**不能绑 TOTP**，需单开不绑口令的 viewer

前端注意：内联 `onclick` 传账号名**不能用 HTML 实体转义**（会还原成 `'` 截断属性），用白名单 `jsName()` 只留 `[A-Za-z0-9_.-]`；显示用 `esc()`。改完 try 块必须 `py_compile`。

---

## 8. 敏感信息与远程访问

### 8.1 【硬性约定】除 `.env` 外，任何地方不得明文体现 OPC 服务器信息

> 用户 2026-10-16 原话：**"以后除了 env，其他地方不能体现 opc 服务器信息，包括端口，必须体现的话也得打码"**

- 唯一允许明文：`.env` 的 `OPCUA_ENDPOINT`
- **端口与 IP 同等敏感**，不要以"便于排障"留口子（已被否决过一次）
- 必须提及时写 `opc.tcp://***`；**网段写法同样禁止**（2026-10-16 追加，推翻"网段可接受"）
- 违规范围：记忆 md、架构图 HTML、代码注释、`.env.example`、README、docker-compose、tests、**HTTP 响应（尤其免鉴权接口）**、Git 提交内容
- **扫描必查运行时接口**，不能只 grep 静态文件
- 已确认误报：`reporter/alert.log`、`scheduler.log` 里的 `〔端口已打码〕` 实为"连续失败 N 次"计数巧合

**`/health` 是免鉴权接口**：新增字段前先问"这字段外人能看吗"。`endpoint` 已由 `mask_endpoint()` 包住，输出 `opc.tcp://***`（IP 与端口一起打码）；回环地址原样输出。连接状态布尔值安全，地址/路径/版本一律不安全。

**凭据铁律**：除 `.env` 外任何地方不得出现密码字面量（含注释、示例、记忆、文档）。代码读凭据一律经 `settings`，**不留兜底默认值**——未配置时正确行为是**跳过该功能**，不是回落到默认密码。

### 8.2 Git 历史现状

- 2026-10-16 已 `filter-repo` 重写 111 个 commit 并强推：`.git` 从 125MB+ 缩到 4.1MB，396 个 blob 四项敏感词零命中
- 原始历史 bundle 备份在 session 目录（两个），用户确认后可删
- **真正的工艺泄露主体是 Excel 不是代码**：远端曾有 22 份完整位号清单（每份 309 个位号 + 工程单位 + 故障对应关系）
- `ns=1;s=xxx` **本身不含 IP/端口**，单独拿到连不上服务器
- 门槛一致性：位号与服务器地址在同一道门后（仓库读权限），单清位号无意义

### 8.3 远程访问链路（Tailscale）

三层缺一不可：`机器通电` → `Tailscale 连上 tailnet` → `OPCUABridge / Tailscale Serve 起来`

| 路径 | 实测 |
|---|---|
| `http://localhost:8000/dashboard` | ✅ 200 |
| `https://<域名>`（Serve 反代 → localhost:8000） | ✅ 200 |
| `http://<IP>:8000` 裸 IP | ❌ 000 —— **配置结果非故障**（10-15 加固改 `--host 127.0.0.1` + 移除防火墙 8000 入站规则，两道口子都关了） |

恢复三选一（均需 `nssm restart OPCUABridge`，中断采集 30~60s）：① 域名（零改动推荐）② 改回 `--host 0.0.0.0` + `netsh advfirewall` 重加规则 ③ `--host <IP>`（有开机顺序风险：Tailscale 晚于服务就绪 → 绑定失败）。

**无人值守加固（2026-10-22 完成，v1.102.4）**：unattended ✅ / 密钥不过期 ✅ / 崩溃拉起（60s→5min→10min 阶梯，`FailureActionsOnNonCrashFailures=1`，实测强杀 62s 拉起）✅ / 自动更新 `Apply=false` ✅ / 托盘自启改名 `.lnk.bak` ✅。

**服务恢复配置唯一路径**：`sc.exe failure` / `Add-Type` / WMI 均被拦或缺字段，**只能直接写注册表** `HKLM\...\Services\Tailscale`：`FailureActions`(REG_BINARY) + `FailureActionsOnNonCrashFailures`(DWORD=1)。布局：`0x00` 重置周期 / `0x0C` 动作数 N / `0x10` 固定 `0x14` / 之后每项 8 字节 `Type(DWORD,1=重启)+DelayMs(DWORD)`，总长 `20+N×8`，写完**必须重启服务**。验证陷阱：WMI 的 `FailureActions` **永远返回空**（provider 缺陷），只能真杀一次进程验证。

**托盘认知**：`tailscaled.exe`（后台，联网全靠它）与 `tailscale-ipn.exe`（托盘 GUI）是两个独立程序；托盘 Quit ≠ 断网，真断网只有 `tailscale down`。**▲ 本机严禁 `tailscale logout`**：吊销节点密钥并移出 tailnet，重入需交互认证，无人值守下 = **永久失联**。

**防卸载守护（2026-10-23 建立，"静默装回"未实弹演练）**：计划任务 `TailscaleGuard`（SYSTEM 最高权限，开机后 1 分钟起每 2 分钟，`MultipleInstances=IgnoreNew`）；目录 `C:\ProgramData\TailscaleGuard\`（ACL 仅 SYSTEM+Administrators，因备份含私钥）存 `tailscale_guard.ps1` + 缓存安装包(1.102.4) + `server-state.conf.bak`（含节点密钥）+ 心跳。判定：服务/文件缺失 ⇒ 静默装回（装→停→覆盖 conf→启动 ⇒ 免重登，再补 `set --unattended` + `set --auto-update=false`，重装会重置偏好）；服务停⇒拉起；`BackendState=Stopped`⇒`up`；`NeedsLogin`⇒**只告警不动作**。脚本约束：只用 cmdlet（COM/Add-Type 被拦），**必须 UTF-8 BOM**。健康时只写每小时心跳。手动验证 `-CheckOnly`（0=健康 2=需修复 1=失败）。明确不加 ACL 减速带（MsiExec 可能跑在 SYSTEM 上下文拦不住，失败回滚易留半残态）；管理员可删任务/目录 = 保护空白。

**网络环境**：默认出口落在 **WLAN（手机热点）**，最脆弱环节是"手机是否在场"。有线网卡推测是隔离工业网，**不要擅自改 InterfaceMetric**（可能改 OPC 采集路由）。热点国际出站差异巨大：DERP 拨不通 + GitHub 同时失效 = 同根因，先 `curl -4 --noproxy '*'` 测 github.com（200 正常 / 000 该热点限国际出站，**换热点别调 Tailscale**）。验证"未登录可用"用**注销**不要重启。

---

## 9. 工作流程

### 9.1 Git 推送

1. `git status` 检查无遗漏
2. `git add` 有价值文件（代码 + 记忆 + 日志，**不含报告**）
3. `commit`
4. `push origin main`（`dangerouslyDisableSandbox: true`）
   - 稳妥写法：`git -c http.version=HTTP/1.1 push origin main`
   - 直连不通再加 `-c http.proxy=<当前端口> -c https.proxy=<当前端口>`
5. 校验：`git rev-parse HEAD` == `git rev-parse origin/main`，且 `git log --oneline origin/main..HEAD` 为空

**push 失败判别**：先 `env | grep -i proxy` 读**当前**代理端口（会轮换），再 `curl -4` 分别测走代理与 `--noproxy '*'`。三个独立成因：A 代理瞬时故障→重试；B IPv6 路径不通→加 `-4`；C 真断网→国内站点也连不上才成立。**测 GitHub 必须加 `-4`**，否则假阴性。

**不推送**：`*predictive_report*.html`、`*weekly*.xlsx` 等生成物（已在 `.gitignore`）

### 9.2 其他流程

- **文件清理**：全面扫描 → 分类 → **列清单让用户确认** → 执行 → 记录
- **记忆管理**：整合用 Edit 追加，不覆盖；写完日志必须同步 `MEMORY.md`
- **API 重启**：`netstat` 找 PID → 杀进程 → 等 3-4s → 在 `opcua_api_bridge/` 下启动（不用 PYTHONPATH）→ 等 3-4s → `curl /health` 验证

---

## 10. 经验教训（按主题合并）

### 10.1 OPC UA 协议与采集

| 教训 | 要点 |
|---|---|
| 服务器不支持 Read | 必须 Subscription；browse 临时会话在 1-session 限制下必失败，降级读 `_value_cache` |
| 值不变不推送 → 历史稀疏 | 定期轮询强制写缓存 |
| 死值 vs 断连难区分 | 只看 session 对象在内存里不够，要用**推送超时**判断；30s 太短会误判（工艺静止），故 120s |
| **判断是否真在采数据只看 `push_age`** | 曾遇 health 报 `connected=True`/`cache=309` 但 `push_age` 从 176→226 秒攀升——数据早停了。**"连接正常但功能异常"，第一件事看 push_age 是否归零** |
| 健康检查口径必须统一 | `is_connected()`/`get_collect_status()` 必须取 `max(_last_push_time, _last_alive_time)`；只改超时常量不改判断逻辑 = 引入新 bug |
| 重连耗时 = 检测窗口 + 退避时长 | 两个都要拆开看。旧逻辑 300s+500s 叠加 800s，服务器断几十秒却 13 分钟才恢复 |
| 网络错误 ≠ 协议错误 | TCP 端口预检：网络未就绪 → 30s 短退避；协议失败 → 1800s。否则开机时网络未就绪（WinError 1232）会误进长退避，30 分钟无数据 |
| 启动顺序 | `add_nodes()` 必须在 `start()` 之前；订阅发生在 `_connect_opc()` |
| AccessLevel 不可信 | AL=3 的位号照样写不了，只能判断"是否在授权名单" |

### 10.2 重连策略优化（2026-10-21 生效）

**改动**：`PUSH_TIMEOUT` 300→120s；固定 `PUSH_FAIL_BACKOFF=500` 改为阶梯 (20,60,180,500) 且成功清零；Session 满从立即 `os._exit(2)` 改为软退避重试 2 次。首验样本 10-21 17:14：端到端 131s vs 旧逻辑约 811s = **6.2 倍**；退避段 500s→20s = **25 倍**。真实断链频次：9 天 13 次（平均 1.4 次/天）——**判断"值不值得优化"先查 `bridge_stdout.log` 里 `push_timeout` 真实频次，别凭印象**。

**2026-10-23 修掉两处退避失效（重要，别再回退）**：
1. **阶梯从未生效**：`_push_fail_streak` 原来在"TCP 连接成功"就清零，而典型故障是"**连得上但数据不来**"（服务器卡死/订阅失效）⇒ streak 恒为 1 ⇒ 退避永远 20s，`20/60/180/500` 上线后一次没走过第二档。修法：清零点移到 `_SubHandler.datachange_notification`（唯一清零点）。
2. **网络不可达固定 30s 且不递增**：改为前 3 次 30s + (60,120,300) 递增。日志新增 `streak` 字段即新代码标志。

**方法论**：看到"重连间隔不递增"先查 `streak`；`streak` 恒为 1 不是运气差，是**清零点选错语义**（"连上"≠"数据通了"）。

**观测结论（10-22 ~ 11-19）**：20s 首探档多次纯正命中（新策略生效样本）。**`~500s 名义值` 多次实为 Session 满 fatal 路径**（软退避 120s+300s 耗尽 → exit(2) → NSSM 60s 拉起 ≈ 501s），数值巧合落 500s 区间，**判读前必查日志确认是否 fatal→NSSM 重启**。服务器 Session 释放慢（>120+300s 窗口，也超 session_timeout 600s 预期）是复发根因（11-10/11-12/11-17/11-18 连续出现），**需 DCS 侧排查**。10-23 15:31~17:24 曾 5 次网络不可达断链（最长 1385.6s，均未触发 CONNECT_FAIL_BACKOFF）；11-14 10:17 起 3 天服务器不可达（11-17 11:15 恢复）。

**脚本盲区（reconnect_watch.py，每次巡检必补手工复核）**：① 只统计运行中断链（需 opc_disconnect/alive_probe_failed/push_timeout 起始标记），**进程启动期 `startup→unreachable` 循环不计入**；② 跨停机窗口的事件把停机时长算进恢复耗时（如 11-12 名义 91474s，真实仅 30.1s）；③ 水位 last_ts 是"最后一条事件时间"而非报告时刻。**脚本报"无事件"≠ 链路健康：必须手工 grep 日志尾部 + 查 /health**（/health 是正确路径；/api/v1/health、/api/v1/status 均 404）。另：11-01~11-08（约 7.3 天）与 11-12~11-13（约 25.4h）两次日志空白，疑似机器关机/断电，**待确认是否计划内停机**。

### 10.3 前端 / Dashboard

| 教训 | 要点 |
|---|---|
| 改界面前先建测试版 | 禁止直接改生产 `dashboard.html` |
| 位号含 `.` 不能用 id 选择器 | `.` 被解析为类选择器，用 `[data-node="..."]` |
| 异步轮询用 `setTimeout` 递归 | `setInterval` 不管上次是否完成，会请求重叠 |
| 改轮询间隔后检查所有含"秒"的 UI | 标签硬编码会不同步 |
| Chart.js 生命周期 | 弹窗 open 时创建、close 时全部 destroy、query 时重建 canvas；`destroy()` 不清理 2D context，**重建优于销毁** |
| Chart.js v4 时间轴需适配器 | 换方案：`type:'linear'` + 毫秒时间戳 + 手动格式化 tick |
| CDN 被墙 | 关键资源内嵌 base64，不依赖外部网络 |
| V2 启动崩溃 | 重写 JS 丢了 V1.4 全局声明（`pollTimer`/`chart`/`lastQueryData` 等 9 个），`if(pollTimer)` 抛 ReferenceError 中断初始化。**改前端后必须核对所有引用标识符都有声明**；`node --check` 只查语法不查未定义 |
| 401 处理 | 除清 token 外**必须停轮询定时器**，否则登录闪烁 |
| 浏览器缓存 | 静态 HTML 接口加 `Cache-Control: no-store` |
| 版本留档方向 | **旧版 → `_vN` 留存，新版 → 用原名生效**（曾做反，v1.4 冗余、v1.3 丢失） |
| 功能叠加 | 用 `card` 前缀隔离命名空间；测试版**增量叠加，不动已有正常功能** |
| 模糊时间词 | `0` 秒的真实区间是 0~0.99s，**要写边界不要写"刚刚"**；前端取整必须 `Math.floor`，与后端 `int()` 同口径（`Math.round` 会差半秒） |
| `fmtDur(0)` 返回 `-` | 该函数被 6 处故障时长依赖，**不能改本体**；"距今"语义另起 `fmtAge()`，0→`刚刚`、负数/null→`尚未收到数据` |
| 状态与提示写两套条件 | 主状态栏与 tooltip 各写一份 if/else ⇒ 出现"栏里说已断线、提示说没断线"的自相矛盾。**先算 `level` 单一状态源，文本与提示都从它派生** |
| 原生 `title` 每轮赋值会闪 | 2 秒轮询里重写 `title`，浏览器销毁重建 tooltip ⇒ 弹框闪。修法：内容不变不写 + `mouseenter` 冻结、`mouseleave` 恢复 |
| 状态不宜过多 | 7 级合并为 3 态（绿=能信 / 橙=数据不新 / 红=根本没连上），原因下沉到 tooltip。**橙红必须分开**：一个去看设备，一个去看网络 |
| 冗余标签 | 头部 `connStatus`（已连接/未连接）与 `dataStatus` 判定条件完全重叠，属同一件事显示两遍，已删 |

### 10.4 报表 / Excel

| 教训 | 要点 |
|---|---|
| openpyxl `save()` 是全量重写 | 8.2 万行×51 列时 load+save 数分钟 > 调度 1 分钟 → 保存被打断 → 半截 zip（有 `PK\x03\x04` 无 `PK\x05\x06`）→ `BadZipFile`，中断近 3 个月才发现。**大数据量必须一次批量 load/save**，监控要盯文件完整性不只盯进程存活 |
| 时间桶对齐 | 不能用精确字符串匹配时间戳（毫秒不同即失败），按固定间隔分桶 |
| 独占上限 | 直接用 `end_dt`，**不加 `+1 秒`**（曾把当天数据算进上周报表） |
| 值类型 | `_fmt_val` 返回字符串会导致数据格非纯数值，V3 已改 float |
| 合并单元格 | `append` 清空合并单元格报错，首次新建 + 后续只追加新行 |
| 故障导出 | 主形态是**事件清单**（每故障一行），不是等距全量网格（12.7 万行 → 861 条 / 540KB）。`counted=false` 表示被默认口径判为抖动 |

### 10.5 部署 / 环境

| 教训 | 要点 |
|---|---|
| **本机中文乱码唯一解法** | 本机启用 Windows UTF-8 模式，`sys.stdout.encoding` 恒为 utf-8 而控制台是 GBK(936) → 每字 3 个问号。`type` 按字节透传不转码，所以"重定向+type"无效。**唯一有效：`gbk_wrap.py` 先转 GBK 再 `type`**。bat 内用 `:PYOUT` 子过程统一包装；`call` 传参必须用 `%VAR%` 不能用 `!VAR!` |
| bat 脚本规则 | 用纯 ASCII（或 GBK+CRLF+无 BOM）；`if errorlevel N` 比 `%errorlevel%==N` 可靠；`set /p` 空输入必须当退出；月份 pad2；判成功用 `if exist` 产物；**bat 不要用 `for /f` 处理中文**，一律交给 Python |
| 改 bat 后两项强制检查 | ① 所有 `goto`/`call` 标签都存在（曾 `:RESOLVE` 挤掉 `:END`）② `\r\r\n` 计数为 0 |
| **8 个 `__init__.py` 都不能删** | `src/storage/__init__.py`（334 行）是 `HistoryDB` 类本体，删了桥接器立刻崩溃；其余是转发器或纯标记。几十 KB 以上的极可能含真实代码 |
| 依赖固化 | NSSM 裸用 managed Python 全局 site-packages 会因包被清导致启动即退出 → SCM 限速置 PAUSED。**必须指向隔离 venv** |
| 装包被代理拦 | 环境强制注入 `http_proxy`，`--proxy ""` 无效，必须 `env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY <python> -m pip install` |
| 查服务 | `sc` 被黑名单拦截；用 `nssm status <服务名>`；PowerShell `Get-Service` 在沙箱下静默无输出不可靠；探接口用 `curl /health` |
| 日志膨胀 | NSSM 轮转全为 0 + structlog 无级别过滤 + `settings.LOG_LEVEL` 从未被引用（失效配置）→ stdout 涨到 2.4G。设 `AppRotateBytes=104857600` + `AppRotateFile=1` + `AppRotateOnline=1`，structlog 加 `make_filtering_bound_logger(logging.INFO)` |
| 模块名不能含点 | `main_v1.5.py` 的 `.` 被当包路径 → 必须 `main_v1_5.py` |
| 后台启动检测 | `&` 启动后至少等 3-4s 再探 health，否则 000 |

### 10.6 Git / 工程规范

| 教训 | 要点 |
|---|---|
| **含斜杠的 ignore 规则是相对路径** | `.gitignore` 在仓库根而代码在 `opcua_api_bridge/` 下，写 `reporter/alert.log` 永远匹配不到子目录里的文件。正确写法 `opcua_api_bridge/reporter/*.log` 或 `**/reporter/*.log`。**改完必做 `git check-ignore -v <文件>` 验证**。曾因此把 498M + 531M 日志推了半年 |
| `.gitignore` 对已跟踪文件无效 | 加规则前已 add 的照样推 |
| skip-worktree 导致 `git rm` 失败 | 报 "outside of sparse-checkout" 是真凶是 skip-worktree 位；用 `git rm --cached --sparse`；排查 `git ls-files -v \| grep -v "^H"` |
| 中文路径被转义 | `git ls-tree` 默认输出八进制转义，grep 中文必漏。用 `git -c core.quotepath=false` |
| 安全加固提交别 `git add -A` | 2026-10-15 一次"安全加固"提交把 20 份 309 位号 xlsx 推进仓库 |
| 项目过程中不 push 中间态 | 项目成功才一起推，避免 commit 碎片化 |

### 10.7 方法论（踩过的坑）

| 原则 | 说明 |
|---|---|
| **永远找权威来源** | 节点列表以 `config/nodes.py` 为准，不要凭空捏造 |
| **翻大日志先按日期过滤** | 几百万行里 grep 到一条 WARNING 可能是半年前的；`grep "401"` 会命中毫秒位 `,401`，要用完整短语 |
| **判断服务状态看进程启动时间 + 最近写入** | 不能只看日志里有没有错误行 |
| **怀疑"跑了半年的函数坏了"前先做判别实验** | 用已知输入输出的新对象验证链路，快速分离"数据变了"还是"代码坏了" |
| **安全类改动必须反向验证** | 不只验"新 token 能用"，还要验"旧密钥伪造的 token 被拒" |
| **改超时常量必须全局搜引用点** | 只改常量不改配套 judge 逻辑 = 引入新 bug |
| **保守设计先拆安全前提再软化** | 本次先软化 Session 满自杀，激进首探（20s）才成为低风险选项 |
| **用户说"回退到某版本"必须精确确认范围** | 曾理解反 |
| **执行文件操作前先确认目录** | Ask 模式 workspace 与项目目录不同，用绝对路径 |
| **验证登录别用同账号连续失败** | 5 次失败锁 300 秒 |
| **整合记忆用 Edit 追加** | 不得 Write 覆盖；曾因此覆盖过整份 MEMORY.md |

---

## 11. OPC UA 写值：当前不可实现（2026-10-19 实测，改动已回滚）

再次涉入前先看这四条，能省一整天。

1. **卡在服务器端**：五个变量全试过（AccessLevel 3 与 1、新旧会话、Boolean 与 Int16）一律 `BadNotWritable`，**我们侧已全部排除**
2. **`AccessLevel` 不可信**：AL=3 照样写不了，只能判断"是否在授权名单"
3. **判断是否真在采数据只看 `push_age`**（见 §10.1）
4. **若重新实现**：必须复用唯一会话 `self._client`，严禁新建连接（`BadTooManySessions`→`os._exit(2)`）；白名单默认空=默认全禁写；新增网络路径必须成对处理 `UaError` + `ConnectionError/OSError/TimeoutError`。重启前提（DCS 侧）：查**全局写保护/允许客户端写开关**；若需认证提供**读写兼备**账号填 `.env`（无读权限会连挂 309 节点采集）。

---

## 12. 跨工厂部署（换厂同步项目）

**完整待办清单见 `opcua_api_bridge/docs/换厂同步项目代办.md`**（2026-11-13 建，P0/P1/P2 分档 + 部署 8 步 + 9 条禁忌 + 验收标准）。核心前提：每厂有自己的 OPC 服务器与部署机，基本同构。**代码可整包复制，只有三处必改**：① OPC 地址（只写在各厂 `.env`）② 位点清单 Excel ③ Tailscale 节点身份。最易忘三坑：① 仓库内没有任何 NSSM 注册脚本（参数只在 `.workbuddy/memory/2026-04-02.md`）② `logs/` 目录不自建（`data/` 会），漏建服务起不来 ③ `同步位点.bat` 与 `生成月报表.bat` 写死绝对路径，换机必改。

---

## 13. 待确认 / 未决

| 项 | 状态 |
|---|---|
| `bridge_stdout.log` 仍有 ~90 处明文 endpoint | 本地非推送文件，但严格讲该脱敏。改它要动 `client.py` 日志语句、影响现场排障，**等用户拍板** |
| Git 历史中的 Excel 位号清单 | 已在 filter-repo 时清除，如需彻底再确认 |
| 远程访问入口 | **已查明**：2026-10-15 安全加固主动收窄为 `127.0.0.1` 并移除防火墙 8000 入站规则，故外网裸 IP:8000 不可达。可用入口：`localhost:8000` 与 `https://<域名>`。是否恢复直连**待用户选定方案** |
| Session 回收慢 | 服务端有时 >7 分钟不释放唯一 Session，导致 `session_full_fatal`。需从 DCS 侧排查 |

---

## 14. 项目时间线（关键里程碑）

| 日期 | 事件 |
|---|---|
| 2026-03-26 ~ 04-24 | 启动与架构：不支持 Read→改 Subscription、asyncua 替换 opcua、SQLite v4.0、调度器重构、NSSM 服务、Python 3.14→3.13 |
| 2026-05-21 ~ 05-25 | 项目重建（新工作区）；Dashboard+历史查询+报表导出；Tailscale 组网；修复开机自启；历史保留 7→365 天 |
| 2026-06-02 ~ 06-30 | 轮询优化；稳态提取四阶段状态机；鉴权 V1.2→V1.3；电机预测报告 V4.7；Dashboard V1.4 |
| 2026-10-09 ~ 10-12 | 报表三层修复；分钟报表 V3 分桶上线；JWT 接入 settings；Dashboard V2 上线（V1.4 冻结）；位点表订阅规则定型 |
| 2026-10-15 ~ 10-16 | 看板账号体系（users.db+scrypt+TOTP）；安全加固监听收窄 127.0.0.1 并移除防火墙 8000；git filter-repo 清洗（111 commit，125MB→4.1MB） |
| 2026-10-19 ~ 10-23 | 写值实测失败（BadNotWritable）全回滚；重连策略优化上线；Tailscale 无人值守加固；更正"NSSM exit 2 不重启"错误结论；记忆精简归档 |
| 2026-11-10 ~ 11-13 | `docs/换厂同步项目代办.md`；推送遇 DPI 干扰换网解决；报表导出 V1.6 上线验收通过（NSSM 切 main_v1_6） |
| 2026-11-19 | 新增「双击同步电机测点表.bat」；`--sync-points` 改只读 `--check-points` |

---

## 15. 报表导出 V1.6 / V3（2026-11-13 验收通过，已冻结）

**架构**：`/dashboard` → `dashboard_v3.html` 顶部「报表导出」弹窗（年/月必填、日可选、间隔 1~120min）→ `POST /api/v1/reports` 建任务 → 1s 轮询 `GET /{job_id}` → `GET /{job_id}/download` Blob。三段式因为整月最坏约 1300 万单元格 / 47MB / 1~2 分钟，同步请求必被 Tailscale/浏览器超时。重活在线程池 + **独立只读连接**（`file:...?mode=ro` + `PRAGMA query_only=ON`），不占事件循环；值存 `array('d')`，内存约 100MB。输出 `reporter/output/web/`（不进 git）。

**口径**：`web_report.py:query_node` 与 `monthly_report.py` **逐字相同**（`monthly_report_v2.py` 也复用该函数），分钟分桶取 `MIN(timestamp)` 首条、过滤 Bad/Error、round 2；时间轴按间隔**抽稀而非聚合**。改这段 SQL 前必须与 bat 对照。现有 `/api/v1/history/export` 是另一口径，不要混用。

**点位动态性**：sheet 由 `build_sheet_specs()` 每次导出重新读盘 `config/nodes.py` 生成（未分组的 EXTRA_KEEP 归「其他」）。位号变更后跑「同步位点.bat」即自动同步，无需改代码/重启报表侧。`node_id` 前缀写死 `ns=1;s=`（与 `sync_nodes.py` 的 `NS` 一致），换厂改 NS 时列全空且不报错。

**冻结与切换**：`main_v1_6.py` / `dashboard_v3.html` / `web_report.py` **成功版本冻结**，后续改动必须新建 V1_7 / V4；`src/opcua_client/client.py` 是共享模块，改它也需版本化副本。NSSM 当前 `src.api.main_v1_6:app`；**回退**改回 `main_v1_5:app` 再 `net stop/start OPCUABridge`。

**下一步方向**：看板前端点位同步（上传 xlsx → 自动同步）走 **B 零中断软重载**（放弃自动重启：服务 job object 连杀子进程、NSSM `AppRestartDelay=60000`、`schtasks.exe` 被拦）。6 处改动见 `2026-11-13.md`。关键：**展示层不需重启**，只需 `/api/v1/config/nodes` 改独立加载 + 前端重调 `loadConfig()`；「重连」（重建订阅）≠「重启服务」。

## 16. 经验教训补充（2026-11-13）

- **GitHub 不通先跑判别矩阵**（国内 200 / api 200 / github.com 000 / DNS 境内 / DoH 直连 RST / `ssh -p 443` 通）→ 针对 github.com 的 TLS DPI 干扰；SSH 不走 TLS 可绕过。
- **禁止起第二个服务实例预览**：`OPCUAClient.start()` 无条件启动 5 个后台任务，会双写 + 重复订阅；验证只能切换后看或离线只读调引擎。
- **自检一律用 `/d/opcua_venv/Scripts/python.exe`**（系统 Python 无 openpyxl）。
- **SQL/注释类改动要有证明**：SQL 用文本逐字比对 + 值级比对；纯注释改动用「剥离注释与 docstring 后 AST dump 对比」。
- **`SHEET_SPECS` 从未定义**（注释曾误导，已修正）；扩展 sheet 真实入口是 `build_sheet_specs()` + `BUILDERS` 注册表。
- **心跳补点无白名单过滤**：任何「删除点位」方案必须同时清缓存，否则持续产生垃圾行。
- **虚假位号测试安全**（不污染历史库），卡片 `--`+红框 Bad 属正确结果，测完复原。
- **本仓库调研不要派 Explore 子代理**（曾卡住不返回），直接 Bash/Read 更快。

## 17. 电机测点表双击同步工具（2026-11-19）

项目根 `同步电机测点表.bat`（菜单 1预览/2正式/0退出）+ `scripts/import_motor_table.py`。**表格即真相源**：`motors.json` 由表格重建、覆盖前自动备份 `config/history/`；周报只读 motors.json，**改表后必须跑一次导入才生效**。用户定调「点位清单我自己加，你只提醒」→ `sync_points()` 换成只读 `check_new_points()`（`--check-points`），发现未登记位号只打印 `[HAS_NEW_POINTS]` 标记，bat 据此弹提醒；**脚本绝不写点位清单**（hash 前后一致验证）。当前 20 个电机位号已全在「磺化」sheet。

bat 踩坑速记：含中文/反斜杠的 bat 一律 Write UTF-8 → `iconv -f UTF-8 -t GBK | sed 's/$/\r/'` 落盘（**禁 printf 直写**，路径被转义成 `C://`）；`call :RUN` 必须带完整脚本路径；子程序内别提前 `del` 日志（后续 `findstr` 标记检不到）；测 findstr 逻辑写独立 GBK bat 在 cmd 跑（Git Bash 塞引号参数假阴性）；COM 建 .lnk 被安全策略拦且用户不要桌面文件，只留项目根 bat。

## 18. P1-1 导出/查询性能治理（2026-12-03 落地，2026-12-06 用户验收通过）

**导出**：看板「📥 导出 Excel」改为**前端本地生成**（`_downloadXlsMulti` SpreadsheetML + `_bucketGridNum` 桶对齐，单位走 UNIT_MAP），数据源=画面查询结果 `lastQueryData`（所见即所得）。`/api/v1/history/export` 旧端点仍在但零调用，观察期后删（-120 行）。画图与导出解耦：`_decimateForDraw` 抽稀 ≤5万/条数画图防主线程冻结，导出用全量。

**护栏**：`_guard_window_points` 三道闸（interval=0 窗口≤24h / 单序列≤30万桶 / 总点数≤100万），参数 `QUERY_MAX_*` 三项在 .env 可调，`/api/v1/config/nodes` 下发 limits，前端 updateEstimate 联动标红。上限依据「浏览器接得住」（JSON ~55B/点）而非「SQLite 查得动」。

**查询提速四刀**：`HistoryDB.read_history_many` 并行（线程池+独立只读连接+gather，先统一 flush）、删 `_sample_data` 冗余二次采样、GZipMiddleware、前端画图降采样。

**护栏最终定版（2026-12-03 下午，用户拍板）**：两个入口（主面板采样/实时卡片原始）**一律按真实数据量检测**，删光理论估算——`HistoryDB.count_rows_many()` 并行计数（interval>0 用 `COUNT(DISTINCT bucket)` 与查询同口径，interval<=0 用 `COUNT(*)`，8线程 0.6s），单点>30万或总量>100万 **400 硬拒绝**。起因：酸化19点查询4分30秒，实测服务端仅6秒（大头在浏览器51.9MB JSON），且采样查询护栏一直用 `span/interval` 理论估算（连续3次失真）。超限查询实测 108ms 秒拒。前端 updateEstimate 只作"理论量级"提示，不断言会被拒。

**踩坑硬教训**：① 改完服务端代码必须 `nssm restart OPCUABridge`（进程 12/2 启动 / 代码 12/3 修改的错位导致误判优化无效；排障先对比进程启动时间 vs 代码 mtime）；② 时间入参格式约定要统一——`_bucketGridNum` 曾对已补秒的 ISO 再拼 ':00' → NaN → 导出空表（已修：直接 `new Date(startStr)`）；`_faultBucketGrid` 传的是未补秒格式，改动时留意两条链路格式不同；③ nssm restart 后 /health 503 属正常（OPC 重连中），用 /metrics 探活；④ **看到单测 FAIL 先核对测试期望**，本次4个 FAIL 全是期望值算错（真实 COUNT 比理论估算准），代码没错别乱改；⑤ 排障先实测分段耗时再下结论——我曾臆测"护栏串行COUNT是4分30秒瓶颈"，实测0.14s 直接推翻。

**工作方式（用户明确要求）**：不要再指挥用户干活（强刷/重启/你测一下），浏览器扩展已装，验证全部自己操作。自检页 fetch 真实 API 后把结果写 `document.title` 读取（后台窗口截图无渲染帧）；测试令牌用 `create_access_token({'sub':'admin'})` 签发（users.db 实名 admin/ope1/ope2，selftest 会被 401）；令牌/自检页用完即删。
