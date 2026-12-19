# 外层 memory 归档说明（2026-12-19）

原外层目录 `OPC-UA-Bridge/.workbuddy/memory/`（工作目录切到 `opcua_api_bridge/` 之前的历史记忆，含 2026-03~12 的 41 份日志、MEMORY.md、2 个 automations）已于 2026-12-19 **全部迁入本目录并删除外层目录**，以满足"OPC 项目只允许一个地方放日志和 MEMORY"的硬规则。

本目录 `opcua_api_bridge/.workbuddy/memory/` 现在是**项目唯一记忆目录**。

迁移件的对应关系：
- 两份冲突日志改名：`2026-10-12_外层.md`、`2026-12-03_外层.md`（各自与内层的 `2026-10-12.md` / `2026-12-03.md` 内容不同，均保留）
- `MEMORY_历史经验存档.md`：原外层 MEMORY.md。其**配置/版本/脚本名/路径类已过时**（v1_5 / v2 / client.py / 127.0.0.1 / 旧脚本名），勿照做；但**用户习惯、OPC 硬约束、单位规范、位点清单铁律、账号鉴权、敏感信息铁律、Tailscale 纪律、经验教训、方法论、写值结论**等仍有效，可查。
- `automations/2398c946-*`、`df0d6989-*`：早期自动化的历史记忆，已并入本目录 automations。

完整原件备份：`opcua_api_bridge/_backups/20261219_外层memory归档/`（46 文件，哈希核对一致），可随时回滚。

原散落的两个 `MEMORY.md.bak.*` 另在 `_backups/20261203_cleanup/scattered_bak/outer_memory_bak/`。
