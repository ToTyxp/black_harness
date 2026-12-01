# 无头沙箱底座拆包与官僚模块集中清零

Status: proposed

## Proposal

对照 N02「独立变化速率与信任边界」及「代码是耗材、极薄契约与门外考卷是资产」准则，BBX 本质是高鲁棒性的跨智能体调度系统，物理底座只需守住大模型无法替代的确定性安全与隔离铁笼（Git 三级工作树、OS Seatbelt 沙箱、回环代理闭锁、常驻热池、单调安全红线钩子与追加式事实账本），其余替弱模型操心的确定性语义猜谜、错误分类归因、手写 AST 地图与平行模拟排练基建一律在 V10 重铸时连根删除或剥离出运行时底座。

目标顶层总装与四层目录落点如下：

```text
vocab/ + contracts/ + boxes/{security_guard,worktree_occ,codex_runner,fact_ledger,conductor,observer_ui,triage_alerter} + assembly/
  -> releases/current/{bbx-runtime,bbx-conductor,bbx-observer,triage-alerter}
```

## Confirmed subtractions

1. **清零侧车意图修订链与正则放行猜谜（线上 `0/36` 命中）**：连根删除 `plugin/scripts/plugin_hook.py`、`plugin/runtime/bbx_hook_events.py` 与 `plugin/runtime/bbx_ledger.py` 中的 `.git/bbx/instances/` 意图状态机、`transcript.jsonl` 字节偏移扫描、中文批准句正则 `_RELEASE` 及 `Autopilot` 拦截 `ask_question` 自动代答闭环；首锚点改用宿主原生计划确认，尾锚点改由底座钩子对 `merge-main` 返回宿主确认，仅在宿主钩子入口保留剥离 `Command output:` 文本外壳的纯函数以恢复预检事件去重与合流遥测。
2. **清零确定性重跑归因器（802 行）**：连根删除 `plugin/runtime/bbx_retries.py`、`plugin/guards/bbx_cli_spec.py` 中的 `retry-report` 子命令及相关默认项，同步停用本机遗留的 `bbx-retry-attribution` 定时侧车；切片失败现场由按需唤起的队长智能体直接读取 `.git/bbx/runs/` 原始回执诊断。
3. **清零手写 AST 架构地图引擎（2,026 行）**：连根删除 `plugin/scripts/bbx_atlas.py`、`plugin/scripts/atlas_interfaces.py`、`plugin/scripts/atlas_rows.py`、`plugin/sidecars/bbx_panel/atlas_view.js`、`plugin/skills/bbx-map/SKILL.md` 及 `atlas` 子命令；后续增量只读地图视图构想暂存本地 `IDEAS.md`，未想透端到端约束前保持零预留代码。
4. **清零旧离线减法巡检与主干游标（约 1,150 行）**：连根删除 `scripts/simplification_patrol.py`、`plugin/runtime/bbx_hygiene_cursor.py`、`scripts/checks/patrol_evidence.py`、`scripts/checks/patrol_python.py`、`scripts/checks/patrol_javascript.py`、`plugin/skills/bbx-find-simplifications/SKILL.md` 及钩子内的到期提醒注入。
5. **清零无套接字降级执行栈与预留后端参数（530 行）**：连根删除传 `-a never` 绕过细粒度审批的 `plugin/runtime/bbx_exec_supervisor.py`，以及 `plugin/guards/bbx_cli_spec.py`、`plugin/runtime/bbx_adapters.py`、`plugin/runtime/bbx_rounds.py`、`plugin/runtime/bbx_hook_events.py` 中单实现空转的 `--backend` 参数分支，收敛为单一常驻池执行链。
6. **清零可写控制面板后端与状态切换技能（878 行）**：连根删除 `plugin/scripts/bbx_ctl.py`、`plugin/skills/bbx-auto/SKILL.md`、`plugin/skills/bbx-panel/SKILL.md` 及 `plugin/sidecars/bbx_panel/main.mjs` 中的写状态端点；前端剥离为独立纯只读观测插件（通过无副作用的池状态查询与只读账本渲染速率与异常），编排规则剥离为零 Python 代码的纯规则插件，工作区编排启停直接由宿主原生插件开关承接。
7. **清零平行模拟排练框架（28 个文件 / 5,427 行）**：连根删除 `scripts/bbx-capture-audit.py` 与整个 `scripts/bbx_capture` 目录（含重复覆盖常规单元逻辑的 `scripts/bbx_capture/fake_codex.py`），统一替换为门外单盒契约考卷、跨盒导入静态围栏与针对只读安装快照的真实总装冒烟测试。
8. **外提分诊报警与探索巡检出运行时内核**：将 `plugin/scripts/triage_mailer.py` 与 `plugin/scripts/resolve_ticket.py` 移出运行时插件，作为只读消费事件账本的独立后台入口挂载；将探索巡检从内核角色与子命令中剥离为门外单向调用底座沙箱原语的独立试验舱。

## Alternatives considered

- **仅修补现有单体插件而不拆包清零**：保留 `plugin/` 现有 16 个子命令与侧车结构，仅修补 `plugin/scripts/plugin_hook.py` 的未认证子代理放行漏洞并修通 `.git/bbx/instances/` 解析。因单体包继续将高频变化的编排交互与低频安全底座锁死在同一发布单元，且持续背负上万行无人受益的 AST、归因与模拟排练维护税而否决。
- **将全部拆出能力物理分散至 4 至 5 个独立 Git 仓库**：把无头底座、编排规则、只读观测面板与分诊脚本拆成多个独立仓库维护。因单人高频演进期跨多仓同步 CLI 参数与账本字段的心智摩擦过高，改用同仓四层隔离加静态导入围栏并经单一 `releases/current` 指针导出三个正交宿主插件，兼顾零跨仓漂移与宿主独立启停。
- **在底座内预先保留新地图视图协议或巡检复现探针字段**：为尚未定型的轻量模型定时地图或第 3 阶段巡检提前在底座契约中预留空字段。因违背 N02「零空气字段」纪律（易重蹈静默空转覆辙）而否决。
