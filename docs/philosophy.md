---
trigger: model_decision
description: 仅当进入 /grill-me、/plan，或用户提出创建新功能、新增子命令或黑盒、给面板加交互时按需读取；日常修缺陷、单盒内部重构与文档维护免检不读取。
---

# PHILOSOPHY — BBX 设计哲学

## 1. N02 多黑盒演进体系：独立变化速率切盒，代码是耗材、契约与考卷是资产

BBX 脱胎于 DeepSeek Harness 的 N02 体系：决定拆与合的唯一尺子是**独立变化速率与信任边界**；盒内实现代码是随时可让未来更强模型整块推倒重写的**耗材**，极薄契约 IR 与门外双级验收考卷才是跨代保值的**资产**。

```mermaid
flowchart TB
    Root["顶层总装层（Composition Root · assembly/）：唯一看见所有具体黑盒，只管装配接线与导出快照"]
    Vocab["极薄公共语汇核（Shared Vocabulary IR · vocab/）：强类型 ID · BbxError · 通用纯值词汇"]

    subgraph IRPlane["契约接缝平面（Contract / IR Plane · contracts/）"]
        IR_Cap["能力契约 IR（cli · guard · worktree · runner）"]
        Bus["事件与事实账本 IR（ledger_contract 广播事实 / 旁路观测）"]
    end

    subgraph Boxes["互相不可见的黑盒实现群（boxes/）"]
        BoxA["执行与并发黑盒（worktree_occ · codex_runner）"]
        BoxP["横切单调守卫黑盒（security_guard）"]
        BoxL["追加事实账本黑盒（fact_ledger）"]
        BoxO["编排与只读观测（conductor · observer_ui）"]
    end

    subgraph Verify["门外双级验收与静态围栏"]
        V1["单盒契约测试（tests/contracts/ 对着单个 IR 验外壳）"]
        V2["真实装配快照冒烟（tests/assembly/）+ 静态围栏（scripts/checks/）"]
    end

    Root -.->|"启动装配"| BoxA
    Root -.->|"启动装配"| BoxP
    Root -.->|"启动装配"| BoxL
    Root -.->|"导出快照"| BoxO
    BoxA --> IR_Cap
    BoxP --> IR_Cap
    BoxL --> Bus
    BoxO -.->|"bbx status --observer"| Root
    IR_Cap -.-> Vocab
    Bus -.-> Vocab
    V1 -.-> IRPlane
    V2 -.-> Root
```

只有 `assembly/` 认识全部黑盒。盒间禁止导入彼此的实现，能力调用走公开 Port，审计走事实账本，跨盒数据限不可变纯值与不透明 ID。测试与静态围栏留在盒外，单盒可独立重写。

**共享原语有单一所有者**。`contracts/primitives/` 只收至少两个跨盒或跨层调用方共用的确定性编解码、原子 I/O、路径代数与 Schema 校验原语。仅依赖标准库、`vocab/` 与自身，禁止反向依赖领域契约。每项能力须配 AST 门禁阻止重复实现，单盒逻辑留在盒内。

**最小传递口**。对外命令由 `contracts/cli_contract.py` 统一定义，MCP 按命令投影，宿主钩子只翻译事件。对模型统一走 `codex app-server` 官方协议和任务信封。新增能力先扩公开契约，禁止私读其他盒的存储或手抄方法白名单。

## 2. 留下核心思想，让更强的模型方便干事（软件工程版 Bitter Lesson）

盒内用标准原语和显式调用，禁用隐式副作用或多层状态机弥补模型弱点。机械检查留在 `scripts/checks/`，模型演进时可独立调整，整盒重写仍以 `contracts/` 与 `tests/` 为准。

未来更强的模型一秒就能看懂代码怎么跑，唯一猜不出的是**业务意图与踩过的物理暗雷**，因此用受控文档与 Git 历史留住核心思想且防上下文爆炸：能编译成 `scripts/checks/` 报错的规矩绝不堆成长散文；常驻门面（`AGENTS.md`、`docs/architecture.md`）受 `doc-budgets.json` 硬锁并保持 HEAD 独立可解；设计取舍归入 `.agents/notes/implemented/`，高诱惑暗雷归入 `.agents/notes/rejected/` 废案博物馆；逃逸事故逐篇归入 `docs/postmortem/` 并同变更焊成门禁；局部改动意图浓缩进 Git 提交微卡片供 `git blame` 追溯。

**交接保留一手证据**。分支快照冻结目标、基准和保护范围，工兵与审查器按同一主次读取 `branch_goal`、`plan` 与最新 `prior_review`。各角色直接读取共享原件与根目录 `AGENTS.md`，不向审查器预填成果总结。写保护、基准与报告落点由运行时校验。提示词只给意图与判据，不复写策略阈值，仅阻断本次差异可证的 `P0/P1` 问题。回执压缩须保留裁决与取证依据，证据不全显式标明。

**确定性覆盖不等于语义完整**。门禁能验证改动和审查证据链，却发现不了无人认领的计划项。例如子支假设另一支补文档，所有已改文件都通过测试，文档仍可能缺失。树干审查须对照父计划逐项查验交付，追踪子支假设与待办。

## 3. 克制立项与事后解耦：先挥减法刀，事后检验永不阻塞主流程

新需求默认视为维护负债，先看删旧规矩、砍不必要动态性或借宿主原生原语（`Proceed`、插件开关、`force_ask`）能否零新代码解决；坚持**晚拆、默认私有、零空气字段**（见第 2 个真实案例才取交集抽 IR，严禁单实现空壳抽象或写代码抵消规则自造摩擦）。确需新增时严守三路分流：① 需试错的大新功能开单向试验舱（只准单向调公开契约、禁被反向依赖，跑通转正、失败删光）；② 关键小功能禁扔进杂物目录，按职责进单盒、总装薄包装或纯函数；③ 远期构想记入本地 `IDEAS.md`，未知分支显式报错绝不静默跳过。

**事后角度的检验与主干交付完全跨仓正交解耦**：死代码扫雷、周期减法巡检、对话决策归档、架构蓝图与账本报错复盘全部剥离出 BBX，由仓外独立事后治理平台通过无锁只读协议消费干净提交树、追加事实账本与 Git 元数据，严禁回灌进本仓、严禁阻塞主流程钩子、严禁向未启用的短期原型仓强塞前置配置、严禁后台直接写脏用户主工作树。

## 4. 前端铁律与立项把关：永远只读，静默内审、踩线直谏

一切面板与侧车（`boxes/observer_ui/`）永久定性为零副作用纯只读观测器，严禁引入任何写接口、开关按钮或双向状态同步，状态变更唯一归口无头 CLI 与宿主原生控制。主控加载本文件后执行**静默内审、踩线直谏**，合规需求直接推进，严禁输出自检八股；凡触碰“前端写交互、跨盒耦合、预埋空气字段、事后检验侵入主流程”红线者当场拦下并改提正交替代方案。
