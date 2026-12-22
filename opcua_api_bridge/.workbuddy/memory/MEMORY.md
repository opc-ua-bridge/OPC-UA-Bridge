# OPC-UA-Bridge 项目长期记忆

## 版本与备份
- 冻结机制已废除：成功版本直接在原文件改，动手前先备份到项目根 `_backups/`（跨项目规则9/10）。旧冻结对象快照在 `_backups/20261203_cleanup/`。
- 活跃版本 `src/api/main_v1_8.py` + `dashboard_v4.html`；`main.py` 别名指向 `main_v1_8:app`；Dockerfile/NSSM 均用 v1_8。**2026-12-22 看板增补「⛶ 全屏」**：实时卡片区投屏（requestFullscreen + .fs-mode 卡片放大），右上角按钮/ESC 退出，改前端刷新即生效。
- 备份统一化：所有备份放项目根 `_backups/`（按类别子文件夹+README.txt），禁散落 .bak，删除前先备份。
- **2026-12-22 新增用户工具**：`scripts/gen_secret_key.py` + `生成密钥.bat`（双击生成 SECRET_KEY 自动写入 .env，零依赖）；`scripts/user_admin.py`（账号应急后门）；`scripts/env_crypto.py`（.env⇄.env.enc 加解密）。
- **配置判据优先级（2026-12-19 审查定）**：NSSM 注册表 `AppParameters` > 源码 import 链 > 实际文件存在性 > 记忆文字。现网实测：`main_v1_8:app --host 0.0.0.0`、`main.py` 转发 v1_8（非 v1_7）、客户端 `client_v1_7.py`、服务脚本仅 `install_service_v1_8.ps1`。
- **服务验证四层递进（2026-12-22 定）**：① Get-Service Running → ② `netstat` 看 **0.0.0.0**:8000 LISTENING（127.0.0.1 则局域网永远不通）→ ③ `/health` 业务字段 → ④ 跨设备实测（手机连服务器同一 WiFi 访问 `http://<服务器IP>:8000/dashboard`）。**AI 无第④层实测不得断言"局域网已可用"**。修复配置后的重启一律 `tools\nssm.exe restart`（Paused 节流态 Start-Service 使不动）。
- **AI 受控环境跑 PS 脚本**：`powershell.exe -ExecutionPolicy Bypass -Command "& '绝对路径' -全参数"`（`$PSScriptRoot` 在 -File 嵌套下可能为空，脚本已加兜底但显式传参仍首选）；PS 一律走 PowerShell 工具，不从 Bash 直调。
- **唯一记忆目录（用户硬规则，反复强调）**：OPC 项目**只允许一个地方放日志和 MEMORY**，就是本目录 `opcua_api_bridge/.workbuddy/memory/`。**若 MEMORY 太大，可拆成 `MEMORY.md`/`MEMORY1.md`/`MEMORY2.md`……但必须全放在这一个文件夹里，绝不建第二个 memory 目录，也不用指针变相保留第二处。** 原外层 `OPC-UA-Bridge/.workbuddy/memory/` 已于 2026-12-19 全部迁入本目录并删除（41 日志 + MEMORY + automations）；其 MEMORY 的有用知识以 `MEMORY_历史经验存档.md` 留在本目录（配置/版本类过时勿用，经验教训/铁律/方法论仍有效）。完整原件另备份在 `_backups/20261219_外层memory归档/`。冲突日志改名 `2026-10-12_外层.md` / `2026-12-03_外层.md`。
- **2026-12-22 起新增 `2026-12-22.md`（真机测试整改日全账）**：当日 SKILL v1.2.1→v1.7.1 六个版本、仓库 8 个 commit 的完整记录与教训清单。

## 电机测点与清单（唯一真相源）
- 唯一真相源 `config/电机测点表.xlsx` → `scripts/import_motor_table.py` 生成 `config/motors.json` v2（每台带 points）；**motors.json 禁止手改**。空格=无测点，列可增减换序，额定电流必填。
- `motor_config.py` 兼容 v1/v2，保留旧6函数签名，新增 `motor_points/points_by_kind/nodes_by_kind/nameplate`；中文测点反查依赖 `load_motor_config()` 返回带 `kinds`。
- 语义约定：测点表"转速（搅拌）"ZZT_* 是**搅拌转速**非电机轴转速，展示名统一"搅拌转速"，不得用铭牌额定转速 1480 r/min 作基线/阈值，走相对自身 ±5%/±10%。`points_by_kind()` 同时接受"转速"/"搅拌转速"。
- 当前 23 台电机（05A102~111 + 06R11M10~06R17M10 + 06R41M10~46M10）以 `config/电机测点表.xlsx` 为真相源；真机电流有数据，06R* 无数据。频率/振动/温度无历史表。新测点须先进 `config/点位清单.xlsx` 并看板点一次「点位同步」才有历史表；`import_motor_table.py` 的 `--check-points` 只读检查/提醒未登记位号，绝不写点位清单，也不代替同步。
- `naming_rules.json` 已补 `振动=[VT,VIT,VBT,VM]`、`频率=[FREQ,HZ,FQI]`（避开 FIT）、`desc` 角色。
- 阈值独立在 `config/health_thresholds.json`（导入脚本不覆盖）：转速相对漂移 5%/10%、频率 50Hz 偏差 0.2/0.5Hz、振动 ISO10816 2.8/7.1 mm/s RMS、温度 80/95℃，均标"经验值待现场校准"；无数据测点自动跳过不改电流评级。`judge`=`judge_current` 别名，`build_html` 调 `judge_all`。

## 判据口径（用户逐条确认）
- 电流漂移=后段月均 vs 前段月均（≥4月取各2月），文案写明具体月份；波动/负载/峭度趋势保留；**故障报警判据已删**。启停优先 YL 0→1 跳变，无数据回退电流反推，title 标来源。测点表已加"运行信号"列（`YL_05A102.PV`），`KIND_MAP` 有 `"运行信号":("run","",["YL"])`；YL 尚未落库，OPC 恢复后自动切 YL 口径。
- **双判据**：频率/振动/温度既比标准（绝对阈值=安全底线）也固化基线跟自己比（相对漂移=走势预警）。5 测点全部固化基线、全部参与漂移判级。
- **有效数据只认运行态稳态**：心跳值算有效、停机值不算；开停机电机级判定：有 YL 用 YL，无 YL 电流反推，都无 value>0 兜底。物理测点聚合 SQL 必须 `WHERE value>0`（转速约40%是0，曾整月全0/-值把基线147拉到-0.4致10台假漂移 -100%）。
- **固化门槛**：电流/振动 ≥50万点、频率/转速/温度 ≥5万点，稳态自然日 ≥10 天（可断续）。跨月≥2 取最早两月均值固化，<2 达标用累积期均值。脚本 `scripts/motor_auto_baseline.py --apply` 每日定时，已 fixed 跳过。
- **漂移计算**：现值只取基线窗口外数据，≤2月取全部均值、>2月取最近2月均值；无窗口外数据标"基线已建立，下期起判"。
- **电流波动稳健双判据**：MAD（3×1.4826×MAD，日均值级）剔工况离群日 + 负值收窄四档（-20% 起异常，提示断轴/信号卡滞）；漂移用 abs 双向。
- **5 分钟运行确认**：电流>1A 或 YL=1 连续满 5 分钟才算稳态样本，中断重新计时；宁丢数据保稳态。**窗口精确到日**：window_end=锁定日，同月剩余天数参与漂移判定，旧月粒度兼容。
- `load_baseline` 已加 mtime 自动重读，每日固化/看板重置写盘后免重启生效。10 台已按新口径重算（2026-12-05 16:38 --apply --force），旧基线在 history 栈可撤销；备份 `_backups/20261205_auto_baseline/`。

## 看板与服务
- 看板「🔧 电机预测性维护」三按钮：同步测点表（上传→预览diff→确认）/生成健康度报告（后台任务+轮询）/打开下载报告。服务层 `scripts/motor_health_service.py`（`apply_preview` 备份+原子写+校验+审计），8 端点 `/api/v1/motor/*` 在 main_v1_8。报告在线打开用 `?token=`（`get_current_user_report_view`），下载走 authFetch blob，上传用 FormData。
- **性能红线**：单台历史表约1000万行，全表聚合单台约14s，报告生成必须每台独立只读连接 + `ThreadPoolExecutor(8)` 并发（实测62.5s），重活放线程池不占事件循环。定位=健康评估+早期预警，非真正 RUL 预测。看板转义用 `esc(s)`；`HTTPException(code,msg,detail=msg)` 会 TypeError，只传 `(code,detail)`。
- 仪表描述列：API `/api/v1/config/nodes` 每节点带 desc，V4 卡片/故障搜索支持「位号或描述」。搜索历史在 `users.db` 的 `search_history`（username+keyword 主键、hit_count 累加），API `GET/POST/DELETE /api/v1/search-history` + `DELETE /all`，隔离键 `get_current_user()["username"]`。
- **改 Python 源码后必须重启 NSSM 服务才生效**："改了没生效"先查进程启动时间 vs 文件 mtime。看板生成报告在服务进程内执行，改 weekly/service 等被 main_v1_8 import 的模块后必须重启；独立脚本无需重启。所有后端改动合并成一次重启。
- **只改前端（.html/.js/.css）= 刷新即生效，绝不重启服务**：2026-12-07 连重启4次致 OPC Session 回收慢（5~10min）、僵尸会话占满报 `BadTooManySessions`、反复断链。
- **`.env` 新增字段必须同步 `src/config/settings.py` 的 Settings 声明**：pydantic-settings `extra_forbidden`，未声明键→启动 ValidationError→NSSM 显示 **PAUSED**（非 Failed）、无 python 进程。2026-12-05 因 WECOM_WEBHOOK_KEY 未声明致中断约2min，已补 `WECOM_WEBHOOK_KEY: str|None = None`。服务 PAUSED 无进程时第一动作看 `logs/bridge_stderr.log` 尾部 ValidationError，重启前本地跑 `from src.config.settings import settings` 预检。
- 服务名 `OPCUABridge`（NSSM，`D:\Tools\nssm.exe`）。`/health` 返回 503 在 OPC 断链时是正常退避，非故障；看 stderr 无新错误 + `Application startup complete` 即正常。
- **OPC 会话满：永不自杀、无限慢重试**（client_v1_7.py，提交 a1a52ba）：前2次软重试 120/300s → `SESSION_FULL_SLOW_RETRY=300s` 无限慢重试（session_timeout 一半），进程保活永不退出；孤儿最迟600s释放，恢复上界900s。根因=session_timeout 600s × NSSM AppRestartDelay 60s 无条件重启 × 连续重启留孤儿=重启风暴。与推送/网络退避不重叠，连接成功清零。该改动待一次重启生效（与后端改动合并，勿单独重启）。NSSM 策略以 `nssm get <svc> AppRestartDelay` 实测为准，不信旧注释。

## 导出与通用约定
- 历史导出是 **CSV**（前端 `exportData()` 字符串拼接+UTF-8 BOM），非 xlsx（无104万行限制）。断链统一留空白行不剔除；导出起始桶 gMinB=0，行数用网格真实长度。
- 导报表优先走看板已集成 `exportData()`；看板没有才从 SQLite（`data/history.db`，表名哈希式 `h_ns_eq_1_sc_s_eq_XXX_dot_PV`，用 `find_table()` 短名→点号替换→后缀 LIKE 反查，不能按点位名直接 LIKE）。`/api/v1/history/query` interval=0 时 display_name=位号、unit 空，前端 UNIT_MAP 对 IIAS_* 电流点补 "(A)"。
- 看板登录凭据直接自用：admin / `<见.env>`（未绑TOTP，直接JWT）；`.env` 的 DASHBOARD_USERNAME/PASSWORD 是过期 bootstrap 凭据。复用脚本 `D:\WorkBuddy\Claw\dashboard_export.py`（改 NODE/START/END/OUT）。连续5次失败锁300秒。位号/描述反查 `config/点位清单.xlsx` 描述列。
- **JS「不包含」必须写 `indexOf(q) < 0`，禁止 `!str.indexOf(q)`**（-1 是 truthy，取反恒 false 致筛选失效）。
- **规则缓存坑**：`sync_nodes_v2.RULES` import 时加载一次，写 `naming_rules.json` 后必须 `S.RULES = S.load_rules()`，否则当次 apply 用旧规则。点位同步新前缀 `POST /api/v1/nodes/sync/register-kinds` + `web_node_sync.register_kinds()`，预览列输入框，未命名禁止 apply，已登记类型自动沿用（YL 已登记"运行信号"）。
- **换厂待办随项目改动同步（跨项目规则13）**：`docs/换厂同步项目代办.md` 只写 git pull 后仍需现场做的事，能从 git 还原的不写；新增/改动文件逐个问"含本厂数据吗？新厂 pull 后直接用会不会错？"（曾漏判 motor_baseline.json）。**删除后不留空文件夹（跨项目规则12）**：清空后连空目录一起删，代码 mkdir(exist_ok=True) 会重建，清理后 `find . -type d -empty` 扫一遍。

## 敏感信息铁律（2026-12-19 从外层 §8.1 补回，曾丢失；已升格为跨项目规则 16）
- **除 `.env` 外任何地方不得明文体现 OPC 服务器信息**：地址、端口、网段一律打码。必须提及时写 `opc.tcp://***`；端口与 IP 同等敏感，网段写法同样禁止。
- **凭据铁律**：除 `.env` 外任何地方不得出现密码字面量（含注释、示例、记忆、文档、README、HTML）。Tailscale 域名/邮箱/IP 也用 `<域名>`/`<邮箱>`/`<IP>` 占位。
- **推送前必须扫描**（跨项目规则 16）：git push 前对暂存内容和提交信息 grep 全部敏感模式，零明文才推。描述脱敏过程的日志本身也不能写敏感原文。
- **写入记忆/日志时先自检**：新增内容若含真实地址/密码/IP，必须脱敏后再写。此铁律曾因 11-17 记忆迁移丢失，导致 11 月后日志写满真实地址，2026-12-19 全仓脱敏 + filter-repo 重写历史才补回。
- **GitHub 权限认知**：权限是仓库级非文件/历史级，Read 角色 = clone 全部历史 = 看得到所有敏感信息。要让人看不到敏感只能靠脱敏（当前文件 + 历史），不能靠权限。

## 换厂首登流程（2026-12-19 定稿）
- 换厂 A：users.db 不拷，users 表为空时自动引导建 admin（.env 的 DASHBOARD_USERNAME/PASSWORD），**出厂密码约定 000000，must_change_pw 置 1** → 用户首次登录看板自动弹出账号设置页改密 + 提示绑定 TOTP（扫码）。改密后标记自动清除。
- 换机 B：users.db 必须从备份恢复，账号原样保留。
- 引导逻辑在 `src/auth/users.py init_user_db()`；该改动只影响 users 表为空路径，生产（users 表非空）行为零差异，待下次合并重启生效。软强制=前端弹窗+警示条；硬拦截（API 403）未做，需要再加中间件。

## 关键配置随 git 分发（2026-12-19 用户定，仓库已公开）
- **点位清单.xlsx、电机测点表.xlsx、点位清单_空白模板.xlsx、naming_rules.json、health_thresholds.json 等"用户必须拿到的东西"全部 tracked 在 git 里，公开仓库任何人 pull 即得**（已核实 tracked、未被 ignore）。
- 用户拿到的是**结构模板 + 本厂示例**；换厂现场按 SKILL 的「点位与电机适配指南」改成本厂内容（列名/后缀/故障语义/前缀每家不同，表头列名是唯一语义入口，认列名不认列号，认不出 PV 硬失败）。
- SKILL 路由：用户问"故障不叫 ERR / 实时值不叫 PV / 前缀不一样 / 怎么加点位电机" → 读 `references/点位与电机适配指南.md`。

## 失败经验
- Windows PowerShell 5.1 读 UTF-8 无 BOM 的 `.ps1` 按 ANSI 解码致中文注释乱码、引号解析报"字符串缺少终止符"：`.ps1` 用纯 ASCII 文案或 UTF-8 with BOM。
- 派生 ERR 位号曾写 `pv_short[:-4]` 硬截".PV"把 `IIAS_05A102.PV` 截成 `IIAS_05A10.ERR`：截后缀必须 `[:-len(suffix)]`，禁手写字符数。
- 中文文件名 MSYS bash 直传不可靠（cp 报 No such file）：批量中文文件操作用 Python pathlib/shutil。
- 服务日志轮转：NSSM 运行中 open('w') 截断产生 NTFS 空洞（du 虚涨），正确顺序=nssm stop → 截断 → start。
- `points_by_kind` 中文反查依赖 `load_motor_config()` 返回带 `kinds`，改造 loader 漏返回会静默空列表。
- 物理量 0/负值通常是停机/无效，直接平均会造成假故障（见判据口径 WHERE value>0）。
- 看板源码泄露修复：JS 注释禁写字面量 script 结束标签。2026-12-07 详见当日日志：故障查询并行化4.3倍、XSS/公式注入/上传校验安全整改。
