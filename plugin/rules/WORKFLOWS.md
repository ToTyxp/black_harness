---
trigger: model_decision
description: BBX V9.0 runbook for optimistic batch dispatch, on-demand recovery, verified delivery to main, review, and the black-box atlas.
---

# BBX V9.0 派工与合流手册

主控统一用 Python 引擎 `~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py`。用 `/bbx-panel` 打开 `BBX Control` 并启停项目流程。`active` 执行本手册，`paused` 回到常规对话并暂停遥测。

**双车道与正交隔离**：文档（含 `/bbx-map` 同步）、配置、规则与主控单线即可快速完成的常规小需求默认在当前工作区原地直改，不建子工作区（仅改文档/配置时不自动提交；动到业务源码时做相称局部验测，并在收尾以不挂 `(Recommended)` 的真人选择主动询问是否顺手提交本次明确改动的文件，暂存区有无关内容或共享文件归属不清时保留修改交用户串行收尾）。本手册第 2–4 节的独立子工作区与 OCC 隔离编队流程，仅在派 Codex 编队（或主控按需单独用零切片子工作区避让并窗同文件冲突）时执行。

所有安全围栏、路径红线、命令守卫与权限判断统一由 `guards/`（母仓为 `plugin/guards/`）提供。业务与钩子复用该目录的守卫和解析器。严禁为编码调用 `invoke_subagent` 并选择 `self`。

## 1. 规划放行

`/grill-me`、`/plan`、`/bbx-plan-max` 默认属于只读规划态。写计划工件时开启 `RequestFeedback: true`。访谈、计划落盘或核验修订结束后，必须等待用户明确放行（点击 `Proceed` 或明确下达开工指令），才能建子工作区、改代码或派工。回答完提问、认可设计方向或修完计划硬伤均不能替代放行。明确放行后直接推进。提问用宿主原生体验，按需用自然语言精炼。

`/learn` 和会话纠偏先记入工作区本地 `LEARNINGS.md`，与 `TODO.md`、`IDEAS.md` 一起用 `.git/info/exclude` 隔离，平时按需读取。经用户明确授权才提炼合入项目根 `AGENTS.md` 或更新规则，合入后清理已吸收条目。细则见 `GEMINI.md`。

`/bbx-auto [on|off]` 控制当前工作区的全自动推荐模式，保留首尾双锚点。开工前等用户明确放行，开启时仅在进入 BBX 执行过程（计划 `Proceed` 或显式进入 BBX 编队）后至尾锚点合回主干确认前自动采纳唯一标有 `(Recommended)` 的选项，规划态与未进 BBX 前绝不抢答；经子分支快进合回主干前，在验收总结后等用户确认 `verified_sha`。是否启动 Codex 编队的分流确认、`/bbx-map` 同步确认、业务源码原地直改的可选 commit 询问，以及跨盒复用提问均不挂 `(Recommended)`，一律交用户本人判断。

启动 Codex 编队前核对当前用户授权是否已明确包含本次编队：已走 `/plan` 且获批计划包含本次编队时直接推进（切片与 `verify_cmd` 的一次 `ask` 批准契约仍适用）；未走 `/plan` 或获批原计划为直改后临时升级为编队时，启动前先发一次不挂 `(Recommended)` 的轻确认，选项使用明确批准措辞（如「批准按当前方案启动 Codex 编队」）。

在立方案或拆片前用 `bbx.py atlas` 查看轻量拓扑接口地图，按任务范围提示可复用的公开接口。已有接口的复用提醒仅在此时及 Code Review 的 `Horizon Tradeoffs` 兜底点给出。跨盒复用提问不挂 `(Recommended)`，交用户二次判断，严禁自动强推可执行复用。

## 2. 冻结批次并发直发

1. 宿主主目录留在 `main`。起手前先确认本批编队依赖的改动已进入 `main` 基线（未提交、`git add` 暂存或 `stash` 的内容均不会进入子分支；被 `.git/info/exclude` 排除的 `TODO.md` 等无需清理）。需要预先提交共享接口薄桩，或主控按需单独使用零切片子工作区避让并窗同文件冲突时，用 `child-create` 建独立子工作区；若切片已定且无须预提交骨架，获批后可直接跳到第 2 步由 `batch-init` 自动创建或复用子工作区并冻结基线。
   ```text
   python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py child-create <repo> feat/<slug>
   ```
2. 按无重叠的写入范围组织切片。每个切片带标识、意图、`scope.allowed`、`scope.protected`、仓内 `context_refs` 和可直接执行的 `verify_cmd`。用一次 `ask` 让用户批准全批切片和各自的验测命令（全自动推荐模式按规划放行章节的规则处理），再调用一次 `batch-init` 冻结批次（无须预提交骨架时可一步自动创建/复用子工作区）。
   ```text
   python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py batch-init <repo> --branch feat/<slug> --goal "<goal>" --slices-file <slices_file>
   ```
   切片数据也可用 `--slices '<slices_json>'` 传入，或用 `--slices -` 从标准输入读取。需要指定批次标识时可传 `--run-id <run_id>`。以引擎实际返回的 `run_id` 和切片标识为准。
3. 按切片在后台并发执行，每次调用全自动 `allow`，无需逐切片提问或唤子智能体。引擎先过 `git_fence`，再用 `sandbox-exec` 真跑冻结的 `verify_cmd`。通过后自动落票并清理现场，以引擎记录的 `staged_oid` 为准。
   ```text
   python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py run <repo> <run_id> <slice_id> --auto-stage
   ```

## 3. 按需接盘

仅修正 `verify_cmd` 或清理脏树且候选提交未变时，优先用 `bbx.py reverify <repo> <run_id> <slice_id> --auto-stage`。验测命令应尽量把构建产物目录重定向至 `$TMPDIR`，例如 MoonBit 的 `--target-dir "$TMPDIR/moon-build"`。

先用 `status` 看仓库或指定批次的状态。涉及网关或后端可用性时用 `probe` 查就绪状态，`--stats` 额外取统计。

```text
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py status <repo>
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py status <repo> <run_id>
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py status <repo> <run_id> <slice_id>
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py probe --backend codex --stats
```

仅在 `SPEC_INCOMPLETE`、陌生模块探路、异常中断、门禁或验测失败时唤 `bbx-squad-lead`。唤起消息首行填入切片标识及两个实际绝对路径。

```text
[SUBAGENT_LOCK role=squad_lead task=<slice_id> wt=<wt_real> repo=<repo_real>]
```

后续行交接 `run_id`、失败阶段与原因，以及影响取舍的用户原话。队长探路后回报规约补丁提案，主控用人工 `ask` 确认后执行下列命令，队长按最新状态续跑、打回或重铸。

```text
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py update-spec <repo> <run_id> <slice_id> --patch '<spec_patch_json>'
```

接收 `{status, summary, assumptions}`、`board` 和已有的 `staged_oid`。主控收口处理跨切片假设和上游决策。

## 4. 整批合流与主干确认

1. 同批切片全部取得 `staged_oid` 前，禁止提前合流、改写子分支或执行 `git rebase main`。全部落票后调用一次 `land-batch`，把本批原子合入子分支并同步子工作区。
   ```text
   python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py land-batch <repo> <run_id> --cleanup
   ```
2. 在子工作区审全局 diff，用 `git diff --name-status <base>..HEAD` 检查顶层模块和公开入口。如有变化，局部更新 `README.md`、`docs/architecture.md`。清理重复守卫、解析器、废弃代码和无用胶水，检查 `git status` 以拦住临时文件、大资产和密钥。按变更面做相称验收。影响面决定验收范围，仓库门禁决定执行方式。在最终子分支 HEAD 验收，同时符合多档判据时选覆盖范围最大的一档。
   - **第一档（局部 / 增量验收）**。局部改动且未触及跨子域契约时，单切片或多切片合流均优先运行仓库自带的增量门禁或变更相关测试，以及相关类型检查、构建和适用的 E2E。若为单切片且合流后 HEAD 未再改动，可沿用宿主刚通过且仍适用的切片验测结果。
   - **第二档（受影响子域验收）**。业务域内共享契约、模块间接口、跨模块调用、公共目录或守卫模块的改动，能界定实际调用方和受影响测试时归本档。仅运行受影响子域与上游调用方的相关单测、类型检查、门禁、构建和适用的 E2E。
   - **第三档（全仓验收）**。仅在改动全局依赖或锁文件、构建或工具链配置、测试框架配置、核心运行时基础设施，或影响面无法按模块或调用方收敛时，运行全仓单测、门禁、构建和适用的 E2E。即使仓库提供增量门禁，也须升级到全仓覆盖。

   仓库有自有 Makefile 门禁时，用 `make check-fast` 做纯文件树预检，再按第一、二档补跑受影响的检查。第三档走 `make check`，覆盖快档、历史棘轮和测试，再补齐仓库要求且该目标未覆盖的验收项。门禁或历史基线本身变更时也运行 `make check`。未配置这些目标的仓库使用现有入口。工兵以冻结的 `verify_cmd` 为验测上限。

   高风险批次加一次整批 `bbx.py review`。整批基线通过验收后，审查修正或后续局部补丁只重跑本次修补的增量 diff 所影响的测试。核对主干漂移，以通过验收的子分支 HEAD 为 `verified_sha`。
3. 先在聊天正文直白总结本轮改动、清理内容和实测结果，再请用户确认 `verified_sha`。获批后纯快进合回 `main`。
   ```text
   python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py merge-main <repo> feat/<slug> <verified_sha> --cleanup
   ```
   收口期间主干不加锁。合回前须确保主工作树可快进：若因其他窗口未提交改动触发 `DIRTY_OR_MOVED_WORKTREE`，保留现场等对方收尾后重试同一 `verified_sha`（勿用 `git add` 硬清）；仅当主干提交实际推进发生分叉或快进被拒时，在已合流的子工作区 `git rebase main`，解决冲突后按更新后的变更面（含与主干新提交的重叠影响）在最终 HEAD 重跑相称验收，重新核对主干漂移，再总结并请用户确认新的 `verified_sha`。

   快进成功后，若运行时报告主干减法巡检到期（默认距上次巡检累计满 10 个提交），在收尾追加一行减法到期提示，有对应本次主干 SHA 的离线报告时附路径。正常完成交付，派工仍凭用户授权。双轨规则见 `REPO_HYGIENE.md`。

## 5. 计划核验与代码审查

单席核验与审查各运行一次，禁止自动多轮追 `PASS`。`reviewer` 在目标仓库的一次性隔离副本中实跑验证，支持盒内子代理并行执行。整批审查的 `<repo>` 填实际子工作区路径。用 `--model <astra|sol|model>` 按任务复杂度选择预设或任意 Codex 模型，常规审查用 `medium`，重度跨系统演进可提高档位。`plan-audit` 仅在用户显式触发 `/bbx-plan-max` 或明确要求核验时执行只读计划核验，按技能选档并告知理由。

```text
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py review <repo> --mode reviewer --prompt <review_prompt> --out <review_out> --effort <level> --model <astra|sol|model>
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py review <repo> --mode plan-audit --prompt <plan> --out <out> --effort <level>
```

代码审查用标准 Issue 卡片报告实证缺陷，在 `Horizon Tradeoffs` 附未来收益和当下代价供用户决定。计划核验支持全案核验与定向焦点核验（用户指定审阅重点或锁定不调整范围时，在核验输入顶部显式置顶并附完整计划作背景）；`feasibility_gaps` 仅自动吸收范围内的工程可行性硬伤，触动原定目标、已锁定边界或超出焦点的建议升格交用户拍板；核验摘要留聊天正文，有待拍板项（含 `horizon_tradeoffs`）时先拍板再一次性把原方案、修补与采纳项合并重整为干净终稿，避免计划退化为补丁清单或漏删原模块，实际改码须等用户明确放行。

**手工 Astra × Carbon 双席盲审**仅由用户显式触发。主控报出范围与两席档位，用户二次确认后才在目标工作树外的 `scratch/` 并发启动。两席将输入和输出放在 `scratch/`，独立只读审阅同一范围，互不读取对方结果。主控用精简对比表呈交共同硬伤和独立演进期权。

## 6. 旧仓地图升级

`/bbx-map` 先用 `bbx.py atlas "<workspace>" --diagnose` 核对真实代码拓扑、公开接口和文档漂移。缺少 `docs/architecture.md`、有旧根 `ARCHITECTURE.md` 或旧版 `openspec/atlas.md`、发现 `unmapped` 模块或失效登记时，说明拟改内容并以不挂 `(Recommended)` 的提问等待用户明确确认。获准后直接在当前工作区原地同步精简的 `docs/architecture.md`（不建子工作区、不自动提交），迁入仍有效的条目、更新引用并清理被替代的旧文件。再用 `bbx.py atlas "<workspace>" --refresh` 强刷标签并用 `bbx_ctl.py render-ui` 内嵌展示地图。
