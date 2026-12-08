---
trigger: model_decision
description: BBX 隔离编队、确定性分支快照、异常恢复、验测交付与审查手册。
---

# BBX 派工与合流手册

主控使用 10 个原生 MCP 工具。CLI 提供对应的 10 个子命令及 `recast`、`gc`，共 12 个。示例使用 `~/.gemini/config/plugins/bbx-runtime/bin/bbx`，设置 `BBX_RUNTIME_BIN` 时改用该变量指向的可执行文件。MCP 的仓库和文件参数传宿主绝对路径。`bbx_review` 自动从同快照只读 `bbx-conductor/prompts/` 加载审查提示词与 `CODE_REVIEW_SCHEMA.json`，并将归档报告自动落盘至工作树外的受控只读 `scratch/` 或临时目录（`--out` 同样禁止写入 `child_wt`）；`bbx_exec` 的提示词与 Schema 参数同样严禁指向 `child_wt` 或切片工作树。

| 用途 | MCP 工具 | CLI 等价入口 |
| --- | --- | --- |
| 核心 · 立分支与冻结快照（仅主控） | `bbx_branch` | `bbx branch` |
| 核心 · 隔离派工 | `bbx_work` | `bbx work` |
| 核心 · 分支收口审查 | `bbx_review` | `bbx review` |
| 核心 · 探路核验与沙箱快验 | `bbx_exec` | `bbx exec` |
| 核心 · 合回主干 | `bbx_merge_main` | `bbx merge-main` |
| 核心 · 查询状态 | `bbx_status` | `bbx status` |
| 恢复 · 运行或续跑切片 | `bbx_run` | `bbx run` |
| 恢复 · 合流到交付分支 | `bbx_land_batch` | `bbx land-batch` |
| 恢复 · 更新切片规约 | `bbx_update_spec` | `bbx update-spec` |
| 恢复 · 复验与落票 | `bbx_reverify` | `bbx reverify` |

## `bbx_branch` 确定性分支快照与三层交付

主控唤起 [bbx-squad-lead](../agents/bbx-squad-lead.md) 前，先调用 `bbx_branch` 一次性创建 `child_wt` 并在 `.git/bbx/instances/` 单文件快照中原子冻结 `protect`、一手 `plan` 路径（位于 `brain/<cid>/` 时自动推导 `agy_session_dir`；跳过 `/plan` 的常规任务传 `goal`）和分支总门禁 `gate`。用户中途批准调整保护边界或门禁时，主控重调 `bbx_branch` 原地递增 `contract_version` 更新快照（外部手工重建同名分支需清空历史时可加 `--reset`）；队长无权调用 `bbx_branch`。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx branch <repo> --branch feat/<slug> --plan <plan_file> --gate "<gate_cmd>" --protect '["AGENTS.md","docs/architecture.md","tests/contracts/**"]'
```

随后主控按编排复杂度选模（无详案、多波次依赖演进或复杂跨片薄接线恢复选 `inherit`；其余主控已给详案的单波次或清晰并行分支选 `flash`，与底层代码复杂度无关），首行仅传分支锁唤起队长，禁止重抄计划正文或 `AGENTS.md` 规则，禁止下达「直到 `PASS`」的无上限返工指令：

```text
[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]
```

## `bbx_work` 隔离派工

`bbx_work` 自动从分支快照读取 `plan`（或 `goal`）、`protect`、`agy_session_dir` 以及审查打回（`ISSUES_FOUND`）后的最新 `prior_review` 报告路径（批次 `protect`、快照 `protect` 与每片的 `scope.protected` 自动取并集，零拷贝共享 `brain/` 一手原件）。

- **N=1 单任务**。分支已通过 `bbx_branch` 初始化时，仅传 `repo`、`branch` 和聚焦离线 `verify_cmd`（3 键），默认省略 `intent`；可用 `allow` 收窄写入范围，通过仓库相对路径 `context_refs` 指向接口与测试（严禁传宿主 `brain/` 或绝对路径）。
- **N>1 并行切片**。MCP 用扁平 `slices` 数组（CLI 脚本亦可用 `--slices-file`），按互不重叠的写入范围填写 `slice_id`、`scope.allowed` 与按需的模块边界短注 `intent`、`context_refs`。切片缺省的 `verify_cmd` 自动继承顶层值。
- **单片候选竞跑**。支持 `race=2` 或 `race=3` 独立工作树同规约择一落票；若 `verify_cmd` 引用仓内测试脚本，用 `protect` 覆盖该文件。

多波次派工共用同一个 `feat/<slug>`，本波合流后从新 HEAD 派下一波，中途禁止 `merge-main`。切片 `verify_cmd` 在不含 `.git`、`.git/info/exclude` 与未追踪本地配置的干净临时检出副本执行，所有来源的 `verify_cmd` 与 `gate` 均经同源静态校验。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --verify-cmd "<verify_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --slices-file <slices_file> --verify-cmd "<default_verify_cmd>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx work <repo> --branch feat/<slug> --intent "<intent>" --verify-cmd "<verify_cmd>" --race 2 --protect '["AGENTS.md","docs/architecture.md","tests/contracts/**"]' --agy-session <cid>
```

## `bbx_review` 分支收口审查与 `bbx_exec` 探路排障

无详案广域摸底用 `bbx_exec(sandbox="readonly", multi_agent=true, prompt_text=...)`；`handoff` 薄接线或解冲突后需要一次性隔离快验排障时可在 `child_wt` 调用 `bbx_exec(repo=<child_wt>, sandbox="cow", prompt_text=...)`；主控单发计划核验用 `bbx_exec(sandbox="readonly")` 配合 `PLAN_AUDIT_PROMPT.md`。

波次全部合流后，队长调用 `bbx_review(repo, branch)`（2 键省略态；仅存在 `handoff` 薄接线等现场增量点时填简短 `focus`，跨多模块或多套重门禁时加 `multi_agent=true`）。运行时校验已登记 `child_wt` 干净、双 OID 原子定格 `HEAD` 与 `refs/heads/main`、自动落盘只读归档报告并通过 CAS 追加至分支快照 `reviews[]`（实时比对 Git OID 与契约版本识别 `UNREVIEWED` / `FRESH` / `HEAD_ADVANCED` / `MAIN_DRIFTED` / `CONTRACT_CHANGED`）。

以 `bbx_review` 回执的 `repo_head_sha` 为 `reviewed_sha` 唯一依据。仅主干基准漂移时重调 `bbx_review` 刷新 `main_base_sha` 重取证据，禁止补派 `bbx_work`，修复轮次维持原值。其余 `ISSUES_FOUND` 最多补派 2 轮 `bbx_work` 并用 `bbx_review` 复审（分支快照自动挂载最新阻断 `prior_review`）。第 2 轮复审仍有阻断项、无有效回执或受审 SHA 无法对齐当前 HEAD 时，队长立即停手按实交回（门禁未过可留空 `verified_sha`），主控不得调用 `merge-main`，呈报用户裁决。

```text
~/.gemini/config/plugins/bbx-runtime/bin/bbx review <repo> --branch feat/<slug>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --multi-agent --agy-session <cid> --prompt-text "<discovery_question>" --out <discovery_out>
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <child_wt> --sandbox cow --agy-session <cid> --prompt-text "<diagnostic_check>"
~/.gemini/config/plugins/bbx-runtime/bin/bbx exec <repo> --sandbox readonly --agy-session <cid> --instructions <conductor_prompts>/PLAN_AUDIT_PROMPT.md --prompt <plan_scope> --out <audit_out> --effort <level>
```

## `bbx_merge_main` 主干交付

队长在 `child_wt` 用只读 Git 做确定性预检确认工作树干净且 `reviewed_sha == verified_sha` 等于分支 HEAD 后交卷。主控等全部并行分支交卷后顺次预检快进条件并合入；分叉时用 `send_message` 让原队长在 `child_wt` 执行 `git merge main` 并调 `bbx_review` 复验（沿用同一 2 轮上限，已用轮次继续计入；上游触及 `protect` 文件由主控处理）。合入成功时 `bbx_merge_main` 按 `instance_id` 同步封存或清理分支快照，重建同名分支强制轮转新 `instance_id`。

需要合回主干时，先在同回合正文按下方模板呈报五项 PR 审阅摘要，再用 `bbx_merge_main` 提交完整 `verified_sha` 触发 `force_ask` 确认。

```text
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
- **风险与假设**（每条写清主语，用自然语言分点写清实际限制，不用内部黑话；无则写「无」）：
  - `<主体> <存在的前提或限制>`
- **待办 / 后续**（每条写清主语，分点写清合并后的具体动作；无则写「无」）：
  - `<主体> <接下来需要做什么>`
```

## `bbx_status`、高频恢复与清理

`bbx_status` 不传 `run_id` 时返回活跃分支快照审查状态、近期批次与合入摘要（常规冷启动无需空跑 `bbx_status`）；传 `pool=true` 查热池，`probe=true` 跑健康探测，`stats=true` 查近期统计。

- **`bbx_run`**：`continue=true` 恢复绑定会话，可传 `findings` 并设 `auto_stage=true`；切片语义冲突用 `rebase_target=true` 交回原热会话修正。
- **`bbx_land_batch`**：设置 `handoff=true` 在已登记 `child_wt` 修薄接线（最多 1 轮返工）。
- **`bbx_update_spec`**：提交最小规约补丁（保留全部锁内保护项；主控调用走 `ask`）。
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
