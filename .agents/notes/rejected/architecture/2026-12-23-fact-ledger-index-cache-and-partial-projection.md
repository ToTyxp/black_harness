# 否决事实账本单实例索引解码缓存与汇总部分投影分支

Status: rejected

## Context and constraints

在收敛 `boxes/fact_ledger/` 的无状态单轨存储与单一外发投影边界时，评估了两项看似能降低反序列化与统计汇总开销的改动：① 在 `boxes/fact_ledger/_index.py` 与 `boxes/fact_ledger/ledger.py` 中引入 `FactLedger` 实例级同字节幂等键索引解码缓存；② 在 `boxes/fact_ledger/ledger.py` 与 `boxes/fact_ledger/projection.py` 中为 `FactLedger.summarize_recent()` 拆分跳过正常行完整投影的轻量统计分支。两项候选均须保持 `0600` 私有日账本零篡改、外发投影口径与汇总口径严格一致，以及按次实例化的短命宿主钩子低内存占用。

## Rejection rationale

1. **否决在 `FactLedger` 内引入实例级同字节索引解码缓存**：`boxes/fact_ledger/_index.py` 与 `boxes/fact_ledger/ledger.py` 维持无状态单轨读取与原子写入，不维护实例内存快照字典。对照实测显示，在单日 `1,024` 键上同一 `FactLedger` 实例连续 `16` 次重放虽可节省 `57.4%` 的 JSON 解码 CPU 耗时，但 `16` 次 `flock` 与 `48` 次 `fsync` 次数完全不减，且每次更新须维护约 `236 KiB` 常驻 Python 堆并执行字典防御拷贝；在工具调用前后高频触发的短命单事件实例（`assembly/runtime_hook.py` 的 `PreToolUse` 与 `PostToolUse` 路径）上中位反慢 `16.6%`（仅 `2/6` 更快），跨日重放仅 `3/6` 更快。现实宿主中唯一同一实例连续重放来源是 `Stop` 钩子回放会话规划响应（`assembly/runtime_hook.py`），在 `294` 轮长会话、`45.6 KB` 索引规模下整段回放总耗时也仅 `44.76` 毫秒，远不足以抵消短命路径退化与内存常驻成本。
2. **否决为 `summarize_recent()` 拆分跳过正常行完整投影的轻量统计分支**：`boxes/fact_ledger/ledger.py` 的 `FactLedger.summarize_recent()` 与外发明细共用 `boxes/fact_ledger/projection.py` 的单一 `to_outbound_allowlist_record()` 投影入口，避免明细字段清洗与汇总均值过滤规则产生双路径漂移。全仓仅有人工诊断命令 `bbx status --stats`（`assembly/bbx_cli.py`）按需调用 `summarize_recent()`；实测表明，在 `1,000` 行 `5%` 异常率合成账本上跳过正常行完整投影虽可使单次调用从 `11.83` 毫秒降至 `8.00` 毫秒，但在 `569` 条、`455 KB`、`4.7%` 异常率的真实日账本上整次调用本就仅 `3.33` 毫秒，且在 `100%` 异常率账本上反而慢约 `5%`（仅 `2/6` 更快），净收益可忽略不计而一致性维护风险显著上升。

## Alternatives considered

- **单实例索引解码缓存重启前提**：仅当长会话 `Stop` 回放实测逼近钩子超时预算，且从 `assembly/runtime_hook.py` 源头按增量游标或单锁批写消除重复 `flock` 与 `fsync` 后仍证明索引反序列化为主要瓶颈时，才重新立项评估。
- **汇总按需投影重启前提**：仅当日账本规模增长或出现高频周期轮询使 `FactLedger.summarize_recent()` 成为可观测瓶颈，且能由单一字段描述符驱动零分支分裂的按需投影、保证明细与均值共用同一校验规则时，才重新立项评估。
