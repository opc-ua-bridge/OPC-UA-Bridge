# OPC-UA-Bridge 项目长期记忆

## 版本与备份（2026-12-03 冻结机制已废除）

- **冻结机制已废除**（用户明确）：成功版本不再复制 file_v2 / 冻结不动，**直接在原文件上改，动手前先备份到项目根 `_backups/`**（跨项目 MEMORY.md 规则 10/16）。
- 旧冻结对象已处置：`main_v1_5/6/7.py`、`reporter/web_report.py` 等已删除，快照在 `_backups/20261203_cleanup/{rollback,frozen_versions}/`；`dashboard_v3.html` 已删，快照在 `frozen_versions/`；`src/opcua_client/client.py` 仍在项目内（后续改动前照常备份即可）。
- 当前活跃版本：`src/api/main_v1_8.py` + `dashboard_v4.html`；`src/api/main.py` 稳定别名指向 `main_v1_8:app`；Dockerfile/NSSM 均用 v1_8。

## P2 全量优化（2026-11-17）

- 12 项 P2 已全部实施，详见 `docs/换厂同步项目代办.md`。
- 电机清单唯一来源是 `config/motors.json`，加载器 `scripts/motor_config.py`；5 个电机脚本不再硬编码 10 台。新增/删减电机只改 `motors` 数组；编号不固定，位号可显式写 `node_id` 或由 `node.template` 生成；铭牌参数在 `defaults` / 单机覆盖。
- Windows 服务部署用 `install_service.ps1`：幂等注册 / 更新 `OPCUABridge` + `OPCUAScheduler`，不改已有非 NSSM 服务；`AppParameters` 直接写注册表，避开 `nssm set` 引号转义坑。
- 安全策略字段（`.env`）：`OPCUA_SECURITY_POLICY/MODE/CERT_PATH/KEY_PATH`。同构厂留空 = None；填策略必须给证书和私钥，否则明确报错，不再静默失效。
- 指标统一在 `src/monitoring/metrics.py` 声明，`get_or_create()` 复用同名对象；`client_v1_7.py` 不再从冻结 `client.py` 借指标，包入口惰性导入避免提前注册。
- `web_node_sync.py` 临时校验文件使用 `config/nodes.sync_tmp.py`（标准 `.py` 后缀），不再用 `.py.pending`。
- `dashboard_v4.html` 不用原生 `alert/confirm/prompt`，统一用页面内 Promise 弹窗。
- Docker 仅作实验性验证；生产换厂仍用 NSSM。

## 电机测点表驱动（2026-11-17 下午，取代 P2-17 的电机清单口径）

- 电机侧唯一真相源改为 `config/电机测点表.xlsx`：`scripts/import_motor_table.py` 动态识别表头 → 生成 `config/motors.json` v2（每台带 `points` 字典）。表格没有的电机删除、空格=无测点、列可增减换序、额定电流必填。`motors.json` 由脚本生成，**禁止手改**。
- `motor_config.py` 兼容 v1/v2，保留旧 6 个函数签名/返回不变（旧 4 个电流脚本零改动），新增 `motor_points/points_by_kind/nodes_by_kind/nameplate`；中文测点反查依赖返回值带 `kinds`。
- `motor_health_weekly.py`：电流主分析/`judge_current` 5 条规则逐字不动；新增 `analyze_series`（非电流测点按月时间序列）、`judge_series`/`judge_all`（综合评级·最差胜出），报告加「各测点评级」列与 extra 评级/原因/数据状态列。
- 多测点健康度：阈值在独立文件 `config/health_thresholds.json`（不被导入脚本覆盖），转速相对漂移 5%/10%、频率 50Hz 偏差 0.2/0.5Hz、振动 ISO10816 2.8/7.1 mm/s RMS、轴承温度 80/95℃，均标"经验值待现场校准"；weight 预留不消费。无数据测点自动跳过，不改变电流评级。`judge` 是 `judge_current` 别名，`build_html` 调 `judge_all`。
- 当前表格（2026-11-17 晚）：10 台真机 05A102~05A111，每台仅电流+转速；频率/振动/温度列空、无历史表，故多测点评级暂不触发。
- 新测点位号需先进 `config/点位清单.xlsx` 并看板点一次「点位同步」才有 SQLite 历史表；`--sync-points` 只追加位号到清单，不代替同步。
- `config/naming_rules.json` 已补：`振动=[VT,VIT,VBT,VM]`、`频率=[FREQ,HZ,FQI]`（避开流量 FIT）。
- **语义约定（用户 2026-11-17 明确）**：测点表里的“转速”列（表头已改“转速（搅拌）”，ZZT_* 位号）是**搅拌转速**，不是电机轴转速。导入后展示名统一为“搅拌转速”；不得用铭牌额定转速（1480 r/min）作其基线或阈值，评级仍走相对自身基线 ±5%/±10%。报告铭牌里的“额定转速”已标注“非搅拌转速”。`points_by_kind()` 同时接受“转速”和“搅拌转速”。

## 仪表描述列（2026-11-18）

- 点位清单表头现为 `序号/仪表实时值/仪表单位/仪表描述/仪表故障信号`；`naming_rules.json` 新增 `desc` 角色，`sync_nodes_v2.py` 生成 `DESCRIPTIONS` + `desc_of()`（ERR 反查 PV 描述），API `/api/v1/config/nodes` 每节点带 `desc`，V4 卡片显示描述且卡片/故障搜索均支持「位号或描述」。空白模板表头已同步。改 `main_v1_7.py` 后需重启 OPCUABridge；纯 nodes.py 元数据变化且订阅零增删时无需重连 OPC。
- **JS 判断「不包含」必须写 `indexOf(q) < 0`，禁止 `!str.indexOf(q)`**：`-1` 是 truthy，取反恒 false 会让筛选失效（本次卡片/故障搜索全部点位保留，用户实测发现）。
- 搜索历史（2026-11-18）：`users.db` 的 `search_history` 表（username+keyword 主键、hit_count 累加、updated_at 顶最新），API `GET/POST/DELETE /api/v1/search-history` + `DELETE /api/v1/search-history/all`，隔离键取 `get_current_user()["username"]`；V4 搜索框下拉可填入/单删/清空，永久保留无自动淘汰。相关代码在 `src/auth/users.py` + `main_v1_7.py` 用户段后 + `dashboard_v4.html`。

## 失败经验

- Windows PowerShell 5.1 读取 UTF-8 无 BOM 的 `.ps1` 会按 ANSI 解码：中文注释/提示乱码后可能把引号解析坏，报“字符串缺少终止符”。本项目 `.ps1` 统一纯 ASCII 文案，或显式 UTF-8 with BOM。安装脚本已按纯 ASCII 写法通过 Parser 检查。
- 派生 ERR 位号时曾写 `pv_short[:-4]` 硬截「.PV」，把 `IIAS_05A102.PV` 截成 `IIAS_05A10.ERR` 少一位。截后缀必须用 `[:-len(suffix)]`，禁止手写字符数。
- `points_by_kind` 的中文标签反查依赖 `load_motor_config()` 返回里带 `kinds`；改造 loader 时若漏返回 `kinds`，中文入参（如「温度」）会静默返回空列表。
- 转速/温度/振动/频率等物理测点做趋势评级前**必须过滤 `value<=0` 的无效采样**：转速表约 40% 是 0，且曾出现 2026-11 整月全 0/负值（停机/断线），全量均值把基线 147 拉到现值 -0.4，导致 10 台全报 -100% 假漂移。修复为聚合 SQL 加 `WHERE value > 0`（与电流 `value>stop_max` 筛运行段同理），无有效样本则该月不参与。教训：物理量的 0/负值通常是停机/无效，直接平均会造成 -100% 假故障。

## 电机预测性维护看板模块（2026-12-03）

- 看板 `dashboard_v4.html` 新增「🔧 电机预测性维护」面板三按钮：①同步电机测点表（上传→预览diff→确认应用）②生成健康度报告（后台任务+轮询）③打开/下载所有报告。
- 服务层 `scripts/motor_health_service.py`（新建，复用优先不改原脚本）：调 `import_motor_table.read_table` 做上传预览与结构化 diff；`apply_preview` 备份旧 motors.json 到 config/history + 原子写 + 写后校验 + 审计；报告生成调 `motor_health_weekly.analyze_motor/build_html`。8 个端点 `/api/v1/motor/*` 在 `main_v1_8.py`。
- **报告在线打开用 `?token=`**：新标签无法带 Header，新增 `get_current_user_report_view` 依赖兼容 query token 与 Header，校验逻辑与 get_current_user 一致。下载走 authFetch blob，上传用 FormData（绕开 authFetch 默认 JSON Content-Type）。
- **性能红线**：单台电机历史表约 1000 万行，`analyze_motor` 全表聚合单台约 14s，10 台串行 140s+。服务层 `generate_report` 必须每台独立只读连接 + `ThreadPoolExecutor(8)` 并发（判据函数一行不改），实测 62.5s。所有重活放线程池，不占 uvicorn 事件循环。
- 定位边界：10 台仅电流+搅拌转速，无振动/温度/故障样本 → 是健康评估+早期预警，非真正 RUL 预测。阈值 `health_thresholds.json` 非电流测点仍标"经验值待现场校准"。
- 看板转义函数是 `esc(s)`（不是 escapeHtml）；`HTTPException(code, msg, detail=msg)` 会 TypeError，只传 `(code, detail)`。

## 判据口径与点位同步命名（2026-12-03 晚）

- 电机健康报告判据（用户逐条确认）：电流漂移=后段月均 vs 前段月均（≥4月取各2月），文案必须写明具体月份；波动/负载/峭度趋势保留；**故障报警判据已删**（ERR 采样行数口径不合理，后续多测点都带 ERR 不能逐个统计）。启停优先用 YL 运行信号 0→1 跳变，无数据回退电流反推，title 标来源。
- 电机测点表已加"运行信号"列（G 列 `YL_05A102.PV` 格式），`import_motor_table.KIND_MAP` 有 `"运行信号": ("run","",["YL"])`，输出 `run_short_name`。当前 YL 点位**尚未落库**，等 OPC opc.tcp://*** 恢复订阅后自动切到 YL 口径。
- **规则缓存坑**：`sync_nodes_v2.RULES` 是 import 时加载一次。任何写 `naming_rules.json` 的操作后必须 `S.RULES = S.load_rules()`，否则当次 apply 生成的 nodes.py 用旧规则。
- 点位同步新前缀命名：`POST /api/v1/nodes/sync/register-kinds` + `web_node_sync.register_kinds()`，前端预览列输入框，未命名禁止 apply。已登记类型自动沿用，避免"YL YL"代码重复。YL 已登记为"运行信号"。
- 历史库 `data/history.db` 表名是哈希式 `h_ns_eq_1_sc_s_eq_XXX_dot_PV`，查点位必须用 `find_table()`（短名→点号替换→后缀 LIKE），不能按点位名直接 LIKE。

- **备份统一化（2026-12-03 永久规则）**：所有备份放项目根 `_backups/`（按类别子文件夹+README.txt），禁止散落 .bak；删除前先备份。当次备份：`_backups/20261203_cleanup/`（含每分钟报表与历史 main 的回滚包 rollback/）。
- **中文文件名操作**：MSYS bash 直传中文参数不可靠（cp 报 No such file），批量中文文件操作用 Python pathlib/shutil。
- **服务日志轮转**：NSSM 运行中 open('w') 截断会产生 NTFS 空洞（du 虚涨），正确顺序=先 nssm stop → 截断 → start。

- **删除后不留空文件夹（2026-12-04 永久规则18）**：清空文件夹后连空目录一起删，需要时代码 mkdir(exist_ok=True) 会重建；清理后 `find . -type d -empty` 扫一遍。

- **换厂待办随项目改动同步更新（规则19）**：docs/换厂同步项目代办.md 只写 git pull 后仍需现场做的事；能从 git 还原的不写；项目一有改动就更新（尤其删文件后清掉指向已删文件的条目）。**新增/改动文件逐个问"含本厂数据吗？新厂 pull 后直接用会不会错？"**（2026-12-04 漏判 motor_baseline.json 踩坑）。

## 服务重启与配置一致性（2026-12-05 事故）

- **改 Python 源码后必须重启 NSSM 服务才生效**：uvicorn 常驻进程 import 的模块在内存，改源码不影响运行实例。"改了没生效"第一时间查进程启动时间 vs 文件 mtime，别反复改代码。`importlib.reload(weekly)` 只在电机清单同步时触发。
- **`.env` 新增字段必须同步在 `src/config/settings.py` 的 `Settings` 声明**：pydantic-settings 默认 `extra_forbidden`，任何未声明键 → 启动即 ValidationError → NSSM 服务显示 **PAUSED**（不是 Failed）、无 python 进程。2026-12-05 因 `WECOM_WEBHOOK_KEY` 未声明导致生产服务中断约 2 分钟，已补声明 `WECOM_WEBHOOK_KEY: str | None = None`。
- **服务 PAUSED 且无 python 进程时，第一动作看 `logs/bridge_stderr.log` 尾部 ValidationError**，别绕去查端口/父进程/NSSM 配置。重启前先本地跑 `from src.config.settings import settings` 预检，通了再停服务。
- 服务名 `OPCUABridge`（NSSM，`D:\Tools\nssm.exe`）；`/health` 返回 503 在 OPC 服务器断链时是正常退避状态，非服务故障，看 stderr 无新错误 + `Application startup complete` 即服务正常。

## 基线固化业务口径（2026-12-05 用户确认，必须遵守）

- **双判据，不是二选一**：频率/振动/温度既要跟标准比（绝对阈值=安全底线），**也要固化基线跟自己比**（相对漂移=走势预警、提前预防）。用户原话"这才叫预测性维护"。所以 5 个测点（电流/转速/频率/振动/温度）全部要固化基线，都会参与相对漂移判级。
- **有效数据只认运行态稳态**：所有测点（含频率/温度/转速）只有启动状态的稳态数据才算有效，停机段剔除；心跳值算有效（稳定即稳态），停机值不算。开停机判定电机级：有 YL 用 YL 0/1，无 YL 用电流反推，都无则 value>0 兜底，应用到该电机所有测点。
- **固化门槛**：电流/振动 ≥50 万点、频率/转速/温度 ≥5 万点，且稳态自然日 ≥10 天（可断续）。跨月≥2 取最早两月均值固化；跨月<2 但达标用累积期均值固化。独立脚本+每天定时触发，已 fixed 跳过。
- **漂移计算**：现值只取基线窗口外数据，≤2 月取全部均值、>2 月取最近 2 月均值；无窗口外数据标注"基线已建立，下期起判"。
- **事实**：本地 `history.db` 23 台全无 YL 表（0/23），电流数据止于 2026-11-18，本地验证只能用电流反推；10 台已固化基线（电流 6/7 月、转速 10 月）样本量均超新门槛 6 倍以上，保持 fixed。
- 改前备份 `_backups/20261205_auto_baseline/`。

## 服务进程与缓存边界（2026-12-05 踩坑后固化）

- **看板"生成报告"在服务进程内执行**：改 weekly.py/service.py 等被 main_v1_8 import 的模块后必须重启 OPCUABridge，否则看板生成报告用旧逻辑；独立脚本跑报告无需重启。
- load_baseline 已加 mtime 自动重读：每日自动固化/看板重置写盘后，服务进程免重启即生效。
- **5 分钟运行确认**：电流>1A 或 YL=1 后连续满 5 分钟才算稳态样本，中断重新计时；含电流自身；宁丢数据保稳态。
- **窗口精确到日**：window_end=锁定日，同月剩余天数参与漂移判定；旧基线月粒度兼容。
- **电流波动=稳健双判据**：MAD（3×1.4826×MAD，日均值级）剔工况离群日 + 负值收窄四档（-20% 起步异常，提示断轴/信号卡滞）；漂移用 abs 双向。
- 10 台基线已按新口径重算（2026-12-05 16:38 --apply --force），旧基线在 history 栈可撤销；13 台新电机等数据进来自动走同一套逻辑。

## 前端改动绝不重启服务 + CSV 认知（2026-12-07 用户明确"形成永久记忆"）

- **只改前端文件（`dashboard_v4.html` 等 `.html/.js/.css`）= 浏览器刷新即生效，绝对不要 `nssm restart OPCUABridge`**。2026-12-07 我为加载前端改动连续重启 4 次，OPC UA 服务器 Session 回收慢（5~10 分钟），僵尸会话占满报 `BadTooManySessions`，反复断链、数据中断。用户批评后写入跨项目 MEMORY.md 规则21。
- 只有改 `.py`/配置才需重启，且所有后端改动**合并成一次**重启。动手前先看改动文件清单再决定。
- **历史数据导出是 CSV**（前端 `exportData()` 字符串拼接，UTF-8 BOM），不适用 Excel/xlsx 的 104 万行 Sheet 上限；不要再用旧 Excel 认知误导用户（2026-12-07 犯过并被纠正）。
- 断链在 CSV 中**统一留空白行不剔除**（用户定版：便于看出断链区间）；导出起始桶固定为查询窗口起点（gMinB=0），行数用网格真实长度（不是 points.length）。
- 当日完成详见 `2026-12-07.md`：故障查询并行化 4.3 倍、XSS/公式注入/上传校验/S1-1/S1-2 安全整改、看板源码泄露修复（JS 注释禁写字面量 script 结束标签）。

## 报表导出优先级（2026-12-07 用户明确，永久规则）

- **导报表优先走看板已集成的导出功能**（dashboard_v4 `exportData()`，CSV、UTF-8 BOM）；看板没有对应功能时才直接从 SQLite（`data/history.db`，表名哈希式，用 `find_table()` 反查）调取导出。
- **看板登录凭据直接自用，不要向用户索取/请求允许（用户 2026-12-07 明确）**：用户名 `admin`，密码 `<见.env>`（admin 未绑 TOTP，直接登录即得 JWT）。注意 `.env` 的 DASHBOARD_USERNAME/PASSWORD 是过期的 bootstrap 凭据，别再用。可复用导出脚本 `D:\WorkBuddy\Claw\dashboard_export.py`（登录 → POST /api/v1/history/query interval=0 → 按 exportData 口径落 CSV；跑前改 NODE/START/END/OUT 四个常量）。防爆破：连续 5 次失败锁 300 秒，别盲试密码。
- 位置号/描述反查用 `config/点位清单.xlsx` 的描述列（如"4#磺化釜搅拌电机电流"→`IIAS_05A104.PV`）。
- `/api/v1/history/query` interval=0 模式下 series.display_name 是位号本身、unit 为空；前端 UNIT_MAP 对 IIAS_* 电流点补 "(A)"。

## OPC 会话满处理定版：永不自杀、无限慢重试（2026-12-07 用户明确"记住了"）

- **根因链**：session_timeout=600s（孤儿会话10分钟才回收）× NSSM 实配 AppRestartDelay=60s 无条件重启（与旧注释"不重启"相反，18:19 fatal→18:20 拉起实锤）× 连续重启留 5 个孤儿 = 重启风暴，18:11~18:27 断链 16 分钟。
- **旧逻辑两大缺陷**：① 软重试总窗口 420s < 孤儿 600s 超时，必然 fatal；② fatal 自杀(os._exit(2)) + NSSM 拉起 = 7 分钟/轮风暴。
- **新策略（client_v1_7.py，提交 a1a52ba）**：前 2 次快速软重试 120/300s → SESSION_FULL_SLOW_RETRY=300s 无限慢重试（session_timeout 一半），进程保活永不退出；孤儿最迟 600s 释放，恢复上界 900s 无需人工。AST 验证代码零 os._exit。
- **与其他退避无冲突**：会话满在 connect 阶段，与推送退避(PUSH_BACKOFF_LADDER)/网络退避(NETWORK_BACKOFF_LADDER)/其他连接失败(1800s)互不重叠；连接成功清零 _session_full_retry 逻辑不变。
- **待办**：该改动需一次重启生效——与规则21联动，等下次有后端改动（或用户指定时间）合并重启，勿单独重启。
- **连带教训**：注释与实际配置不符时以实测为准（NSSM 策略要用 `nssm get <svc> AppRestartDelay` 实测，不能信旧注释）。
