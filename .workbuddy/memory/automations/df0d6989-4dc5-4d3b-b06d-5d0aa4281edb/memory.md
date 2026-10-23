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
