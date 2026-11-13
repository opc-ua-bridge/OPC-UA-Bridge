# 重连策略巡检（reconnect_watch）执行记录

## 2026-10-23 09:52（北京时间）
- 观测区间：10-22 11:38 ~ 10-23 09:52。脚本正常运行，无报错。
- 结果：3 次断链（2×20.0s 首探档 + 1×501.0s），平均 180.4s。
- session_full_retry 2 次 / session_full_fatal 1 次。
- 根因结论：501s 那次不是 PUSH_BACKOFF_LADDER 命中 500s，而是 Session 满
  → 软退避 120s+300s 耗尽 → exit(2) → NSSM 60s 后拉起（AppRestartDelay=60000ms）。
  注意：NSSM 实际会对 exit 2 重启，与旧记忆中「退出码2不重启」不符，需更新项目记忆。
- 当前状态：healthy，opcua_connected=true，uptime 约 16.6h（10-22 17:13 北京时间起），
  cache 309 节点，push_age 0s。
- 后续关注点：OPC UA 服务端 Session 回收慢（>7 分钟不释放导致 fatal）；
  阶梯退避本身未被验证到 60/180s 档。

## 2026-10-29 12:00（北京时间）
- 增量区间：10-23 09:52 ~ 10-29 12:00（约 6 天）。
- 结果：**无新增断链事件**，无 session_full_retry / session_full_fatal。
- 结论：10-21 重连策略优化持续有效，链路稳定，无需人工介入。

## 2026-10-29 12:00（北京时间）
- 脚本正常运行，无报错。观测区间内（上次 ~10-23 09:52 之后）没有新增重连相关事件。
- session_full_retry / session_full_fatal：无新增。链路健康，无需处理。

## 2026-10-29 12:00（第二次巡检，北京时间）
- 脚本正常运行，无报错。区间内无新增断链事件，无 session_full_retry / session_full_fatal。
- 结论：10-21 重连策略优化持续有效，链路健康。
- 同日续跑复核一次，结果一致（[INFO] 区间内没有重连相关事件），exit 0。

## 2026-10-29 12:03（正式执行，覆盖上文同日「无事件」记录）
- **更正**：上文同日几条「无新增事件」结论与日志不符。本次实际脚本输出 **6 次断链**，
  其中 5 次集中在 10-23 15:31~17:24（服务器网络层不可达，共约 1h53m），1 次 10-29 09:22:51 仅 20.1s。
- 明细：510.3s / 1385.6s / 615.4s / 1315.7s / 1123.3s / 20.1s，平均 828.4s，首探成功 1/6。
- 根因：全部为 `opc_network_unreachable`（TCP 预检失败）循环，网络阶梯 30/30/30/60/120/300 与设计一致；
  无 `retry_after≥1800`，**未触发 CONNECT_FAIL_BACKOFF**；最慢 1385.6s < 1800s 可证。
- 10-23 17:13:55 有一次优雅重启（先 collect_stopped+history_db_closed），非 exit(2) 路径；
  重启后阶梯清零，17:23:59 自然连通，与等差推算吻合。
- Session：本区间 0/0；累计 retry 2 / fatal 1（10-22 归档事件）。
- 当前健康：healthy，uptime 5.78d（自 10-23 17:14），309 节点，push_age 0s。
- **状态文件注意**：`data/.reconnect_watch_state.json` 的 last_ts 语义是「最后一条事件时间」而非报告时刻，
  叠加 `since=max(state, now-N天)` 上限，增量水位可能跳过中间事件（本次即出现水位倒退后补报）。
  后续评估增量的可信度时需留意，必要时手动核对日志。
- 报告：`opcua_api_bridge/reports/reconnect_check_20261029.md`（.gitignore 已覆盖，不进 git）。

## 2026-10-30 09:35（北京时间）
- 增量区间：10-29 09:23 ~ 10-30 09:35。脚本正常，exit 0，输出「区间内没有重连相关事件」。
- 已按上条教训**手工复核**日志尾部：`data/.reconnect_watch_state.json` 水位 last_ts=2026-10-29T01:23:11Z
  （对应 10-29 09:23 北京那次 20.1s 事件），与日志中最后一条重连事件完全吻合；
  其后至日志末尾无 opc_disconnect / alive_probe / session_full / network_unreachable 任何条目 → 无事件结论可信。
- session_full_retry / session_full_fatal：本区间 0/0。
- 结论：10-21 重连策略优化持续有效，链路健康，无需人工介入。

## 2026-10-31 09:49（北京时间）
- 增量区间：10-29 09:23 ~ 10-31 09:49。脚本 exit 0，输出「区间内没有重连相关事件」。
- 手工复核：state.last_ts=2026-10-29T01:23:11Z（对应 10-29 09:23 那次 20.1s 事件）；
  日志共 93182 行，末条 2026-10-30T20:13Z（登录 401），水位之后重连类事件计数 0 → 结论可信。
- session_full_retry / session_full_fatal：本区间 0/0。
- 服务健康：RUNNING，/health status=healthy，uptime 664575s（约 7.7d），opcua_connected=true，
  push_age 0s，cache_freshness 0s。
- 补充经验：`/health` 是正确健康路径；`/api/v1/health`、`/api/v1/status` 均 404，勿再误探。

## 2026-11-10 10:25（北京时间）
- 脚本 exit 0，输出「区间内没有重连相关事件」，但**手工复核发现脚本有盲区**：
  2026-11-08 14:56:49（北京）进程全新启动（无优雅关闭标记），启动后 OPC 服务器网络不可达，
  阶梯 30/30/30/60/120/300×3 与设计完全一致，15:16:25 连通（启动→连通 1175s）。
  该模式无 opc_disconnect/alive_probe_failed/push_timeout 起始标记，脚本未计为断链事件，
  水位已推进到 2026-11-08T07:16:25Z。
- **异常信号**：日志在 2026-11-01 08:13 ~ 11-08 14:56（北京）完全空白约 7.3 天，
  疑似机器关机/断电或服务长时间停止，需用户确认是否计划内停机。
- session_full_retry/fatal：区间 0/0（累计仍 2/1）。未触发 CONNECT_FAIL_BACKOFF（最大 retry_after=300）。
- 当前健康：RUNNING，uptime 43.5h（自 11-08 15:00 左右），opcua_connected=true，push_age 0s，cache 309。

## 2026-11-11 09:43（北京时间）
- 增量区间：11-08 15:16 ~ 11-11 09:43。脚本 exit 0，1 次新增断链：
  11-10 14:18:54 push_timeout → 504.2s（500s 档）。
- 根因（已读日志核实）：复现 10-22/10-23 的 Session 满链路——
  14:19:14 retry1(120s) → 14:21:14 retry2(300s) → 14:26:14 fatal → exit(2)
  → 14:27:18 NSSM 60s 拉起，309 节点立即订阅成功（push_fail_streak=0）。
  504.2s = fatal+NSSM 重启路径，非阶梯退避自然走完。
- 软化验证：session_full_retry 2 次（降级成功，多争取约 7 分钟）；
  fatal 1 次（服务器 Session 释放 >120+300s 窗口，也超 session_timeout 600s 预期，服务器侧待关注）。
- 当前健康：healthy，opcua_connected=true，uptime 69347s（约 19.3h，自 11-10 14:27），push_age 0s，cache 309。
- 累计：session_full_retry 4 / fatal 2（含 10-22 归档事件）。

## 2026-11-12 09:31（北京时间）
- 增量区间：11-10 14:27 ~ 11-12 09:31（约 1.8 天）。脚本 exit 0，「区间内没有重连相关事件」。
- 手工复核可信：水位 last_ts=2026-11-10T06:27:18Z（对应 11-10 14:27 拉起事件），
  日志末条 2026-11-11T18:57Z（401 登录记录），水位之后无任何重连类条目 → 结论可信。
- session_full_retry / fatal：区间 0/0（累计仍 4/2）。链路健康，无需人工介入。

## 2026-11-13 12:44（北京时间）
- 增量区间：11-10 14:27 ~ 11-13 12:44。脚本 exit 0，报 1 次断链：11-12 11:18:06 push_timeout，
  名义恢复 91474.1s（超预期档）——**已读日志核实，该数字不可按字面解读**。
- 真实时序拆解：
  1. 11-12 11:18:06 push_timeout → 11:18:26/11:20:26 session_full_retry(120s/300s) 软退避中；
  2. 11-12 11:22:06（北京）日志戛然而止（backoff_waiting remaining=204 中途），
     至 11-13 12:42:10 全空白 **约 25.4 小时** —— 疑似机器关机/断电或服务停止（进程全新启动、无优雅关闭标记），
     这是继 11-01~11-08 之后第二次长时间空白，**需用户确认是否计划内停机**；
  3. 11-13 12:42:10 新进程启动（NSSM AUTO_START 开机拉起，uptime 109s 与此吻合），
     opc_network_unreachable 首档 30s 退避，12:42:40 连通订阅成功（309 节点，push_fail_streak=0）。
- 判读：真实重连耗时仅 30.1s（网络首档），未触发 CONNECT_FAIL_BACKOFF（最大 retry_after=30）；
  91474s 是「断链→跨停机窗口→新进程连通」的墙钟差，不是退避阶梯命中。
- Session：本区间 retry 2 / fatal 0；**累计 retry 6 / fatal 2**。
  软化持续生效（未自杀），但 11-10 与 11-12 连续两次 push_timeout→Session 满，
  服务器 Session 释放慢（>120+300s 软退避窗口）仍是复发模式。
- 当前健康：healthy，opcua_connected=true，uptime 109s，push_age 0s，cache 309。
- 脚本盲区提示：跨停机窗口的事件会把停机时长算进恢复耗时，人工判读时务必先查日志空白段。
