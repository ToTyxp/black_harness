---
trigger: model_decision
description: BBX 隔离编队、确定性分支快照、异常恢复、验测交付与审查手册。
---

# BBX 派工与合流手册

运行时提供 14 个原生 MCP 工具。CLI 提供对应的 14 个子命令及 `lead`、`recast`、`gc`，共 17 个。示例使用 `~/.gemini/config/plugins/bbx-runtime/bin/bbx`，设置 `BBX_RUNTIME_BIN` 时改用该变量指向的可执行文件。MCP 的仓库和文件参数传宿主绝对路径。`bbx_review` 自动从同快照只读 `bbx-conductor/prompts/` 加载审查提示词与 `CODE_REVIEW_SCHEMA.json`，并将归档报告自动落盘至工作树外的受控只读 `scratch/` 或临时目录（`--out` 同样禁止写入 `child_wt`）；`bbx_exec` 的提示词与 Schema 参数同样严禁指向 `child_wt` 或切片工作树。

| 用途 | MCP 工具 | CLI 等价入口 |
| --- | --- | --- |
| 核心 · 立分支与冻结快照（仅主控） | `bbx_branch` | `bbx branch` |
| 核心 · 单层委派与回收 | `bbx_delegate` | `bbx delegate` |
| 核心 · 登记异步作业并取票 | `bbx_submit` | `bbx submit` |
| 核心 · 有界等待与吸纳 | `bbx_wait` | `bbx wait` |
| 核心 · 显式中止或核验解封 | `bbx_abort` | `bbx abort` |
| 核心 · 树干出口审查 | `bbx_review` | `bbx review` |
| 核心 · 探路核验与沙箱快验 | `bbx_exec` | `bbx exec` |
| 核心 · 合回主干 | `bbx_merge_main` | `bbx merge-main` |
| 核心 · 合回冻结父分支（主控合 Plan 子支，主队长合直属委派支） | `bbx_merge_branch` | `bbx merge-branch` |
| 核心 · 查询状态 | `bbx_status` | `bbx status` |
| 恢复 · 租约内续跑切片 | `bbx_run` | `bbx run` |
| 恢复 · 合流到交付分支 | `bbx_land_batch` | `bbx land-batch` |
| 恢复 · 更新切片规约 | `bbx_update_spec` | `bbx update-spec` |
| 恢复 · 复验与落票 | `bbx_reverify` | `bbx reverify` |

## `bbx_branch` 确定性分支快照与三层交付

主控唤起 [bbx-squad-lead](../agents/bbx-squad-lead.md) 前，先调用 `bbx_branch` 一次性创建 `child_wt` 并在 `.git/bbx/instances/` 单文件快照中原子冻结 `base_ref`、`protect`、一手 `plan` 路径（位于 `brain/<cid>/` 时自动推导 `agy_session_dir`；跳过 `/plan` 的常规任务传 `goal`）和分支总门禁 `gate`。用户中途批准调整保护边界或门禁时，主控重调 `bbx_branch` 原地递增 `contract_version` 更新快照（外部手工重建同名分支需清空历史时可加 `--reset`）；队长无权调用 `bbx_branch`。

树干命名 `feat/<plan>`，默认从 `main` 创建。同波独立快叶优先在单树干内走 `jj` 共址多切片扇出，快慢双速与可退租子块走 `bbx_delegate`，需独立门禁或不同返工周期的子系统使用扁平分支名 `feat/<plan>--<sub>` 并指定树干为基准。更新快照时省略 `--base` 保留原基准，变更基准需要重建实例。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<slug> --plan <plan_file> --gate "<gate_cmd>" --protect '["AGENTS.md","docs/architecture.md","tests/contracts/**"]'
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<plan>--<sub> --base feat/<plan> --goal "<child_goal>" --gate "<child_gate>"
```

随后主控按 [GEMINI.md 的动码与交付规则](GEMINI.md#动码与交付) 选模，首行仅传分支锁唤起队长，禁止重抄计划正文或 `AGENTS.md` 规则，禁止下达「直到 `PASS`」的无上限返工指令。

```text
[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]
```

### 单层委派与工作窃取

主队长在树干或 Plan 子支对快慢双速或可退租子块调用 `bbx_delegate`。仅 `open` 传父支，冻结含 `make check-fast` 与聚焦子系统单测的 `gate`，可加 `read_pins` 与额外 `protect`。用返回的 `lock_header` 唤起 [bbx-deputy-lead](../agents/bbx-deputy-lead.md)，常规选 `flash`，重型选 `inherit`。其余动作传返回的 `child_branch`。以下示例按角色和状态选用。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action open --branch feat/example --deputy-id search --allow src/search.py,src/index.py --goal "完善搜索与索引" --gate "make check-fast && python3 -B -m unittest tests.test_search"
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action shrink --branch feat/example--dep-search --allow src/search.py
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action escalate --branch feat/example--dep-search --reason "依赖越界"
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action takeover --branch feat/example--dep-search --draft-sha <frozen_draft_sha>
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action abort --branch feat/example--dep-search --reason "副队长失联"
```

副队长只能对本委派执行 `shrink` 或 `escalate`，禁止再委派、合并或送审。主队长吸纳完自有切片后，在终验前询问能否退租未动范围。副队长用 `shrink` 提交保留范围，须为非空真子集，包含已改路径和在途写集，原门禁不变。成功后主队长才可接盘。

主队长用 `bbx_merge_branch` 合回直属委派支的干净绿灯提交。遇阻由副队长 `escalate`，主队长可重开或用 `takeover` 接收冻结草稿。失联时主队长终止代理并用委派级 `abort` 回收，切片级 `bbx_abort` 只处理单片。停止未确认时不得重派。所有委派处置完毕后统一终验。

### Codex 主控派遣 AGY 队长

Codex 在登记树干与子分支时均显式传 `--coordinator codex`。首次用 CLI 的 `lead`，按编排复杂度选 `flash` 或 `inherit`。运行时用已登记的真实仓库、分支和保护范围构造锁。每个分支实例同一契约版本只启动一次，续批或基准同步沿用回执的 `conversation` 和原档位。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<slug> --coordinator codex --plan <plan_file> --gate "<gate_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier flash
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier inherit --conversation <cid> --action sync
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier flash --conversation <cid> --action repair
```

AGY 回传会话只联系指定队长。`relay_usage` 统计本次回传会话的模型用量，`relay_duration_ms` 为包含等待队长在内的本次总耗时。工兵、审查和队长的用量不得与回传会话重复累计。`bbx lead` 按冻结 `base_ref` 验收交卷。子分支核验交付状态与 `verified_sha`，树干（`refs/heads/main` 为基准）还须有本次新归档且通过快照复核的 `review`。缺少有效交卷时按错误码与实证处理，禁止自行替换队长。

## `bbx_submit` 登记与隔离派工

`bbx_submit` 从分支快照继承 `plan`、`goal`、`agy_session_dir` 与审查打回后的最新 `prior_review`，只读明确引用的计划工件与 `scratch/` 报告，禁止扫描会话日志。批次 `protect`、快照 `protect` 与每片的 `scope.protected` 自动取并集。子支同时登记计划与目标时，工兵以 `branch_goal` 为主，`plan_role="background_only"` 表示 `plan` 仅供参考。切片 `intent` 只补充片内任务与必要的冻结接缝清单。

单批至多 12 片。所有并行分支与委派共用单热池，在途写工兵软上限为 12，总回合槽位为 16。每条目标分支只设一名 `bbx_wait` 吸纳者。

每次派工传 `repo`、`branch`、唯一的 `request_id` 和聚焦离线 `verify_cmd`。同号原参重放返回原票，同号异参报 `REQUEST_CONFLICT`。CLI 调用方须保存每片的完整票据。MCP 调用方须保存整份 `bbx_submit` 回执。还原每片的 `binding` 需要顶层 `request_id`、`run_id`、`ticket_defaults` 和对应的 `tickets[i]`（含 `slice_id`、`lease_id`、`generation` 与 `attempt_id`）。票据只证明登记成功。`lease_index_warning` 表示派生索引写入失败，保留原票，禁止换号重派。MCP 标记 `evidence_incomplete=true` 时须核对完整回执或归档报告，禁止推定通过。

- **N=1 单任务**。用 `allow` 声明写范围，按需用 `read_pins` 固定依赖，默认省略 `intent`。用仓库相对路径 `context_refs` 指向接口与测试，严禁传宿主 `brain/` 或绝对路径。
- **N>1 并行切片**。MCP 用扁平 `slices` 数组，逐片填写 `slice_id`、`scope.allowed`，按需附 `intent`、`context_refs` 与 `read_pins`，切片缺省的 `verify_cmd` 继承顶层值。禁止混传顶层 `allow`、`context_refs` 或 `read_pins`。队长用[内联示例](../agents/bbx-squad-lead.md#3-多波次派工与自治恢复)，CLI 脚本可用 `--slices-file`。

`ScopeLease` 的 `X` 按路径模式排他写，统一 NFD 与大小写折叠，覆盖尚未创建的路径和重命名双端。无法证明不相交的模式（如 `src/**` 与 `src/NEW.py`）禁止并发，共享文件归一片或分波处理。`R-pin` 将 `read_pins` 中的仓库相对文件路径固定为 Git `(path, blob_oid)`，吸纳时重核。

运行时仅按 `policy_lock → run_lock → slice_lock` 单向加锁，模型与 `verify_cmd` 执行前释放全部物理锁，逻辑租约仍有效。`bbx_submit` 校验租约、预扣额度、写入 WAL 并拉起独立作业宿主后立即返票。宿主脱离 MCP 进程，是候选树的唯一导出者，按工兵的 `deliverables` 只导出一次冻结线性 Git 候选树，持久化清单摘要 `manifest_sha256` 与 `candidate_oid`，保留至吸纳或 GC。MCP 断连后凭票继续等待。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx submit <repo> --branch feat/<slug> --request-id <request_id> --allow '["src/search.py"]' --read-pins '["src/api.py"]' --verify-cmd "<verify_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx submit <repo> --branch feat/<slug> --request-id <request_id> --slices-file <slices_file> --verify-cmd "<default_verify_cmd>"
```

## `bbx_wait` 吸纳与 `bbx_abort` 中止

`bbx_wait` 按分支有界执行 `wait_any`，可用 `lease_ids` 限定待收票据，`timeout_sec` 默认 240 秒。超时后继续等待，禁止据此中止或重派。逐次收齐本波，再从同一分支的新 HEAD 派下一波，中途禁止 `merge-main`。

运行时冻结当前 tip 与读集，复核宿主持久化的候选 OID、摘要和范围，不重复导出。用 `git merge-tree` 构造合并候选，锁外在干净临时检出中执行 `verify_cmd`，重新加锁核对分支实例、`generation`、租约、`protect`、`R-pin` 和 tip 后才 CAS 发布到 `child_wt` 并释放租约。读集漂移（`API_PIN_DRIFT`）、脏树（`DIRTY_WORKTREE`）或 tip 失配时禁止强行覆盖。所有来源的 `verify_cmd` 与 `gate` 均经同源静态校验。

显式中止用 `bbx_abort` 指定单个 `lease_id`，可附 `reason`。宿主失联或共享池异常退出导致结果未明时，受影响作业进入 `UNKNOWN`，保留写占位，禁止重派或复用工作区。运行时按 `(pool_instance_id, thread_id, turn_id, lease_id, generation)` 获取池端停止确认，或核验 `UNKNOWN` 对应的外部 `binding` 实证后才解封释锁。核验失败保持封存，进程退出本身不能证明工兵已停。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx wait <repo> --branch feat/<slug> --lease-ids '["<lease_id>"]' --timeout-sec 240
~/.gemini/config/plugins/bbx-runtime/bin/bbx abort <repo> --branch feat/<slug> --lease-id <lease_id> --reason "<reason>"
```

## `bbx_review` 树干出口审查与 `bbx_exec` 探路排障

无详案广域摸底用 `bbx_exec(sandbox="readonly", multi_agent=true, prompt_text=...)`；`handoff` 薄接线或解冲突后需要一次性隔离快验排障时可在 `child_wt` 调用 `bbx_exec(repo=<child_wt>, sandbox="cow", prompt_text=...)`；主控单发计划核验用 `bbx_exec(sandbox="readonly")` 配合 `PLAN_AUDIT_PROMPT.md`。

开审、归档与合入前均须复核零未处置租约。中途用无状态 `bbx_exec` 探查风险，结果不授予合入资格。`bbx_review` 仅接受冻结 `base_ref == refs/heads/main` 的树干，主控也不能送审子支。全案合流后由树干队长调用 `bbx_review(repo, branch)`，纯汇总树干由主控调用。默认只传这两键，仅有现场增量时补充 `focus`。审查引擎决定并行方式，提示词仅在信封 `multi_agent == true` 时执行 Map-Reduce。运行时校验 `child_wt` 干净，冻结 `HEAD` 与 `base_ref` 两个 OID，只读归档报告并经 CAS 追加至 `reviews[]`。按 Git OID 与契约版本识别 `UNREVIEWED` / `FRESH` / `HEAD_ADVANCED` / `MAIN_DRIFTED` / `CONTRACT_CHANGED`。

以 `bbx_review` 回执的 `repo_head_sha` 为 `reviewed_sha` 唯一依据。仅基准漂移时重新取证并复验，修复轮次维持原值。对 `ISSUES_FOUND`，队长每次获派最多补派 2 轮 `bbx_submit`，经 `bbx_wait` 吸纳后复审，分支快照挂载最新 `prior_review`。到窗口上限、原地打转、越界或取不到有效证据时立即交回实证。主控仅在根因明确、修复收敛且遵守锁定 Plan 与 `protect` 时自主续批，最多再批 3 个窗口，累计至多 8 轮。同一分支的同步复验中，已用轮次继续计入。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx review <repo> --branch feat/<slug>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --multi-agent --agy-session <cid> --prompt-text "<discovery_question>" --out <discovery_out>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <child_wt> --sandbox cow --agy-session <cid> --prompt-text "<diagnostic_check>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --agy-session <cid> --instructions <conductor_prompts>/PLAN_AUDIT_PROMPT.md --prompt <plan_scope> --out <audit_out> --model gpt-6.3-astra --effort <level>
```

## 主控确认与守卫排障

主控的 `update-spec` 返回宿主 `ask`。按 `guard-policy.json` 的 `host_confirmation`，`merge-main`、`git push`、`gc --apply`、发布脚本 `publish-release.sh` 和 `publish-plugin-release.sh`、宿主程序 `sudo`、`su`、`launchctl`、`security`、`osascript` 触发 `force_ask`。

`git merge`、`git pull`、`git rebase`、`git cherry-pick`、`git reset`、`git update-ref`、`git read-tree`、`git am`、`git filter-branch`、`git filter-repo`、`git replace` 触发 `force_ask`。其中，在已检出的 `feat/*` 上通过守卫检查的非交互合并可免确认。

遇到误拦，先核对 PAP 的 `guard-policy.json` 与本地追加的 `deny_roots`，再查 PIP 的会话身份、分支锁与工作区绑定。按 `policy_id` 定位回合权限，按 `rule` 追查 PDP（`security_guard`）的裁决。裁决正确但执行异常时，检查 PEP 的宿主钩子、线程 Seatbelt 与热池 RPC 审批。

## `bbx_merge_branch` 树内合流与 `bbx_merge_main` 主干交付

委派与 Plan 子分支 `gate` 均须冻结 `make check-fast` 与聚焦子系统单测，通过确定性 `gate` 后即可交卷，子支队长与副队长不调用 `bbx_review`。队长用只读 Git 确认 `child_wt` 干净且 `verified_sha == HEAD`。主控用 `bbx_merge_branch` 顺次合回冻结父分支，无需人工确认。运行时核验租约、工作树、父子 `protect` 并集与子分支门禁，仅复用同一 SHA 和 `contract_version` 的绿灯证据。

可快进时直接快进。分叉后改动文件零交集时，运行时用内存 `git merge-tree` 生成二父合并提交。文件重叠报 `MERGE_OVERLAP_REQUIRES_SYNC`，由原队长在 `child_wt` 同步冻结的 `base_ref` 并重验子分支门禁。文本冲突报 `MERGE_CONFLICT`，上游触及 `protect` 时交主控处理。

主控在已检出 `feat/*` 的工作树执行原生 Git 合并时，用 `git merge --no-edit <ref>` 显式禁用编辑器。通过守卫配置检查后，显式提交消息、最终生效的 `--ff-only` 或 `--no-commit` 也可免确认。解决冲突并暂存后，用 `env GIT_EDITOR=: git merge --continue` 继续合并，直接执行 `git merge --continue` 会触发确认。

树干 `bbx_review` 在隔离 CoW 检出中执行冻结的总门禁 `make check`。即使树干只做合流，`trunk_final` 也对照一手 `plan`（无计划时以冻结的 `branch_goal` 为准）逐项核验交付。结合 `merged_children` 与 `trunk_direct_commit_files` 检查委派成果（含 `takeover`）、跨支接口与无人认领的任务。

修复轮仅在同一实例的目标与契约不变、历轮 SHA 和合流落点连续可追溯至覆盖整树的 `trunk_final` 时，才用 `incremental` 复核上轮问题与修复差异。证据断链或新增合流（即使 SHA 相同）均重进 `trunk_final`。

禁止把“干活审代码，汇总只跑总测试”作为树干交付依据。整树审查链覆盖全部合流、上轮 `PASS` 且 `intent_aligned == true` 时，运行时若证明本次仅零交集同步 `main`，可用 `gate_only_skip` 免调模型，仍须通过最新总门禁。两种合入都支持封存或用 `--cleanup` 清理，重建同名分支轮换 `instance_id`。

需要将树干合回主干时，先确认工作树干净、审查为 `FRESH`、`PASS` 且 `intent_aligned == true`、`reviewed_sha == verified_sha == HEAD`，在同回合正文按下方模板呈报五项 PR 审阅摘要，再用 `bbx_merge_main` 提交完整 `verified_sha` 触发 `force_ask` 确认。子分支只能走 `bbx_merge_branch`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx merge-branch <repo> feat/<plan>--<sub> <verified_sha> --cleanup
~/.gemini/config/plugins/bbx-runtime/bin/bbx merge-main <repo> feat/<slug> <verified_sha> --cleanup
```

### PR 审阅摘要

```markdown
## PR 审阅摘要

- **合入目标**：`<branch>` → `main`（`<7位SHA>` · 可快速合入 / `<或具体阻塞状态>` · `<N> 文件 +<ins>/-<del>`）
- **核心变化**（每条写清主语，只说能力与边界变化，不列函数名与实现细节，最多 4 条）：
  - `<主体> <变化了什么>`
- **验证情况**（每条写清主语，默认全过才提交，只报告出现过的问题与处理结果；无异常则写「全部验证均已通过，未发现问题」）：
  - `<主体> <发现的问题与修复复审结果>`
- **风险与假设**（每条写清主语，用自然语言分点写清实际限制，不用内部黑话。若树干审查或合入预检返回非空 `hotspot_advisories`，附一行文件体量提示供用户知悉，不阻断合入。无风险、假设或提示则写「无」）：
  - `<主体> <存在的前提或限制>`
- **待办 / 后续**（每条写清主语，分点写清合并后的具体动作；无则写「无」）：
  - `<主体> <接下来需要做什么>`
```

## `bbx_status`、高频恢复与清理

`bbx_status` 严格只读，不建锁、不改权限、不吸纳或释锁。`bbx_status` 不传 `run_id` 时返回活跃分支快照审查状态、近期批次与合入摘要。传 `pool=true` 查热池，`probe=true` 跑健康探测，`stats=true` 查近期统计。

观测面板仅用 CLI 的 `bbx status <repo> --observer` 无锁读取脱敏快照，禁止与 `--probe`、`--stats`、`--pool` 或切片参数混用。坏记录计数非零时保留告警。另查 `bbx status --pool` 时，`reachable=false` 表示失联，不能据此判定空闲。

以下恢复操作受同一租约内核约束，禁止无租约启动或发布。

- **`bbx_run`**：`continue=true` 恢复绑定会话，可传 `findings` 并设 `auto_stage=true`；切片语义冲突用 `rebase_target=true` 交回原热会话修正。
- **`bbx_land_batch`**。设置 `handoff=true` 先合入兼容切片并返回 `pending_slices` 和 `conflicted_slices`，后续整合按队长规程执行。完整合流模式遇到共享验测失败时阻断目标引用推进。
- **`bbx_update_spec`**：提交最小规约补丁（保留全部锁内保护项，改范围强制重核 `X` 互斥；主控调用走 `ask`）。
- **`bbx_reverify`**：候选提交未变且仅修正 `verify_cmd` 或清理脏树时直接复验落票。
- **`recast` / `gc`（CLI 专用）**：越界历史或损坏元数据用 `recast` 重铸；`gc` 查看可回收工作树、引用与已封存分支快照，仅主控可用 `gc --apply`（`force_ask`）执行清理。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx status <repo> <run_id> <slice_id>
~/.gemini/config/plugins/bbx-runtime/bin/bbx status --pool
~/.gemini/config/plugins/bbx-runtime/bin/bbx status --probe --stats
~/.gemini/config/plugins/bbx-runtime/bin/bbx run <repo> <run_id> <slice_id> --continue --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx land-batch <repo> <run_id> --handoff
~/.gemini/config/plugins/bbx-runtime/bin/bbx run <repo> <run_id> <slice_id> --rebase-target --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx update-spec <repo> <run_id> <slice_id> --patch '{"verify_cmd":"<verify_cmd>"}'
~/.gemini/config/plugins/bbx-runtime/bin/bbx reverify <repo> <run_id> <slice_id> --auto-stage
~/.gemini/config/plugins/bbx-runtime/bin/bbx recast <repo> <run_id> <slice_id> --reason "<reason>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx gc <repo>
```
