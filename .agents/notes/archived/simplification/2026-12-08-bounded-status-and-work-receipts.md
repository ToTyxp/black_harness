# 仓库级状态摘要与派工回执有界瘦身

Status: archived

归档说明：文中 WORK_VERIFY_PASS_TAIL_CHARS、work() 回执剥离 spec 与 auto_heal_from 等同步派工字段已随异步票据契约与 text_budget.py 双端预算原语落地而退役；仓库级 status Top-20 流式摘要与 stale 实例投影现由 docs/architecture/runtime-surface.md 承接。

## Decision

[worktree_contract.py](../../../../contracts/ports/worktree_contract.py) 统一声明 `STATUS_RUNS_LIMIT`、`STATUS_GOAL_PREVIEW_CHARS`、`STATUS_SLICE_PREVIEW_LIMIT` 与 `WORK_VERIFY_PASS_TAIL_CHARS` 四个策略阈值。[_state.py](../../../../boxes/worktree_occ/_state.py) 提供单文件描述符原子读取 `read_json_with_mtime` 与流式迭代器 `iter_records_with_mtime`，[_engine.py](../../../../boxes/worktree_occ/_engine.py) 据此在不扩展命令行参数的前提下，将未传 `run_id` 的仓库级 `status` 改为流式投影最近 20 条批次与合入轻量摘要并附带 `total_runs` 与 `total_merges`。活跃置顶按 `instance_id` 校验当前有效分支实例，清理重建后残留的失效旧批次标为 `stale` 并沉底；合入摘要剔除随切片增长的 `slice_dispositions`，查询单个批次或切片的完整明细仍沿用 `status <repo> <run_id>`。

`work()` 在返回内存回执时剥离冗余回显的 `spec` 全文（保留 `spec_version`，落盘账本仍保存完整真值），仅在切片整体通过且验测成功时将 `verify.output_tail` 截短至上限内（含截断前缀）并省略自动修复成功回执的旧 `findings`（保留 `auto_heal_from` 指向账本）；失败或落票异常切片完整保留诊断日志与 `findings`。上述回执边界由 [test_worktree_occ.py](../../../../tests/contracts/test_worktree_occ.py)、[test_v10_assembly_smoke.py](../../../../tests/assembly/test_v10_assembly_smoke.py) 与 [test_bbx_mcp.py](../../../../tests/assembly/test_bbx_mcp.py) 守卫。

## Alternatives considered

- **为 `bbx status` 新增 `--branch` 过滤参数**：单文件描述符流式 Top-20 轻量摘要已将活跃仓库输出压至有界体积且把有效未合入批次置顶，零新参数即可满足查询需求，避免过早膨胀 CLI 与 MCP 契约。
- **仅在成功合流时剥离 `work()` 回执中的 `spec`，失败切片继续回显完整 `spec`**：调用方刚提交过规约且单批次 `status` 随时可取完整 `spec`，统一剥离可避免大任务失败回执反复触发宿主落盘溢写。
- **在成功自动修复回执中继续携带旧 `findings` 原文**：保留 `auto_heal_from` 即可回溯账本中的失败轮次，剥离重复日志能进一步收紧常规派工回执体积。
