# 彻底剥离事后治理层并升级 merge-main 为强制人工确认

Status: archived

归档说明：文中 5 份扁平契约、导出含 bbx-observer 三件套快照及 allow_legacy_rollback 的过渡布局已被四子包契约阶梯、两件套快照加顶层独立 bbx-observer/ 及 STABLE_RELEASES 回滚机制取代，现行设计见 .agents/notes/implemented/architecture/2026-12-19-contracts-staircase-and-scope-algebra.md、.agents/notes/implemented/architecture/2026-12-21-top-level-observer-decoupling.md 与 .agents/notes/implemented/architecture/2026-12-25-stateful-resource-lifecycle-and-rollback-governance.md。

## Decision

BBX V10 将全部事后离线治理能力（死代码棘轮、提交减法巡检、文稿归档、异常邮件摘要与基于 Archify 的架构图谱）彻底剥离出本仓，使本仓收敛为纯粹的事前黑盒协同底座。本仓仅保留 5 份公开契约（`contracts/`）、6 个互不可见业务黑盒（`boxes/`）以及由 [build_release.py](../../../../assembly/build_release.py) 导出的三件套只读快照：`bbx-runtime`、`bbx-conductor` 与 `bbx-observer`。静态围栏 [check_box_boundaries.py](../../../../scripts/checks/check_box_boundaries.py) 全仓禁止导入已退役的 `boxes.posthoc_steward`、`boxes.arch_atlas`、`contracts.atlas_contract` 与 `assembly.steward_cli`。原观测界面入口（现已退役并迁至顶层 `bbx-observer/`）移除全部图谱路由与页签，仅提供 `/api/status` 与 `/api/pool-live` 只读实时观测接口。

事前底座与仓外事后治理平台之间的唯一耦合面收敛为无锁只读数据协议：[fact_ledger](../../../../boxes/fact_ledger/ledger.py)、[ledger_contract.py](../../../../contracts/ports/ledger_contract.py) 及 [runtime_hook.py](../../../../assembly/runtime_hook.py) 在规划会话 `Stop` 与 `merge-main` 完成时追加写入的事件账本和合并元数据继续保持原样，供独立仓外工具以 `O_RDONLY` 模式异步消费，互不导入代码也不共享进程生命周期。发布脚本 [publish-release.sh](../../../../scripts/publish-release.sh) 在切换至三件套快照时卸载（仅在确认卸载成功或服务未加载时删除 plist，否则失败回滚）历史遗留的 `com.bbx.posthoc-steward` LaunchAgent，同时在 [build_release.py](../../../../assembly/build_release.py) 中拒绝由旧事后提交拼出混合三件套，并保留 `allow_legacy_rollback` 参数以支持安全回滚至历史四件套或早期无 MCP 三件套快照。

在安全门禁上，[command_policy.py](../../../../boxes/security_guard/command_policy.py) 与 [host_guard.py](../../../../boxes/security_guard/host_guard.py) 将 `merge-main` 与 `update-spec` 从同一档位拆开：`update-spec` 维持宿主 `ask` 档位，而 `merge-main`（无论 CLI 直调、嵌套 Shell 还是 MCP `bbx_merge_main` 的 eager/lazy 载荷）统一升级为 `force_ask`，与 `git push`、`gc --apply`、发布脚本及原生破坏性 Git 命令并列，杜绝宿主自动批准设置绕过最终合入主干的人工审阅。主控规范 [GEMINI.md](../../../../boxes/conductor/rules/GEMINI.md) 与 [WORKFLOWS.md](../../../../boxes/conductor/rules/WORKFLOWS.md) 同步约定：常规合入前必须在同回合正文先输出简洁 PR 审阅摘要（分支、`verified_sha`、累计改动概要、实测门禁与审查结果、实质假设及遗留项），再发起 `bbx_merge_main` 触发 `force_ask` 弹窗；无人值守 `/goal` 或仅审阅任务仍止步于干净交付分支不触发合并。

## Alternatives considered

- **仅删 `arch_atlas` 与 Archify 依赖而保留 `posthoc_steward` 与 `bbx-steward` 包**：独立仓外平台已完整承载死代码棘轮、减法巡检与事后架构图谱，在 BBX 内留存半套事后黑盒会造成双份治理状态机、双份 LaunchAgent 与持续维护漂移，因此整层剥离。
- **同步删除 `fact_ledger` 中的会话指针与事件账本以进一步瘦身**：仓外事后治理工具依赖只读消费事件账本与合并元数据来发现新提交与规划会话，该写入路径极薄且无外部依赖，保留只读数据边界即可实现零代码耦合。
- **仅靠提示词要求主控合并前口头询问用户，维持 `merge-main` 为 `ask`**：当宿主处于自动放行 `ask` 的配置时，模型侧提示词约束无法形成确定性硬门禁，一旦主控直接调用 `bbx_merge_main` 就会未经人工拍板快进 `main`，故必须在确定性安全守卫层升级为 `force_ask`。
