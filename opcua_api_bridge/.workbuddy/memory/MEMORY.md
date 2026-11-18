# OPC-UA-Bridge 项目长期记忆

## 版本与冻结

- 冻结成功版本：`src/api/main_v1_6.py`、`dashboard_v3.html`、`reporter/web_report.py`、`src/opcua_client/client.py`。用户确认“成功/测试成功”后不要直接改，先复制新版本。
- 当前活跃版本：`src/api/main_v1_7.py` + `dashboard_v4.html`；`src/api/main.py` 只是稳定别名，指向 `main_v1_7:app`。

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
