# 报表模块（reporter/）

> ⚠️ 本目录经历过大重构：**旧的 config.py / excel_report.py / history_report.py / scheduler.py 定时调度体系已整体删除**，`OPCUAScheduler` 服务同步停用——现为 **API 异步任务模式**，由主应用统一调度。本文件只描述现行体系。

## 现行架构（2026-12 起）

```
看板「📊 报表导出」
      │ POST /api/v1/reports（时间范围 + 点位选择）
      ▼
main_v1_8.py 报表任务（后台异步，job_id 轮询）
      │ 调用 reporter/web_report_v2.py
      ▼
SQLite data/history.db（只读事实源）
      ▼
xlsx 产出 → 看板在线打开 / 下载
```

- **入口只有一个**：看板「📊 报表导出」按钮（admin 与操作员都可用），不需要跑任何命令行脚本、不依赖 NSSM 第二服务
- 引擎：`reporter/web_report_v2.py`——多 sheet（按工段拆分）、时间桶对齐、公式注入防护（`_safe_row`）、单点 30 万行护栏、同时仅 1 个任务在跑
- 产出：`reports/` 目录（运行产物，不进 git），看板轮询 `GET /api/v1/reports/{job_id}` 查进度

## 与其他导出的区别

| 方式 | 入口 | 格式 | 适用 |
|---|---|---|---|
| 历史数据导出 | 看板查询页「导出当前结果」 | CSV（UTF-8 BOM，无行数上限） | 当前筛选结果秒下 |
| **报表导出** | 看板「📊 报表导出」 | **xlsx 多 sheet**（本模块） | 大时间窗、多点位、定期归档 |

## 常见问题

**Q: 报表任务一直排队 / 生成慢？**
- 同时仅 1 个报表任务在跑；单点护栏 30 万行，大范围查询需等待聚合完成，属正常

**Q: 报表里没有数据**
- 确认采集正常：`/health` 看 `opcua_connected=true` + `push_age_seconds ≤2s`
- 确认 SQLite 历史库有数据：`data/history.db` 存在且点位已同步（新测点须先点位同步才有历史表）

**Q: 打开 xlsx 提示损坏 / 公式报错？**
- 引擎已做公式注入防护（`_safe_row`）；如遇异常请到仓库提 issue 并附产物时间

## 依赖

- `openpyxl`（已在 requirements.txt，照单安装即可）
- 无独立配置文件——时间范围与点位在看板界面选择，历史数据只读本地 `data/history.db`
