# 电机健康度基线每日自动固化 — 执行记录

## 2026-12-06 13:00（首次记录）
- 用生产 venv 运行 `scripts/motor_auto_baseline.py --apply`，退出码 0，stderr 空。
- 汇总：已固化跳过 20，新固化 0，未达标 95（共 23 台 × 5 测点 = 115）。
- 跳过 20 = 10 台真机 05A102~05A111 的 current/speed 已 fixed；未达标主要是 13 台新电机 06R*（无数据，value>0 兜底）与全部频率/振动/温度（无有效数据）。
- 新固化 0 属预期：OPC opc.tcp://*** 仍断连，历史数据止于 2026-11-18。
- 脚本自带原子写与备份，输出 `[OK] 已写入 config\motor_baseline.json`。未手工改基线文件。

## 2026-12-07 16:15
- 生产 venv 运行 `motor_auto_baseline.py --apply`，退出码 0，stderr 空。
- 汇总与 12-06 完全一致：已固化跳过 20，新固化 0，未达标 95（23 台 × 5 测点 = 115）。
- 无新固化属预期：OPC opc.tcp://*** 仍断连、历史数据止于 2026-11-18。10 台真机 05A102~05A111 的 frequency/vibration/temperature 全部无有效数据（电流反推确认停机段）；13 台 06R* 走 value>0 兜底且无有效数据。
- 脚本 `[OK]` 写入 `config/motor_baseline.json`，未手工改基线文件。

## 2026-12-09 08:49
- 生产 venv 运行 `motor_auto_baseline.py --apply`，退出码 0，stderr 空。
- 汇总与 12-06/12-07 一致：已固化跳过 20，新固化 0，未达标 95（23 台 × 5 测点 = 115）。无新固化属预期：OPC opc.tcp://*** 仍断连、历史数据止于 2026-11-18。
- 跳过原因：10 台真机 05A102~05A111 的 frequency/vibration/temperature 无有效数据（电流反推确认停机段）；13 台 06R* 五测点走 value>0 兜底且无有效数据。
- 脚本 `[OK]` 写入 `config/motor_baseline.json`，未手工改基线文件。
