---
trigger: model_decision
description: BBX 隔离编队、确定性分支快照、异常恢复、验测交付与审查手册。
---

# BBX 派工与合流手册

CLI 除下表 15 项外另有 `lead`、`recast`、`gc`。示例可用 `BBX_RUNTIME_BIN` 指定入口。MCP 仓库和文件用宿主绝对路径。`--out` 禁止写入 `child_wt`，`bbx_exec` 提示词和 Schema 文件须在受管检出外。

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

仅主控用 `bbx_branch` 创建 `child_wt`，冻结 `base_ref`、`protect`、`plan` 路径或 `goal`、`gate`。`brain/<cid>/` 下的计划自动关联会话。树干默认从 `main` 创建，子支用 `--base` 指定树干。获准修改保护或门禁后重调，省略 `--base` 保留基准。换基准须重建实例，手工重建同名分支需清历史时用 `--reset`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<slug> --plan <plan_file> --gate "<gate_cmd>" --protect '["AGENTS.md","docs/architecture.md","tests/contracts/**"]'
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<plan>--<sub> --base feat/<plan> --goal "<child_goal>" --gate "<child_gate>"
```

AGY 主控按 [GEMINI.md](GEMINI.md#动码与交付) 选模，首行仅传分支锁，禁重抄计划或要求无限返工。

### 单层委派

按[队长规程](../agents/bbx-squad-lead.md#动态委派-agy-副队长与终验前工作窃取)处理委派、退租和接管。`open` 传父支，可附 `read_pins` 与额外 `protect`，其余动作传返回的 `child_branch`。副队长仅可 `shrink` 或 `escalate`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action open --branch feat/example --deputy-id search --allow src/search.py,src/index.py --goal "完善搜索与索引" --gate "<child_gate>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action shrink --branch feat/example--dep-search --allow src/search.py
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action escalate --branch feat/example--dep-search --reason "依赖越界"
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action takeover --branch feat/example--dep-search --draft-sha <frozen_draft_sha>
~/.gemini/config/plugins/bbx-runtime/bin/bbx delegate <repo> --action abort --branch feat/example--dep-search --reason "副队长失联"
```

### Codex 主控派遣 AGY 队长

树干与子支登记时均传 `--coordinator codex`。按 [Codex 主控规程](../prompts/CODEX.md) 选档。同一实例同一契约版本只启动一次，续批或同步须沿用回执的 `conversation` 和原档位。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<slug> --coordinator codex --plan <plan_file> --gate "<gate_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier flash
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier flash --conversation <cid> --action sync
~/.gemini/config/plugins/bbx-runtime/bin/bbx lead <repo> --branch feat/<slug> --tier flash --conversation <cid> --action repair
```

`bbx lead` 按 `base_ref` 验收。子支核对交付状态与 `verified_sha`，树干还需本次新归档且经快照复核的 `review`。无有效交卷时保留会话并报告错误与实证，禁止替换队长。`relay_usage` 只计回传会话用量，勿与队长、工兵或审查重复累计。`relay_duration_ms` 含等待时间。

## `bbx_submit` 登记与隔离派工

- 从快照继承 `plan`、`goal`、`agy_session_dir` 与最新 `prior_review`。只读明确引用的计划和报告，禁扫会话日志。`plan_role="background_only"` 时以 `branch_goal` 为主。批次 `protect`、快照 `protect` 与每片的 `scope.protected` 自动取并集。
- 单批至多 4 片并行。所有并行分支与委派共用单热池，在途写工兵软上限为 12，总回合槽位为 16。每条目标分支只设一名 `bbx_wait` 吸纳者。
- 传 `repo`、`branch`、唯一 `request_id` 和聚焦离线 `verify_cmd`。原参返原票，异参报 `REQUEST_CONFLICT`。CLI 存逐片票据，MCP 存完整回执。用 `request_id`、`run_id`、`ticket_defaults` 和 `tickets[i]` 还原 `binding`。票据仅证登记。遇 `lease_index_warning` 或断连凭原票续等，禁换号重派。`evidence_incomplete=true` 须查完整回执或归档报告。
- 单片用 `allow`。`worker:readonly` 禁 Shell。`context_refs` 按 `base_sha` 读仓内相对路径、通配或 `path:start-end`（从 1 起，含两端）。缺文件列入 `missing_context_refs`，显式行段越界或缺文件均报错。大文件或宽匹配先看骨架。`need_context` 同租约同会话用 `reads`（`path`、`start_line`、`end_line`）补读，起行有效时末行钳至文件尾。0 字节空文件从第 1 行读返回 `line_count=0`、`text=""` 并钉读，缺文件返回 `missing=true`，不钉读、不中断。补读不扣返工次数，超限报 `CONTEXT_ROUNDS_EXCEEDED`。
- 多片用扁平 `slices` 数组。同支同基准、写集互斥且可共进退时合批，减少重复准入。需独立发票或首票即触发下游时逐片提交。各片填 `slice_id`、`scope.allowed`，按需加 `intent`、`context_refs` 与 `read_pins`，缺省 `verify_cmd` 继承顶层值。禁混传顶层 `allow`、`context_refs` 或 `read_pins`。队长用[内联示例](../agents/bbx-squad-lead.md#3-多波次派工与自治恢复)，CLI 脚本可用 `--slices-file`。
- `ScopeLease` 的 `X` 按路径排他写，覆盖新建与重命名双端。NFD 与大小写折叠后不能证明互斥时合片或分波。`R-pin` 固定 `read_pins`，实际读取另记 `dynamic_read_pins`，不改原票。
- 省略 `edits` 由工兵提出编辑。已知精确改动可在 `slices[]` 或 `bbx_update_spec` 的 `patch` 内传非空 `edits`，跳过模型。每项指定 `op` 与 `path`。`create` 给 `new` 全文，`edit` 给唯一非空 `old` 与替换 `new`，`delete` 删除原文件，`rename` 从 `from_path` 移到 `path`。内联 `edits` 禁传 `null` 或 `[]`。宿主统一合成纯 Git 候选并审计。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx submit <repo> --branch feat/<slug> --request-id <request_id> --allow '["src/search.py"]' --context-refs '["src/search.py","src/api.py:1-20"]' --read-pins '["src/api.py"]' --verify-cmd "<verify_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx submit <repo> --branch feat/<slug> --request-id <request_id> --slices-file <slices_file> --verify-cmd "<default_verify_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx submit <repo> --branch feat/<slug> --request-id <request_id> --verify-cmd "<verify_cmd>" --slices '[{"slice_id":"init","scope":{"allowed":["src/__init__.py"]},"edits":[{"op":"create","path":"src/__init__.py","new":""}]}]'
```

## `bbx_wait` 吸纳与 `bbx_abort` 中止

- `bbx_wait` 按分支执行 `wait_any`，可用 `lease_ids` 限票。`timeout_sec` 默认 540 秒，超时续等，禁中止或重派。同一 `run_id` 就绪片按 `planned_slices` 成组。组终态用 `verify_many` 验本组及同批已吸纳片的去重命令。
- 整组结算，逐票核对 `local_verify`、`join_verify`、`group_lease_ids` 和 `group_landed_oid`。续等取余票，收齐再从新 HEAD 派下一波，中途禁止 `merge-main`。新批将同支已吸纳旧票标为已报。
- 组验失败时保序二分。遇 `BASELINE_VERIFY_FAILED` 保留 `SUBMITTED` 票，先排查并修复基线，再凭原票 `bbx_wait` 续等。定位首败片后先发布健康前缀，仅首败片转 `ESCALATED`，后续片续等。按 `failure_attribution` 的 `failure_class`、`failed_cmd`、`tree_oid`、`contributing_slices` 排查自验失败、命令不稳定、前序回归、多片交互或基线推进影响。
- 读集漂移片报 `API_PIN_DRIFT` 并升级。脏树（`DIRTY_WORKTREE`）或分支头失配禁覆盖。组发布中断用 `bbx_wait` 对账，禁用 `bbx_land_batch` 接管 `absorb_group`。
- `bbx_abort` 指定单个 `lease_id`，可附 `reason`。`UNKNOWN` 保留写占位，禁止重派或复用工作区。须取得所有已执行子回合的池端停止确认或核验外部 `binding` 实证才能解封，进程退出不能证明工兵已停。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx wait <repo> --branch feat/<slug> --lease-ids '["<lease_id>"]' --timeout-sec 540
~/.gemini/config/plugins/bbx-runtime/bin/bbx abort <repo> --branch feat/<slug> --lease-id <lease_id> --reason "<reason>"
```

## `bbx_review` 树干出口审查与 `bbx_exec` 探路排障

- `bbx_consult` 仅供无锁宿主子代理只读咨询。传仓库、问题，可选档位和并行开关。超过 16 KiB 仅返首尾，用 `read_file` 分段读 `out` 归档。
- 广域摸底用 `bbx_exec` 的 `readonly` 和 `multi_agent=true`，薄接线或解冲突后可在 `child_wt` 用 `cow` 隔离快验。薄接线提交后须在受管检出运行冻结的 `gate` 并核对提交。探查不授予合入资格。计划核验见 [bbx-plan-max](../skills/bbx-plan-max/SKILL.md)。
- 开审、归档与合入前均须复核零未处置租约。仅 `base_ref == refs/heads/main` 的树干可送审。全案合流后树干队长调用 `bbx_review(repo, branch)`，纯汇总树干由主控调用。审查范围由快照证据决定，`focus` 仅传现场关注点，不改变比较基准。预检执行冻结的仓库总门禁，审查须对照计划或目标覆盖未审子支、委派和跨支接缝。报告只读归档在工作树外。
- `reviewed_sha` 只取回执的 `repo_head_sha`。仅基准漂移时重新取证并复验，已用轮次继续计入。`ISSUES_FOUND` 时按最新 `prior_review` 派工修复，吸纳后复审。窗口用尽、打转、越界或缺证时交回实证，按各主控规程裁决续批。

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

- 委派与 Plan 子支冻结 仓库快速检查加聚焦单测，通过 `gate`、工作树干净且 `verified_sha == HEAD` 即交卷。主控合 Plan 子支，主队长合直属委派支，均用 `bbx_merge_branch` 顺次合回冻结父支，无需人工确认。
- 可快进或分叉后改动文件零交集时直接合回。`MERGE_OVERLAP_REQUIRES_SYNC` 时交原队长在 `child_wt` 同步 `base_ref` 并重验。`MERGE_CONFLICT` 时先解冲突，上游触及 `protect` 交主控处理。
- 主控在已检出的 `feat/*` 上用 `git merge --no-edit <ref>`。守卫配置检查通过时，显式提交消息、最终生效的 `--ff-only` 或 `--no-commit` 也可免确认。解冲突并暂存后用 `env GIT_EDITOR=: git merge --continue`，直接 `git merge --continue` 会触发确认。
- 树干合入前确认工作树干净、`FRESH`、`PASS`、`intent_aligned == true` 且 `reviewed_sha == verified_sha == HEAD`。同回合正文先按下方模板呈报，再用 `bbx_merge_main` 提交完整 `verified_sha` 触发人工确认。两种合入均可用 `--cleanup`，合入主干时自清树干与已合子支的干净底稿。收尾用 `bbx gc <repo>` 巡检。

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

- `bbx_status` 严格只读，不建锁、不改权限、不吸纳或释锁。`bbx_status` 不传 `run_id` 时返回活跃分支快照审查状态、近期批次与合入摘要。传 `pool=true` 查热池，`probe=true` 跑健康探测，`stats=true` 查近期统计。
- 本机用户在 BBX 仓根运行 `./bbx-observer/bin/bbx-observer` 或 `make observe` 启动只读面板。队长与副队长禁借面板读取会话日志。非活动记录默认展示 6 小时，`UNKNOWN` 与坏记录计数非零时常驻告警。长任务收尾须凭 `bbx_status` 与未决清单核销，禁凭空白面板推定无失败。`bbx status --pool` 返回 `reachable=false` 表示失联，不能判定空闲。
- 恢复时禁止无租约启动或发布。

- **`bbx_run`**。`continue=true` 续会话，可传 `findings`、设 `auto_stage=true`。`rebase_target=true` 变基，干净非空则重铸复验。仅同权限普通 UTF-8 文本冲突交工兵，其余报 `REBASE_NON_TEXT_CONFLICT`。
- **`bbx_land_batch`**。中断后重试对账，撤销未发布日志并重检。读集漂移或共享验测失败阻断完整合流。`handoff=true` 先合入兼容片，返回 `pending_slices`、`conflicted_slices` 和 `conflict_diagnostics`。
- **`bbx_update_spec`**。补丁含 `edits` 时须同时提交完整 `scope`（`allowed`、`protected`），保留锁内全部保护项。改范围须重核 `X` 互斥。编辑变化后用 `bbx_run` 重新合成。
- **`bbx_reverify`**。候选未变，仅改 `verify_cmd` 或清理脏树时复验落票，也可完成 `pending_stage`。
- **`recast` / `gc`（仅 CLI）**。`recast` 核验来源与暂存引用后可撤销任意未合流暂存或中断变基，保留历史回合和已用次数。干净重放免扣次数。`gc` 列出可回收工作树、引用和封存快照，仅主控可用 `gc --apply`。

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
