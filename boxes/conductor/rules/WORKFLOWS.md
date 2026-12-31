---
trigger: model_decision
description: BBX 隔离编队、确定性分支快照、异常恢复、验测交付与审查手册。
---

# BBX 派工与合流手册

CLI 另有 `lead`、`recast`、`gc`，入口可用 `BBX_RUNTIME_BIN` 指定。MCP 用宿主绝对路径。`--out` 禁止写入 `child_wt`，`bbx_exec` 提示词和 Schema 文件须在受管检出外。

| 用途 | MCP 工具 | CLI 等价入口 |
| --- | --- | --- |
| 冻结分支快照 | `bbx_branch` | `bbx branch` |
| 单层委派与回收 | `bbx_delegate` | `bbx delegate` |
| 异步派工取票 | `bbx_submit` | `bbx submit` |
| 有界等待与吸纳 | `bbx_wait` | `bbx wait` |
| 中止或核验解封 | `bbx_abort` | `bbx abort` |
| 树干审查 | `bbx_review` | `bbx review` |
| 只读咨询 | `bbx_consult` | `bbx consult` |
| 探路与快验 | `bbx_exec` | `bbx exec` |
| 合回主干 | `bbx_merge_main` | `bbx merge-main` |
| 合回冻结父支 | `bbx_merge_branch` | `bbx merge-branch` |
| 查询状态 | `bbx_status` | `bbx status` |
| 续跑切片 | `bbx_run` | `bbx run` |
| 批次合流 | `bbx_land_batch` | `bbx land-batch` |
| 更新规约 | `bbx_update_spec` | `bbx update-spec` |
| 复验落票 | `bbx_reverify` | `bbx reverify` |

## `bbx_branch` 冻结分支快照

仅主控创建 `child_wt`，冻结 `base_ref`、`protect`、`plan` 路径或 `goal`、`gate`。`brain/<cid>/` 计划自动关联会话。树干默认基于 `main`，子支用 `--base` 指定树干。获准改保护或门禁后重调，省略 `--base` 保留基准。换基准须重建实例，同名分支重建需清历史时用 `--reset`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<slug> --plan <plan_file> --gate "<gate_cmd>" --protect '["AGENTS.md","docs/architecture.md","tests/contracts/**"]'
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<plan>--<sub> --base feat/<plan> --goal "<child_goal>" --gate "<child_gate>"
```

AGY 主控按 [GEMINI.md](GEMINI.md#动码与交付) 选模，首行仅传分支锁，禁重抄计划或要求无限返工。

### 单层委派

按[队长规程](../agents/bbx-squad-lead.md#动态委派-agy-副队长与终验前工作窃取)委派。`open` 传父支，可附 `read_pins` 和 `protect`，其余动作传 `child_branch`。副队长仅可 `shrink` 或 `escalate`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action open --branch feat/example --deputy-id search --allow src/search.py,src/index.py --goal "完善搜索与索引" --gate "<child_gate>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action shrink --branch feat/example--dep-search --allow src/search.py
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action escalate --branch feat/example--dep-search --reason "依赖越界"
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action takeover --branch feat/example--dep-search --draft-sha <frozen_draft_sha>
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action abort --branch feat/example--dep-search --reason "副队长失联"
```

### Codex 主控派遣 AGY 队长

树干与子支均传 `--coordinator codex`，按 [Codex 主控规程](../prompts/CODEX.md) 选档。每实例每契约版本只启动一次，续批和同步沿用 `conversation` 与原档位。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<slug> --coordinator codex --plan <plan_file> --gate "<gate_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier flash
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier flash --conversation <cid> --action sync
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier flash --conversation <cid> --action repair
```

`bbx lead` 按 `base_ref` 核对交付状态与 `verified_sha`，树干还需本次归档且经快照复核的 `review`。交卷无效时保留会话、报告错误与实证，禁换队长。`relay_usage` 只计回传会话，勿重复累计。`relay_duration_ms` 含等待。

## `bbx_submit` 登记与隔离派工

- 快照提供 `plan`、`goal`、`agy_session_dir` 和最新 `prior_review`。仅读所引计划与报告，禁扫日志。`plan_role="background_only"` 时以 `branch_goal` 为主。批次 `protect`、快照 `protect` 与每片的 `scope.protected` 自动取并集。
- 单批至多 4 片并行。所有分支与委派共用热池，工兵槽软上限为 12，总回合槽位为 16。每条目标分支只设一名 `bbx_wait` 吸纳者。
- 传 `repo`、`branch`、唯一 `request_id` 和聚焦离线 `verify_cmd`。同号原参返原票，异参报 `REQUEST_CONFLICT`。保存 `request_id`、`run_id` 和 `tickets`，逐票核对 `lease_id`、`slice_id`、`branch`、`instance_id`、`state`。票据仅证登记。遇 `lease_index_warning` 或断连凭原票续等，禁换号。
- 单片用 `allow`。`worker:readonly` 禁 Shell。`context_refs` 按 `base_sha` 读相对路径、通配或 `path:start-end`（从 1 起，含两端）。缺文件记 `missing_context_refs`，显式行段缺文件或越界报错。大文件或宽匹配先看骨架。
- `need_context` 在原租约和会话用 `reads`（`path`、`start_line`、`end_line`）补读。起行有效时末行钳至文件尾。空文件从第 1 行读返回 `line_count=0`、`text=""` 并钉读，缺文件返回 `missing=true`，不钉读、不中断。补读不扣返工次数，超限报 `CONTEXT_ROUNDS_EXCEEDED`。
- Wave 0 冻结共享接口后，同域同支同基准、写集互斥且可共进退的子任务用同批 `slices[]` 并行。需独立发票或首票即触发下游时逐片提交。高碰撞注册表拆为独立分片输入，由 `make gen` 或薄接线汇总，禁止多片共写。
- 扁平 `slices` 各填 `slice_id`、`scope.allowed`，可加 `intent`、`context_refs`、`read_pins`，`verify_cmd` 默认继承顶层。禁混传顶层 `allow`、`context_refs` 或 `read_pins`。队长用[内联示例](../agents/bbx-squad-lead.md#3-多波次派工与自治恢复)，脚本可用 `--slices-file`。
- 每个 `ScopeLease` 只绑定一个线程会话。`X` 排他写含新增路径与重命名双端。NFD 与大小写折叠后无法证明互斥则合片或分波。`R-pin` 固定 `read_pins`，实际读取另记 `dynamic_read_pins`，不改原票。
- 省略 `edits` 由工兵拟稿。精确改动在 `slices[]` 或 `bbx_update_spec` 的 `patch` 内传非空 `edits` 跳过模型，禁传 `null` 或 `[]`。宿主合成纯 Git 候选并审计。
- 每项填 `op`、`path`。缺失路径用 `create`，既有 0 字节空文件或小文件整篇改写用 `replace`，均以 `new` 给全文。`replace` 仅改既有普通 UTF-8 文本，保留权限。`delete` 删文件，`rename` 从 `from_path` 移至 `path`。
- `edit` 给 `new`，锚点二选一。短文本用唯一非空 `old`，大块或重复文本用 `base_sha` 的 1-based 闭区间 `start_line..end_line`，禁越界、重叠或无变化。行段 `new=""` 连行尾删除，非空且未写末尾换行时沿用原末行终止符。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx submit <repo> --branch feat/<slug> --request-id <request_id> --allow '["src/search.py"]' --context-refs '["src/search.py","src/api.py:1-20"]' --read-pins '["src/api.py"]' --verify-cmd "<verify_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx submit <repo> --branch feat/<slug> --request-id <request_id> --slices-file <slices_file> --verify-cmd "<default_verify_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx submit <repo> --branch feat/<slug> --request-id <request_id> --verify-cmd "<verify_cmd>" --slices '[{"slice_id":"init","scope":{"allowed":["src/__init__.py","src/search.py"]},"edits":[{"op":"replace","path":"src/__init__.py","new":"from .search import LIMIT\n"},{"op":"edit","path":"src/search.py","start_line":2,"end_line":3,"new":"LIMIT = 20"}]}]'
```

## `bbx_wait` 吸纳与 `bbx_abort` 中止

- `bbx_wait` 按分支执行 `wait_any`，`lease_ids` 可限票。`timeout_sec` 默认 540 秒，超时续等，禁中止或重派。同一 `run_id` 就绪片按 `planned_slices` 成组。`absorb_group` 合成终树，`verify_many` 联验本组与同批已吸纳片的去重命令，通过后单次 CAS 发布。
- `ABSORBED` 按 `lease_id`、`landed_oid` 及成组时的 `group_lease_ids`、`group_landed_oid` 核销。`ESCALATED` 查 `local_verify`、`join_verify` 与 `failure_attribution`。收齐余票再从新 HEAD 派工，中途禁止 `merge-main`。新批将同支已吸纳旧票标为已报。
- 组验失败保序二分，先发布健康前缀，仅首败片升级，余片续等。按 `failure_class`、`failed_cmd`、`tree_oid`、`contributing_slices` 定位。`BASELINE_VERIFY_FAILED` 保留 `SUBMITTED`，修复基线后凭原票续等。
- 读集漂移报 `API_PIN_DRIFT` 并升级。`DIRTY_WORKTREE` 或分支头失配禁覆盖。组发布中断用 `bbx_wait` 对账，禁用 `bbx_land_batch` 接管 `absorb_group`。
- `bbx_abort` 传单个 `lease_id`，可附 `reason`。`UNKNOWN` 记录 `pool_instance_id`、`thread_id`、`turn_id`，保留写占位，禁重派或复用工作区。解封须全部已执行子回合获池端停止确认或外部 `binding` 核验，进程退出不足为证。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx wait <repo> --branch feat/<slug> --lease-ids '["<lease_id>"]' --timeout-sec 540
~/.gemini/config/plugins/bbx-runtime/bin/bbx abort <repo> --branch feat/<slug> --lease-id <lease_id> --reason "<reason>"
```

## `bbx_review` 树干出口审查与 `bbx_exec` 探路排障

- `bbx_consult` 仅供无锁宿主子代理只读咨询。正文超限只返首尾，分段读 `out`，失败查 `partial_out`。
- 广域探查用 `bbx_exec` 的 `readonly` 和 `multi_agent=true`。成功有 `out` 时读文件，否则读 `raw_text`。薄接线或解冲突可在 `child_wt` 用 `cow` 快验，提交后须跑冻结 `gate` 并核对提交。探查不授予合入资格。见 [bbx-plan-max](../skills/bbx-plan-max/SKILL.md)。
- 开审、归档与合入前复核零未处置租约。仅树干合流后由队长调 `bbx_review(repo, branch)`，纯汇总树干由主控调。审查范围由快照证据决定，覆盖未审子支、委派和跨支接缝。`focus` 仅传现场关注点，不改变比较基准。预检跑冻结总门禁。
- 从归档裁决回执取 `reviewed_sha` 与 `out`。`evidence_incomplete=true` 须查完整回执或归档，禁凭预览判通过。仅基准漂移时复验，已用轮次继续计入修复额度。`ISSUES_FOUND` 按最新 `prior_review` 派修后复审。额度用尽、打转、越界或缺证交主控裁决。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx consult <repo> --prompt-text "核对公开接口与调用方" --multi-agent
~/.gemini/config/plugins/bbx-runtime/bin/bbx review <repo> --branch feat/<slug>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --multi-agent --agy-session <cid> --prompt-text "<discovery_question>" --out <discovery_out>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <child_wt> --sandbox cow --agy-session <cid> --prompt-text "<diagnostic_check>"
```

## 主控确认与守卫排障

- 主控的 `update-spec` 返回宿主 `ask`。按 `guard-policy.json` 的 `host_confirmation`，`merge-main`、`git push`、`gc --apply`、发布脚本 `publish-release.sh` 和 `publish-plugin-release.sh`、宿主程序 `sudo`、`su`、`launchctl`、`security`、`osascript` 触发 `force_ask`。
- `git merge`、`git pull`、`git rebase`、`git cherry-pick`、`git reset`、`git update-ref`、`git read-tree`、`git am`、`git filter-branch`、`git filter-repo`、`git replace` 触发 `force_ask`。其中，在已检出的 `feat/*` 上通过守卫检查的非交互合并可免确认。
- 误拦先查 PAP 的 `guard-policy.json` 和本地 `deny_roots`，再查 PIP 会话身份、分支锁和工作区绑定。按 `policy_id` 查权限，按 `rule` 查 PDP（`security_guard`）裁决。执行异常查 PEP 宿主钩子、线程 Seatbelt 和热池 RPC 审批。

## `bbx_merge_branch` 树内合流与 `bbx_merge_main` 主干交付

- 委派与 Plan 子支的 `gate` 含仓库快检与聚焦单测。通过、树干净且 `verified_sha == HEAD` 即交卷。主控合 Plan 子支，主队长合直属委派支，用 `bbx_merge_branch` 顺次合回冻结父支，免确认。
- 可快进或分叉后改动文件无交集则直接合回。`MERGE_OVERLAP_REQUIRES_SYNC` 由原队长在 `child_wt` 同步 `base_ref` 重验。`MERGE_CONFLICT` 先解冲突，上游触及 `protect` 交主控。
- 主控在已检出的 `feat/*` 用 `git merge --no-edit <ref>`。守卫检查通过时，显式提交消息、生效的 `--ff-only` 或 `--no-commit` 也可免确认。解冲突暂存后用 `env GIT_EDITOR=: git merge --continue`，直接 `git merge --continue` 需确认。
- 树干须干净、`FRESH`、`PASS`、`intent_aligned == true` 且 `reviewed_sha == verified_sha == HEAD`。同回合先按模板呈报，再用 `bbx_merge_main` 传完整 `verified_sha` 触发人工确认。两种合入均可用 `--cleanup`，合入主干时清理树干与已合子支的干净底稿。最后用 `bbx gc <repo>` 巡检。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx merge-branch <repo> feat/<plan>--<sub> <verified_sha> --cleanup
~/.gemini/config/plugins/bbx-runtime/bin/bbx merge-main <repo> feat/<slug> <verified_sha> --cleanup
```

### PR 审阅摘要

```markdown
## PR 审阅摘要

- **合入目标**：`<branch>` → `main`（`<7位SHA>` · 可快速合入 / `<或具体阻塞状态>` · `<N> 文件 +<ins>/-<del>`）
- **核心变化**（每条写清主语，只述能力与边界，最多 4 条）
  - `<主体> <变化>`
- **验证情况**（每条写清主语，默认全过才提交。无异常写「全部验证均已通过，未发现问题」）
  - `<主体> <问题与修复复审结果>`
- **风险与假设**（每条写清主语，通俗说明限制。树干审查或合入预检的 `hotspot_advisories` 非空时附一行文件体量提示，不阻断合入。无则写「无」）
  - `<主体> <前提或限制>`
- **待办 / 后续**（每条写清主语，无则写「无」）
  - `<主体> <合并后动作>`
```

## `bbx_status`、高频恢复与清理

- 仓级 `bbx_status` 不传 `run_id` 时返回活跃分支快照审查状态，默认只返 `branches`。用 `bbx_status(repo, branch=...)` 点查，`branch` 与 `run_id`、`probe=true`、`stats=true` 互斥。单批默认只返每片末轮。用 `history=true` 或 CLI 查批次、合入摘要或历轮。`--history` 需 `repo` 或 `--stats`。
- 查询只读，不建锁、不改权限、不吸纳或释锁。`pool=true` 查热池，`probe=true` 探活，`stats=true` 查统计。`reachable=false` 表示失联，禁判空闲。
- `make observe` 打开只读面板，非活动记录默认展示 6 小时。正副队长禁读会话日志。凭 `bbx_status` 与未决清单核销，面板空白不足为证。
- 恢复须有租约才能启动或发布。
- **`bbx_run`**。`continue=true` 续会话，可传 `findings`、设 `auto_stage=true`。`rebase_target=true` 变基，干净非空则重铸复验。仅同权限普通 UTF-8 文本冲突交工兵，其余报 `REBASE_NON_TEXT_CONFLICT`。
- **`bbx_land_batch`**。中断后对账，撤销未发布日志并重检。读集漂移或共享验测失败阻断完整合流。`handoff=true` 先合兼容片，返回 `pending_slices`、`conflicted_slices` 和 `conflict_diagnostics`。
- **`bbx_update_spec`**。含 `edits` 须同传完整 `scope`（`allowed`、`protected`），保留锁内保护项。改范围重核 `X` 互斥，改编辑用 `bbx_run` 重合成。
- **`bbx_reverify`**。仅改 `verify_cmd` 或清理脏树时复验未变候选，也可完成 `pending_stage`。
- **`recast` / `gc`（仅 CLI）**。`recast` 核验来源与暂存引用后可撤销未合流暂存或中断变基，保留历史和已用次数。干净重放免扣次数。`gc` 列出可回收工作树、引用和封存快照，仅主控可用 `gc --apply`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx status <repo> --branch feat/<slug>
~/.gemini/config/plugins/bbx-runtime/bin/bbx status <repo> <run_id> <slice_id> --history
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
