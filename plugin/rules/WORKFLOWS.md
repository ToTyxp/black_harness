---
trigger: model_decision
description: BBX V8.0 runbook for the Chief Architect to dispatch isolated squads, verify the child branch, and merge into main after user approval. Also covers explicitly requested read-only review.
---

# BBX V8.0 主控三级分支派工与合流规程

本规程约束主对话 Chief Architect。安装命令位于 `~/.gemini/config/plugins/codex-blackbox/runtime`。编码切片派给 `bbx-squad-lead`，严禁调用 `invoke_subagent` 并选择 `self` 执行编码。队长负责派工、审验和交付，业务源码由编码员改动。

## 1. 工作区状态

参考最近的 `BBX Control` 状态，必要时调用 `python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py status --workspace <repo>`。`/bbx-panel` 在 `active` 与 `paused` 间启停。`active` 执行下列规程，`paused` 回到常规对话并暂停遥测。`scan` 仅刷新扫描结果。

## 2. 主 → 子 → 孙

所有安全围栏、路径红线、命令守卫与权限判断统一收敛至唯一安全真理源 `guards/`（母仓为 `plugin/guards/`）。业务与钩子脚本统一复用该目录的守卫与解析器，严禁分散复制路径黑名单或守卫、重复手写命令解析器、堆叠对抗式假沙箱。

1. **宿主主目录留在 `main`**。收到用户明确的改码或执行指令后，用 `worktree.sh child-create <repo> feat/<slug>` 建独立子工作区，支持多个对话窗口并行。按宪章在子工作区直接提交薄接口骨架、类型/Schema 契约、目录结构与少量共享入口桩。≤ 2 个文件的确定性同步或收尾可直通，多轮排障或核心业务、算法、状态机改动转派编队。
2. **由子分支基准创建孙克隆**。在薄桩提交后取子分支 HEAD 作为 `child_base_sha`，按模块执行下列命令。
   ```text
   worktree.sh create <repo> <run_id> <mod> <child_base_sha> --target-branch feat/<slug> --goal "<一句话总目标>"
   ```
   **顶层正交默认齐发**。可拆出 ≥ 2 个无重叠 `Allowed Scope` 时，同一回合批量调用 `worktree.sh create ... --goal "<一句话总目标>"` 并并发唤起各自的 `bbx-squad-lead`。各克隆使用同一句总目标，共享入口胶水先打薄桩或整批合入后收尾。
   - 队长派工首行使用 `[SUBAGENT_LOCK role=squad_lead task=<mod> wt=<wt_real> repo=<repo_real>]`，传入目标、`Allowed Scope`、`Protected Contracts`、指向可复用接口与测试的 `context_refs` 和定量验收不变量。
   - **直通档**。主控已摸清源码与验证细节时，可在 `<wt>/.task-tmp/dispatch.json` 预写合规 `kind: "initial"` 信封，并将信封的 `scope` 原样同步至 `<wt>/.task-tmp/scope.json`。队长确认预置合规后跳过启动桥接前的重复源码通读和重写首轮信封，直接调用 `codex-bridge.sh run-worker sol <wt> <wt>/.task-tmp/dispatch.json`，专注交卷后的 diff 审验与 `exit 73`、`exit 75`、`exit 79` 自治。
   - **探路档**。陌生大模块交队长探路组装信封。主控给出非主流设计背景原话，写清为什么反常规、哪些旧套路禁止退回。队长将原话原样直填 `disambiguation`，严禁二次缩写。
3. **孙合入子**。队长默认用 `stage-agile` 暂存，目标子分支指针保持原位。独立单切片兼容 `land-agile` 直合。孙合入子全程零弹窗，禁推 `main`。
   - 同一 `run_id` 与 `child_base_sha` 的本批子智能体未全部交卷收回前，主控严禁提前合流、直接改写子分支或执行 `git rebase main`。
   - 本批子智能体全部交卷收回并拿到各自的 `STAGED_AGILE=<sha>` 后，主控调用 1 次 `worktree.sh land-batch <repo> feat/<slug> --run-id <run_id> --cleanup`，将全批无重叠提交一次性原子合入子分支并同步子工作区，禁推 `main`。
4. **子验收后快进合入主干**。汇总各队 `assumptions`，消化跨模块偏差并消减重复架构。合流后用 `git diff --name-status <base>..HEAD` 检查顶层模块增删和公开入口变化。触发时只更新 `README.md`、`ARCHITECTURE.md` 相关 1~2 行，物理删除或归档本轮替代的旧规则和脚本。交付前清扫 `git status`，拦住临时文件、大资产与密钥。
   - 在子工作区跑 1 次全仓单测/E2E 真机验收，对账实际子分支 HEAD、验收基准及主干漂移。每次请求用户确认 `verified_sha` 合回 `main` 前，主控必须先检查本轮改动有无冗余，清理重复的守卫或解析器、被替代未删的旧代码、过度防御包装与无用胶水，重跑全仓验证与漂移对账，以通过验收的子分支 HEAD 为 `verified_sha`。**先在聊天正文用直白短条目总结本轮实际干了什么事与验证结果**（不硬打花哨表格、不只甩文档链接），呈请用户确认 `verified_sha` 后执行 `worktree.sh child-merge <repo> feat/<slug> <verified_sha> --cleanup`，乐观纯快进到 `main`。
   - 收口验收期间全局 `main` 不加锁，支持多窗口独立并行交付。若收口验收时发现另一窗口已推进 `main`，或 `child-merge` 因主干推进拒绝快进，整批合入子分支后统一在子工作区 `git rebase main`，处理冲突、重跑全测与漂移对账，直白总结本轮干了什么事和实测结果，再请求用户确认新的 `verified_sha`。

## 3. 队长回报与重铸

- 接收 `{status, evidence, assumptions}` + 脚本合成的 3 秒追踪看板 `board`（🎯 发信冻结、📦 Git 真值、⚠️ 中文暗礁）+ 交付 SHA。暂存用 `STAGED_AGILE=<sha>`，单切片直合用 `LANDED_AGILE=<sha>`，受控 `import-steps` 只导入步进链并报 `PINNED_OID=<sha>`，分支引用保持原位。未取得交付 SHA 时只接收三字段与可用看板。
- `completed` 的 `evidence` 留空 `""` 或用简短一句补充看板外的关键实测。`failed`、`input-required`、`rejected` 用简明中文直指真根因，严禁附带原始堆栈。
- `assumptions` 无实质暗礁或替代建议时填 `[]`。遇到未定接口或极端边界的默认行为、同过测试的方案或依赖取舍、未覆盖的外部环境或未测盲区，以及现场发现但受 `scope` 或保护契约限制未直接改动的更简或非主流替代解法，必须如实记录。每条用一两句直白短话写清结论与依据。禁长篇大论、复述 Git 改动或代码和测试已明写的事实、空泛免责或常识性环境前提。已知缺陷和本应报 `input-required` 的上游真冲突不得写成假设。队长原样上报主控收口审阅。
- Sol 两轮修补未过或 `exit 79` 且压缩额度用尽时，由队长执行 `worktree.sh recast`。需求歧义或切片过大则提纯派工后继续用 Sol。仅在确认高耦合并发或复杂算法死结时，精准点射 Astra 做编码救援。

## 4. 双轨只读审查

- **Astra 单席**。`reviewer` 和 `plan-audit` 均只运行一次，禁止自动多轮追 `PASS`。`reviewer` 省略 `--effort` 时底层桥接沿用默认 `medium`，重度跨系统架构演进可显式提高审查档位。
  - 仅用户显式要求 `/bbx-plan-max` 或在 `/plan` 中明确要求核验时审计划。用户显式指定 `low`、`medium`、`high`、`xhigh` 或 `max` 时按该档执行。未指定时，主控按模块规模、跨模块耦合度与风险面自动选档。启动时用一句话告知所选档位及原因，无需追问。调用时显式传 `--effort <level>`。
  - `low` 用于边界清晰的单文件、文档或配置微改。`medium` 用于契约稳定的常规 1~2 个模块开发。`high` 用于跨多编队并行切片、公开接口或状态结构演进。`xhigh` 用于高风险并发锁竞态、沙箱隔离边界、底层协议或复杂核心算法重构。`max` 用于极端全域重构。
  - 🔴 `feasibility_gaps` 由主控直接修正计划中的硬伤。实际改码须等用户明确放行，再按动码边界执行。🔵 `horizon_tradeoffs` 附「未来收益 vs 当下代价」交用户拍板。
- **手工 Astra × Carbon 双席盲审**。日常零自动触发。用户显式手工触发后，主控报出待审范围与两席思考档位，经用户二次确认才在目标工作树外的 `scratch/` 并发启动两席。各自的输入和输出也放在 `scratch/`，两席独立只读审阅同一范围，互不读取对方结果。主控汇总「共同硬伤（🔴）+ 独立演进期权（🔵）」精简对比表交用户拍板。
