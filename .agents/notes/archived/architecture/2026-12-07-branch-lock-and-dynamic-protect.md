# 分支锁替换单切片队长锁与按任务动态 protect 双向强锁

Status: archived

归档说明：文中围绕同步 bbx work（含 --race）、8 个 MCP 工具与 --patch=- 的分支锁早期细则已被异步 submit/update-spec/delegate 与四态宿主守卫取代；[SUBAGENT_LOCK] 与分支快照保护并集不变式由 docs/architecture/security-guard.md 承接。

## Decision

安全守卫 [policy.py](../../../../boxes/security_guard/policy.py)、[host_guard.py](../../../../boxes/security_guard/host_guard.py) 与 [command_policy.py](../../../../boxes/security_guard/command_policy.py) 校验分支锁 `[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv_globs>]`，并经 [guard_contract.py](../../../../contracts/ports/guard_contract.py) 的 `BranchBindingLookup` 回调与 [worktree_occ/_engine.py](../../../../boxes/worktree_occ/_engine.py) 解耦校验。分支队长在绑定分支内通过 BBX CLI 与现有 8 个 MCP 工具共享唯一分支锁校验（[bbx_mcp.py](../../../../assembly/bbx_mcp.py) 从 [cli_contract.py](../../../../contracts/cli/cli_contract.py) 派生工具参数，`--protect` 可与 `--slices` 或 `--slices-file` 共用），放行 `work`（含 `--race`）、`exec`、`run`、`reverify`、`recast`、`land-batch`、`update-spec` 与 `status`，永久硬拦截 `merge-main`、`gc --apply`、`git push`、写 `main` 主仓、写兄弟分支 `children/*`、写切片 `wt-*`、缺目标路径的写工具以及不可静态检查的 CLI 原始 stdin（`--slices=-`、`--patch=-`）。

`protect=` 由主控按任务动态声明（默认锁仓内关键治理与架构文档，任务本身需改某文档时不锁），由 `security_guard` 实施双重强锁：在已登记的 `child_wt` 内拦截队长自身的文件编辑、目录删除/移动后代及 Shell 写操作，同时强制校验队长派出的 `bbx work` 与 `bbx update-spec` 将全部保护模式透传至工兵 `scope.protected`（`--slices-file` 强要求批次级 `--protect` 并由 [bbx_cli.py](../../../../assembly/bbx_cli.py) 在解析切片后将其并入每片），且 `run_matches_branch` 同步核验当前分支 `instance_id` 与历史落票保护覆盖，杜绝跨实例绕过。

## Alternatives considered

- **双锁并存（同时保留旧单切片 `task/wt` 队长锁与新分支锁）**：队长的权限按分支分配。并存的切片锁会增加额外的锁语法、绑定回调和测试用例。
- **在 `bbx-runtime` 底座硬编码关键文档禁改清单**：会把特定仓库的文档路径耦合进跨仓通用底座，且当任务目标本身就是更新架构文档时缺乏弹性；通过锁头动态 `protect=` 参数既保持底座跨仓通用，又支持按任务精确加锁与放行。
- **仅对队长自身拦截 `protect=`，不校验工兵 `bbx work` 透传**：若只锁队长而不强制校验工兵 `scope.protected`，队长派出的 Codex 工兵仍可修改被锁文件形成明显逃逸面，因此必须在 Slot 2 实施队长与工兵双向强锁。
