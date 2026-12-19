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

## 2026-11-14 09:47（北京时间）
- 增量区间：11-13 12:42 ~ 11-14 09:47。脚本 exit 0，重连明细为空。
- 手工复核：水位已推进到 2026-11-13T11:22:47Z，对应一次**优雅重启**
  （history_db_closed + adaptive_collect_stopped + opcua_bridge_shutdown → 新进程 → 30ms 内 309 节点订阅成功），
  非断链事件。该行 100255 之后至日志末尾（11-14T01:42Z）无任何 opc_disconnect / alive_probe / push_timeout /
  session_full / network_unreachable 条目 → 无事件结论可信。
- Session：区间 0/0（累计 retry 6 / fatal 2，与 11-13 一致）。
- 健康：healthy，uptime 51877s（14.4h，自 11-13 19:22），opcua_connected=true，cache 309，push_age 0s，cache_freshness 0s。
- 结论：10-21 重连策略优化持续有效，链路健康，无需人工介入。

## 2026-11-15 09:47（北京时间）
- 脚本 exit 0，报 1 次未恢复事件：11-14 10:17:09 push_timeout（20s 首探档）→ 至今未恢复。
- 读日志核实：10:15:56 起 alive_probe_failed×2 → push_timeout → TCP 预检 opc_network_unreachable，
  阶梯 30/30/30/60/120→300 封顶，设计完全一致；CONNECT_FAIL_BACKOFF(1800s) 未触发（最大 retry_after=300）。
- **OPC 服务器 opc.tcp://*** 自 11-14 10:17 起持续不可达已约 23.5 小时**（截至 11-15 09:46，
  streak 已 90+，仍在 300s 档循环）。期间 11-14 17:39:38 与 18:18:39（UTC）两次优雅重启（shutdown→starting
  各 3 秒），重启后阶梯清零但依旧不可达——问题在服务器/网络侧，非客户端。
- /health：status=unhealthy，opcua_connected=false，backoff(217s)，uptime 26919s（自 11-14 18:18Z 重启）。
- Session 满：区间 0/0（累计仍 retry 6 / fatal 2）。
- **结论：需人工排查服务器侧**（opc.tcp://*** 长时间宕机或网络中断），客户端退避策略表现正常。

## 2026-11-16 09:38（北京时间）
- 增量区间：11-15 09:46 ~ 11-16 09:38。脚本 exit 0，重连明细为空（无新增断链事件）。
- **手工核实：11-14 10:17 起的持续断链仍未恢复**，已持续约 47.3 小时（截至 11-16 09:37）。
  opc_network_unreachable 累计 932 条，streak=235，仍处 300s 封顶档循环；
  CONNECT_FAIL_BACKOFF(1800s) 仍未触发（最大 retry_after=300）。
- /health：status=unhealthy，opcua_connected=false，backoff(123s)，uptime 70325s（约 19.5h，
  自 11-14 18:18Z 优雅重启后未再重启）。
- Session 满：区间 0/0（累计仍 retry 6 / fatal 2）。
- **结论：维持昨日判断——需人工排查服务器侧（opc.tcp://***）**；客户端退避策略持续表现正常。

## 2026-11-17 09:42（北京时间）
- 增量区间：11-16 09:34 ~ 11-17 09:42。脚本 exit 0，重连明细为空（无新增断链/恢复事件）。
- **手工核实：11-14 10:17 起的持续断链仍未恢复**，已持续约 71.4 小时（第 3 天，截至 11-17 09:42）。
  opc_network_unreachable streak=519，仍处 300s 封顶档循环（最后一条 11-17T01:38:32Z=北京 09:38）；
  CONNECT_FAIL_BACKOFF(1800s) 持续未触发（最大 retry_after=300）。
- /health：status=unhealthy，opcua_connected=false，backoff(41s)，uptime 157033s（约 43.6h，
  自 11-14 18:18Z 优雅重启后未再重启），cache_size=0。
- Session 满：区间 0/0（累计仍 retry 6 / fatal 2）。
- **结论：连续第 3 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。

## 2026-11-18 09:47（北京时间）
- 增量区间：11-17 09:38 ~ 11-18 09:47。脚本 exit 0，报 **5 次新增断链**：
  11-17 13:00/13:23/13:39/15:41 + 11-18 05:31，名义恢复均 ~501s（脚本标「第四档 500s」）。
- **读日志核实：501s 不是阶梯退避命中**，真实构成是 Session 满致命路径：
  push_timeout → soft retry 120s+300s → session_full_fatal exit(2)（约 440s）→ NSSM 60s 拉起 → 309/315 节点立即订阅成功。
  恢复耗时 ≈ 120+300+60+订阅，数值上巧合落在 500s 区间，与 11-10（504.2s）同模式。
- **11-14 起的长时间网络中断已恢复**：11-17 11:15（北京）首次 opc_connected，其后网络类条目停止。
- Session 满：本区间 retry 10 / **fatal 5**（累计 retry 16 / fatal 7）。
  复发模式确认：11-10、11-12、11-17、11-18 连续出现 push_timeout→Session 满，
  服务器 Session 释放慢（>120+300s 软退避窗口 + 超过 session_timeout 600s 预期）是根本原因，**需人工排查服务器侧**。
- 当前健康：healthy，opcua_connected=true，uptime 14836s（约 4.1h，自 11-18 05:39 拉起），
  push_age 0s，cache 315，memory_mb=0（psutil 未装，历史已知）。
- 脚本判读注意：push_timeout 后跟 session_full_retry/fatal 的 ~500s「第四档」标签不可按字面解读为阶梯命中，
  应先查日志确认是否 fatal→NSSM 重启路径。

## 2026-11-19 09:33（北京时间）
- 脚本 exit 0，报 1 次新增断链：11-18 11:27:15 push_timeout → **20.0s 首探档**，读日志核实为
  真实阶梯首档命中（retry_after=20，无 Session 满参与），新策略纯正生效样本。
- **脚本盲区再现 + 链路当前实际断开**：11-18 12:21/12:37 两次优雅重启后，12:26 起
  `opc_network_unreachable` 循环（startup→unreachable 模式脚本不计入）。
  截至 11-19 09:33 streak=252、持续约 21.1h、300s 封顶档，CONNECT_FAIL_BACKOFF 未触发。
- **结论：需人工排查服务器侧（opc.tcp://***）**，与 11-14~11-17 那轮 3 天中断同模式。
- Session 满：区间 0/0（累计 retry 16 / fatal 7 不变）。
- /health：unhealthy，opcua_connected=false，cache_size=0，uptime 75533s。
- 教训固化：脚本报「无事件/已恢复」不等于链路健康，每次巡检必须补查 /health + 日志尾部。

## 2026-11-20 09:34（北京时间）
- 脚本 exit 0，区间内无**新增**重连事件（无新断链起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 45.1 小时（第 2 天，截至 11-20 09:34）。
  opc_network_unreachable streak=535，仍处 300s 封顶档循环（最后一条 11-20T01:31:41Z=北京 09:31）；
  日志实时写入正常（末条 backoff_waiting 11-20T01:34:41Z），CONNECT_FAIL_BACKOFF(1800s) 持续未触发。
- /health：status=unhealthy，opcua_connected=false，backoff(137s)，uptime 161816s（约 44.9h），
  cache_size=0，cache_freshness=-1。
- Session 满：区间 0/0（累计仍 retry 16 / fatal 7）。
- **结论：连续第 2 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。

## 2026-11-21 09:33（北京时间）
- 脚本 exit 0，区间内无新增重连事件（无新断链起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 69.1 小时（第 3 天，截至 11-21 09:32）。
  opc_network_unreachable streak=818，仍处 300s 封顶档循环（最后一条 11-21T01:30:21Z=北京 09:30）；
  日志实时写入正常（末条 backoff_waiting 11-21T01:32:21Z），CONNECT_FAIL_BACKOFF(1800s) 持续未触发。
- /health：status=unhealthy，opcua_connected=false，backoff(178s)，uptime 248095s（约 68.9h），
  cache_size=0，cache_freshness=-1。
- Session 满：区间 0/0（累计仍 retry 16 / fatal 7）。
- **结论：连续第 3 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。

## 2026-11-22 09:42（北京时间）
- 脚本 exit 0，区间内无**新增**重连事件（无新断链起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 93.3 小时（第 4 天，截至 11-22 09:42）。
  opc_network_unreachable streak=1103，仍处 300s 封顶档循环（最后一条 11-22T01:39:06Z=北京 09:39）；
  日志实时写入正常（末条 backoff_waiting 11-22T01:42:06Z），CONNECT_FAIL_BACKOFF(1800s) 持续未触发。
- 最后一次 opc_connected 为 11-18T03:49:59Z（北京 11:49），其后 04:26:06Z 起 streak=1 进入不可达循环。
- /health：status=unhealthy（HTTP 503），opcua_connected=false，backoff(120s)，uptime 335079s（约 93.1h），
  cache_size=0，cache_freshness=-1。
- Session 满：区间 0/0（累计仍 retry 16 / fatal 7）。
- **结论：连续第 4 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 判读口径提醒：脚本「无新增事件」在持续断链期间必然出现（无新起点、无恢复），不能据此判定健康。

## 2026-11-23 09:42（北京时间）
- 脚本 exit 0，区间 11-22 09:39:06 ~ 现在，重连明细为空（无新断链起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 117.2 小时（第 5 天，截至 11-23 09:42）。
  opc_network_unreachable streak=1386，仍处 300s 封顶档循环（最后一条 11-23T01:37:46Z=北京 09:37）；
  日志实时写入正常（末条 backoff_waiting 11-23T01:42:36Z），CONNECT_FAIL_BACKOFF(1800s) 持续未触发
  （全日志 retry_after 分布 20/30/60/120/300，最大 300）。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49），其后 04:26:06Z 起 streak=1。
- /health：status=unhealthy（HTTP 503），opcua_connected=false，backoff(8s)，uptime 421510s（约 117.1h），
  cache_size=0，cache_freshness=-1。
- Session 满：区间 0/0（累计仍 retry 16 / fatal 7）。
- **结论：连续第 5 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。

## 2026-11-24 19:16（北京时间）
- 增量区间：11-23 09:37:46 ~ 11-24 19:16:34。脚本 exit 0，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 150.8 小时（第 6 天，约 6d6h50m）。
  opc_network_unreachable streak=287，300s 封顶循环；CONNECT_FAIL_BACKOFF(1800s) 未触发（最大 retry_after=300）。
- **区间内进程变动（脚本盲区）**：11-23 17:16/17:21 两次优雅关闭→启动；17:22:19~19:39:19 日志空白 8219s
  （服务停机约 2.3h）；19:39:19 启动当前进程（uptime 85032s 吻合）。重启后仍不可达。
- /health：unhealthy(503)，opcua_connected=false，backoff(148s)，cache_size=0，cache_freshness=-1。
- Session 满：区间 0/0（累计 retry 16 / fatal 7，最后一条 fatal 为 11-17T21:38:37Z）。
- 附带异常：Tailscale BackendState=Running 但 Self.Online=False（外网 Dashboard 入口受影响，与本结论无关）。
- 报告：`opcua_api_bridge/reports/reconnect_check_20261124.md`（不进 git）。
- **结论：连续第 6 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 水位提醒：state.last_ts 已推进至 2026-11-24T11:13:59Z（最后一条 network_unreachable），语义仍是「最后事件时间」。

## 2026-11-25 17:42（北京时间）
- 增量区间：11-24 19:40:35 ~ 11-25 17:40:35。脚本 exit 0，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 173.2 小时（7 天 5 小时 14 分，第 8 天）。
  opc_network_unreachable streak=555，300s 封顶循环（末条 11-25T09:40:35Z=北京 17:40:35）；
  retry_after 全量分布 20/30/60/120/300，最大 300，CONNECT_FAIL_BACKOFF(1800s) 持续未触发。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59），此后无任何成功连接。
- /health：unhealthy(503)，opcua_connected=false，backoff(168s)，cache_size=0，cache_freshness=-1，
  uptime 165808s（约 46.1h，自 11-23 19:39:19 启动后未再重启；区间内无进程变动、无日志空白）。
- Session 满：区间 0/0（累计 retry 16 / fatal 7，最后一条 fatal 为 11-17T21:38:37Z 未变）。
- 未生成报告文件（本轮纯巡检结论，无新增事件明细需归档）。
- **结论：连续第 7 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 判读提醒：本次脚本输出「区间内无新逻辑生效后的重连样本」，但链路实际已断 7 天，
  「无事件」仅因无新起点/恢复，绝不可读作健康——仍须每次补查 /health + 日志尾部。
- 水位：state.last_ts=2026-11-25T09:40:35Z，last_count=0。

## 2026-11-26 18:27（北京时间）
- 增量区间：11-25 17:40:35 ~ 11-26 18:27。脚本 exit 0，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 198.1 小时（8 天 6 小时，第 9 天，截至 11-26 18:27）。
  opc_network_unreachable streak=851（11-23 19:39 重启后重新计数），仍处 300s 封顶循环
  （末条 11-26T10:25:50Z=北京 18:25:50）；日志实时写入正常（末条 backoff_waiting 11-26T10:27:40Z），
  CONNECT_FAIL_BACKOFF(1800s) 持续未触发（最大 retry_after=300）。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59），此后无任何成功连接。
- 区间内无进程变动（最后一次启动仍为 11-23T11:39:19Z=北京 19:39），无日志空白。
- /health：unhealthy(503)，opcua_connected=false，backoff(186s)，cache_size=0，cache_freshness=-1，
  uptime 254904s（约 70.8h）。
- Session 满：区间 0/0（累计 retry 16 / fatal 7 不变）。
- **结论：连续第 8 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 水位：state.last_ts 未推进（区间内脚本未计新事件；最后不可达条目在水位语义下不计）。

## 2026-11-27 14:18（北京时间）
- 增量区间：11-26 18:25:50 ~ 11-27 14:18。脚本 exit 0，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 217.9 小时（9 天 1 小时 52 分，第 10 天）。
  opc_network_unreachable streak=1088，300s 封顶循环（末条 11-27T06:15:51Z=北京 14:15:51）；
  日志实时写入正常（末条 backoff_waiting 06:17:56Z），CONNECT_FAIL_BACKOFF(1800s) 未触发
  （全日志 retry_after 分布 20/30/60/120/300，最大 300，共 3428 条 300）。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59），此后无任何成功连接。
- 区间内无进程变动、无日志空白。日志总行数 321740。
- /health：unhealthy(503)，opcua_connected=false，backoff(171s)，cache_size=0，cache_freshness=-1，
  uptime 326320s（约 90.6h，自 11-23 19:39）。
- Session 满：区间 0/0（累计 grep 计数 retry 16 / fatal 7 不变）。
- **结论：连续第 9 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 提醒：本轮脚本输出「无新样本」，但链路已断 9 天，绝不可读作健康——须继续按 /health + 日志尾部复合判读。

## 2026-11-28 09:43（北京时间）
- 增量区间：11-27 14:15:51 ~ 11-28 09:43。脚本 exit 0，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 237.2 小时（9 天 21 小时 14 分，第 11 天）。
  opc_network_unreachable streak=1317，300s 封顶循环（末条 11-28T01:39:56Z=北京 09:39:56）；
  日志实时写入正常（末条 backoff_waiting 01:43:31Z），CONNECT_FAIL_BACKOFF(1800s) 持续未触发
  （全日志 retry_after 分布 20×19 / 30×366 / 60×10 / 120×18 / 300×3657，最大 300）。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59），此后无任何成功连接。
- /health：unhealthy(503)，opcua_connected=false，backoff(95s)，cache_size=0，cache_freshness=-1，
  uptime 396242s（约 110.1h，自 11-23 19:39 启动后未再重启；区间内无进程变动、无日志空白）。
- Session 满：区间 0/0（累计 grep 计数 retry 16 / fatal 7 不变）。
- **结论：连续第 11 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 环境注意：本轮 Bash 工作目录曾意外回落到 Workspace 根（`logs/` 找不到），需显式 cd 到 opcua_api_bridge 再查日志。

## 2026-11-29 09:41（北京时间）
- 增量区间：11-28 09:39:56 ~ 11-29 09:41。脚本 exit 0，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 261.3 小时（10 天 21 小时 15 分，第 12 天）。
  opc_network_unreachable streak=1600（11-23 19:39 重启后计数），300s 封顶循环（末条 11-29T01:38:32Z=北京 09:38:32）；
  日志实时写入正常（末条 backoff_waiting 01:41:37Z），CONNECT_FAIL_BACKOFF(1800s) 持续未触发。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59），此后无任何成功连接。日志总行数 353061。
- /health：unhealthy(503)，opcua_connected=false，backoff(112s)，cache_size=0，cache_freshness=-1，
  uptime 482540s（约 134h，自 11-23 19:39 启动后未再重启；区间内无进程变动、无日志空白）。
- Session 满：区间 0/0（累计 retry 16 / fatal 7 不变）。
- **结论：连续第 12 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 提醒：脚本「无新增事件」在持续断链期间必然出现，须继续 /health + 日志尾部复合判读。

## 2026-11-30 09:32（北京时间）
- 增量区间：11-29 09:38:32 ~ 11-30 09:32。脚本 exit 0，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 285.1 小时（11 天 21 小时 6 分，第 13 天）。
  opc_network_unreachable streak=1882，300s 封顶循环（末条 11-30T01:32:03Z=北京 09:32:03）；
  日志实时写入正常（末条 backoff_waiting 09:32:23Z），CONNECT_FAIL_BACKOFF(1800s) 持续未触发。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59，opc_connected 总数 96），此后无任何成功连接。
- /health：unhealthy(503)，opcua_connected=false，backoff(275s)，cache_size=0，cache_freshness=-1，
  uptime 568388s（约 157.9h，自 11-23 19:39 启动后未再重启；区间内无进程变动、无日志空白）。
- Session 满：区间 0/0（累计 retry 16 / fatal 7 不变，末条 fatal 为 11-17）。
- **结论：连续第 13 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 水位：state.last_ts 推进至 2026-11-29T01:38:32Z（最后一条不可达事件），语义仍为「最后事件时间」。

## 2026-12-01 09:43（北京时间）
- 脚本 exit 0，区间 11-30 09:32:03 ~ 现在，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 309.3 小时（12 天 21 小时 17 分，第 14 天）。
  opc_network_unreachable streak=2167（11-23 19:39 重启后计数），300s 封顶循环（末条 12-01T01:40:48Z=北京 09:40:48）；
  日志实时写入正常（末条 backoff_waiting 01:43:43Z），CONNECT_FAIL_BACKOFF(1800s) 持续未触发。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59，总数 96 不变），此后无任何成功连接。
- /health：unhealthy(503)，opcua_connected=false，backoff(121s)，cache_size=0，cache_freshness=-1，
  uptime 655467s（约 182.1h，自 11-23 19:39 启动后未再重启；区间内无进程变动、无日志空白）。
- Session 满：区间 0/0（累计 retry 16 / fatal 7 不变，末条 fatal 为 11-17T21:38:37Z）。
- **结论：连续第 14 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。

## 2026-12-02 18:37（北京时间）
- 脚本 exit 0，区间 12-01 09:40:48 ~ 现在，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 342.2 小时（14 天 6 小时 11 分，第 15 天，截至 12-02 18:37）。
  当前进程 streak=125，300s 封顶循环（末条 opc_network_unreachable 12-02T10:34:52Z=北京 18:34:52）。
- **区间内进程变动（脚本盲区）**：12-01 13:30:46（北京）优雅重启（shutdown→starting）；12-02 08:25:00（北京）
  全新启动（无优雅关闭标记，疑似机器重启/断电），重启后仍不可达。
- /health：unhealthy(503)，opcua_connected=false，backoff(145s)，cache_size=0，cache_freshness=-1，
  uptime 36746s（约 10.2h，自 12-02 08:25 启动）。
- Session 满：区间 0/0（累计 grep 计数 retry 16 / fatal 7 不变，全日志 session_full 相关 23 行）。
- **结论：连续第 15 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59，总数 96 不变）。

## 2026-12-03 09:44（北京时间）
- 脚本 exit 0，区间 12-02 18:34:52 ~ 现在，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 357.3 小时（14 天 21 小时 17 分，第 16 天，截至 12-03 09:44）。
  当前进程（12-02 08:25 启动）streak=303，300s 封顶循环（末条 opc_network_unreachable 12-03T01:39:45Z=北京 09:39:45）；
  日志实时写入正常（末条 backoff_waiting 09:43:51），CONNECT_FAIL_BACKOFF(1800s) 持续未触发（retry_after=300）。
- 最后一次 opc_connected 仍为 11-18T03:49:59Z（北京 11:49:59，总数 96 不变）。
- /health：unhealthy(503)，opcua_connected=false，backoff(53s)，cache_size=0，cache_freshness=-1，
  uptime 91131s（约 25.3h，自 12-02 08:25 启动后未再重启；区间内无进程变动、无日志空白）。
- Session 满：区间 0/0（全日志计数不变，session_full 相关 23 行，累计 retry 16 / fatal 7）。
- **结论：连续第 16 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。

## 2026-12-04 09:49（北京时间）
- 脚本 exit 0，区间 12-03 09:39:45 ~ 现在，重连明细为空（无新起点、无恢复）。
- **手工核实：11-18 12:26 起的持续断链仍未恢复**，已持续约 381.4 小时（15 天 21 小时 23 分，第 17 天）。
- **日志已轮转**：`logs/bridge_stdout.log` 现仅 8277 行 / 1.38MB，覆盖 12-03 23:24:07 ~ 12-04 01:50:09Z
  （=北京 12-03 23:24 ~ 12-04 09:50，约 10.4h）；`logs/` 下无 .1 归档，12-03 23:24 之前的日志段已不可回溯。
- 12-03 23:24:07 进程全新启动（uptime 37528s 与首条日志吻合），启动即不可达：
  opc_network_unreachable 128 条，streak 128，末条 12-04T01:49:19Z（北京 09:49:19）；
  retry_after 分布 30×3 / 60×1 / 120×1 / 300×123，最大 300，**CONNECT_FAIL_BACKOFF(1800s) 未触发**。
- **独立 TCP 预检（本机 socket 直连）5.01s 超时** → 确认故障在服务器/网络侧，非客户端。
- Session 满：本区间 0/0（区间内无 opc_connected、无 session_full 任何条目）。
- /health：unhealthy(503)，opcua_connected=false，collect_status=backoff(283s)，cache_size=0，cache_freshness=-1。
- 附注：本次 stderr 显示 `Uvicorn running on http://0.0.0.0:8000`，与记忆中「已收窄 127.0.0.1」不符，
  非本任务范围，**未做任何改动**，留待用户确认。
- **结论：连续第 17 天需人工排查服务器侧**；客户端退避策略表现正常且稳定。

## 2026-12-05 09:41（北京时间）
- 增量区间：12-04 09:49:19 ~ 12-05 09:41。脚本 exit 0，重连明细为空（无新起点、无恢复），
  输出「区间内无新逻辑生效后的重连样本」——该措辞即用户所述「无新增事件」分支。
- **手工复核（盲区必做）**：/health unhealthy(503)，opcua_connected=false，collect_status=backoff(133s)，
  cache_size=0，cache_freshness=-1，push_age=-1。
- 日志未再轮转：36570 行，覆盖 12-03 23:24 ~ 12-05 09:41（北京）。
  区间内 opc_connected **0 条**（当前进程从未成功连接）；opc_network_unreachable 451 条，
  streak=118，末条 12-05T01:38:46Z（北京 09:38:46）与 state 水位一致；
  retry_after 分布 30×35 / 60×10 / 120×8 / 300×398，最大 300，**CONNECT_FAIL_BACKOFF(1800s) 未触发**。
- **11-18 12:26 起的持续断链仍未恢复**，已约 405 小时（16 天 21 小时，第 18 天），仍处于 300s 封顶循环。
- Session 满：区间 0/0（全日志 session_full_retry 0 / fatal 0，与轮转后新日志一致）。
- uptime 34626s（9.6h）与日志首条时间（12-03 23:24，跨度 34.3h）不符 →
  区间内 12-05 00:04 左右有一次进程重启，日志文件未轮转属追加写入；未深查重启原因，非本任务范围。
- 未生成报告文件（无新增断链明细需归档）。
- **结论：连续第 18 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。
- 判读口径不变：脚本「无新样本」在持续断链期间必然出现，绝不可读作健康。

## 2026-12-06 13:00（北京时间）
- 脚本 exit 0，重连明细为空，Session 满观测「区间内未发生」——即无事件分支。
- **手工复核：11-18 12:26 起的持续断链仍未恢复**，已 432.6h（18 天 0 小时 34 分，第 19 天，截至 12-06 13:00）。
- /health：unhealthy，opcua_connected=false，collect_status=backoff(224s)，cache_size=0，cache_freshness=-1，push_age=-1，uptime 69401s。
- 日志未再轮转：57402 行 / 8.5MB，覆盖 12-03 15:24Z ~ 12-06 05:01Z（北京 12-03 23:24 ~ 12-06 13:01）。区间内 opc_connected=0，无 opc_disconnect/alive_probe/push_timeout 任何条目；opc_network_unreachable 累计 787 条，streak=235，末条 12-06T05:00:04Z（北京 13:00:04）与 state 水位一致。
- retry_after 分布 30×43 / 60×12 / 120×10 / 300×722，最大 300，**CONNECT_FAIL_BACKOFF(1800s) 未触发**；客户端退避阶梯表现正常。
- Session 满：全日志 0/0（当前日志自 12-03 轮转后无 session_full 条目）。
- 水位 state.last_ts=2026-12-06T05:00:04Z，last_count=0。
- 未生成报告文件（无新增断链明细需归档）。
- **结论：连续第 19 天需人工排查服务器侧（opc.tcp://***）**；脚本「无事件」= 链路一直未连上，绝不可读作健康。本次向用户如实报告链路异常，未套用「一句话健康」模板。

## 2026-12-07 16:23（北京时间）
- 脚本 exit 0，重连明细为空，Session 满「区间内未发生」——即无事件分支（措辞为「区间内无新逻辑生效后的重连样本」）。
- **手工复核：11-18 12:26 起的持续断链仍未恢复**，已约 460.0h（19 天 3 小时 57 分，第 20 天，截至 12-07 16:23）。
- /health：unhealthy(503)，opcua_connected=false，collect_status=backoff(38s)，cache_size=0，cache_freshness=-1，push_age=-1，uptime=256s。
- 日志未轮转：66622 行，覆盖 12-03 15:24Z ~ 12-07 08:23:58Z（北京 12-03 23:24 ~ 12-07 16:23，约 3.7 天）。全日志 opc_connected=0（当前进程/日志段从未成功连接）；opc_network_unreachable 944 条，末条 12-07T08:22:23Z（北京 16:22:23）与 state 水位一致；retry_after 分布 30×67 / 60×20 / 120×18 / 300×839，最大 300，**CONNECT_FAIL_BACKOFF(1800s) 未触发**。
- 区间内多次优雅重启（12-06 07:13/07:59/14:06/14:34/14:54Z、12-07 08:14/08:19Z），每次重启后阶梯清零但仍立刻不可达；当前进程 12-07T08:19:28Z（北京 16:19:28）启动，uptime 256s 吻合。
- Session 满：全日志 0/0（当前日志段自 12-03 轮转后无 session_full 条目）。
- 未生成报告文件（无新增断链明细需归档）。
- **结论：连续第 20 天需人工排查服务器侧（opc.tcp://***）**；客户端退避策略表现正常且稳定。如实报告链路异常，未套用「一句话健康」模板。

## 2026-12-09 09:46（北京时间）— 链路已恢复
- **重大变化：11-18 12:26 起约 19 天的持续断链已结束**，12-07 16:34（北京=08:34Z）起陆续 opc_connected（共 12 条）。当前 /health healthy，opcua_connected=true，uptime 62735s(17.4h)，cache_size=**387**（此前 309/315，期间扩点），push_age=0s。日志 86118 行/12MB，写入正常。
- 增量区间 12-07 16:22 ~ 12-09 09:46，脚本 exit 0，报 **3 次新增断链**：19.7s(首探档，纯正新策略) / 740.1s(超预期) / 140.1s(脚本标180s档)。平均 299.9s，首探成功 1/3。
- **740.1s 已读日志核实：非 CONNECT_FAIL_BACKOFF**。全日志 retry_after 最大 300（分布 20×3/30×69/60×20/120×32/300×856），无 1800。真实为 Session 满链路：20s首探→retry1(120s)→retry2(300s)→**session_full_slow_retry(300s)**→04:46:44Z 连通，20+120+300+300≈740s。
- 140.1s 实为 20s首探 + Session 满 retry1(120s)，"180s档"是脚本区间归类，非阶梯命中。
- **新逻辑发现**：`session_full_slow_retry`（Session 满软重试耗尽后不再 exit(2) 自杀，改 300s 周期慢重试、进程保活不退出，日志原文"孤儿会话最迟600s自动回收"），全日志 4 次（12-07 22:39 / 12-08 12:41/15:02/15:39 北京），在最后两条 fatal 之后出现 → 旧自杀逻辑被进一步降级。
- Session 满：区间 retry **26** / fatal **2**（fatal 为 12-07 17:33:57、18:19:01 北京，均 exit(2)→NSSM 60s 拉起→重订阅成功）。12-08 起无 fatal。
- 脚本"仍频繁落到500s档"为通用模板措辞，本次无 500s 档样本。
- 报告：`reports/reconnect_check_20261209.md`（不进 git）。未改任何代码/常量/档位。
- 待关注：服务器 Session 释放慢（BadTooManySessions）仍是复发性根因；虽链路恢复，服务器侧健康仍建议排查。
