# 自动化任务记忆：磺化釜电机周度健康度分析

> 自动任务 ID：2398c946-46ec-41b2-a30b-4d156d240aa0

## 执行方式（固定，勿改）

```
cd /c/Users/Administrator/WorkBuddy/2026-05-21-10-09-10/OPC-UA-Bridge/opcua_api_bridge
D:/opcua_venv/Scripts/python.exe scripts/motor_health_weekly.py
```
- 只读打开 `data/history.db`，**必须后台执行**（实测 384s / 6m25s）
- 产物：`reports/motor_health_weekly_YYYYMMDD_HHMMSS.html`
- 报告不进 git（`.gitignore` 已排除 `*weekly*.html`）

## 脚本判据要点（改前必读）

稳态段用「分钟桶筛工况」：整分钟内 `min ≥ 0.8M` 且 `max ≤ 1.6M`（M 为该机运行段中位数）则整桶保留。
**两个已踩过的坑，不要回退**：
1. 固定 12~20A 窗口 → 低电流机组被切左尾 → 假性右偏
2. 中位数 ±3×MAD 之类幅值窗口 → 必然削尾 → 峭度被钳死（实测 10 台全 = 2.9，失去区分度）

## 评级门槛

| 指标 | 正常 | 关注 | 预警 |
|---|---|---|---|
| 稳态电流 vs 头一个月 | <2% | 2%~5% | >5% |
| 波动幅度变化 | <10% | 10%~30% | >30% |
| 负载率（额定 22.3A） | 30%~95% | <30% 太轻松 | >95% 超载 |
| ERR 时段分布 | 分散 | — | 集中到最近一段 |
| 峭度前后段 | 持平 | 后段高 >15% | 后段高 >30% |

## 提取报告结论的方法（复用）

报告结论不在 JS 变量里，是在 **HTML 表格 + 正文文本**中。可靠提取：
```python
h=open(path,encoding='utf-8').read()
i=h.find('<script>')                    # Chart.js 从这里开始
body=h[h.find('</style>'):i]            # 正文区
body=re.sub(r'</t[dh]>','|',body); body=re.sub(r'</tr>','\n',body)
txt=re.sub(r'<[^>]+>','',body)
```
完整性校验：`set(id="c_XXX") == set(getElementById('c_XXX'))`，应为 10 个。

## 执行历史

| 日期 | 耗时 | 结论 | 报告文件 |
|---|---|---|---|
| 2026-10-20 | — | 10 台全健康 | `motor_health_weekly_20261020_112545.html` |
| 2026-10-23 | 384s | 10 台全健康，与上周基本持平；A104 波动变化 +3.8%→+5.7%（离 10% 关注线最近） | `motor_health_weekly_20261023_152856.html` |

> 数据跨度自 2026-06-05 起累积；每周新增约 3 天样本，ERR 与启停计数自然递增，对比时需扣除数据量差异。
> 逐周基线：稳态电流 12.8~16.4A、负载率 57%~74%、波动幅度 0.37~0.60A、ERR 40~161 次、峭度前段 4.1~7.6 / 后段 4.2~6.0。
