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
    BoxO -.-> Bus
    IR_Cap -.-> Vocab
    Bus -.-> Vocab
    V1 -.-> IRPlane
    V2 -.-> Root
```

多黑盒死守四条法则：黑盒间严禁点对点 `import` 具体实现，只有 `assembly/` 认识全部黑盒；强因果调用走能力契约 IR，审计与观测走事实账本 IR；跨盒只传不可变纯值与不透明 ID；测试与静态围栏一律留在门外零侵入，确保单盒重写不改一行外部考卷、不惊动邻盒。

## 2. 留下核心思想，让更强的模型方便干事（软件工程版 Bitter Lesson）

绝不把系统绑死在当前模型的弱点上：盒内坚持标准直白原语与显式主干直连，禁造私有黑话、自研魔法微内核、隐形远距副作用或替弱模型传话的多层状态机；机械护栏全挂在 `scripts/checks/` 门外，随模型变强可随时拆卸而不伤业务代码，只要 `contracts/` 与 `tests/` 靶子清晰，更强模型随时能整盒换血。

未来更强的模型一秒就能看懂代码怎么跑，唯一猜不出的是**业务意图与踩过的物理暗雷**，因此用受控文档与 Git 历史留住核心思想且防上下文爆炸：能编译成 `scripts/checks/` 报错的规矩绝不堆成长散文；常驻门面（`AGENTS.md`、`docs/architecture.md`）受 `doc-budgets.json` 硬锁并保持 HEAD 独立可解；设计取舍归入 `.agents/notes/implemented/`，高诱惑暗雷归入 `.agents/notes/rejected/` 废案博物馆；逃逸事故逐篇归入 `docs/postmortem/` 并同变更焊成门禁；局部改动意图浓缩进 Git 提交微卡片供 `git blame` 追溯。

提示词与上下文传递同样死守两条铁律：**边界与交接进确定性快照，提示词只给意图与判据**——写保护、裁判模板绑定、工作树基准读取与轮次报告落点一律收口至 `boxes/security_guard/`、`boxes/worktree_occ/` 单文件分支快照、`contracts/cli_contract.py` 与 `scripts/checks/` 确定性执行，工具接口拔掉冗余自由文本框，只留默认省略的极窄增量槽与仅拦本次差异可证明 `P0/P1` 硬伤的最小阻断判据；**跨层直指一手原件，绝不当二手传话筒**——依托 `~/.gemini/antigravity/brain/` 只读共享与分支快照自动接力 `plan` 和最新 `prior_review` 路径，全链路单次加载 `AGENTS.md`，各角色规程单一真源零重抄，不替审查器预喂成果总结。

## 3. 克制立项与事后解耦：先挥减法刀，事后检验永不阻塞主流程

新需求默认视为维护负债，先看删旧规矩、砍不必要动态性或借宿主原生原语（`Proceed`、插件开关、`force_ask`）能否零新代码解决；坚持**晚拆、默认私有、零空气字段**（见第 2 个真实案例才取交集抽 IR，严禁单实现空壳抽象或写代码抵消规则自造摩擦）。确需新增时严守三路分流：① 需试错的大新功能开单向试验舱（只准单向调公开契约、禁被反向依赖，跑通转正、失败删光）；② 关键小功能禁扔进杂物目录，按职责进单盒、总装薄包装或纯函数；③ 远期构想记入本地 `IDEAS.md`，未知分支显式报错绝不静默跳过。

**事后角度的检验与主干交付完全跨仓正交解耦**：死代码扫雷、周期减法巡检、对话决策归档、架构蓝图与账本报错复盘全部剥离出 BBX，由仓外独立事后治理平台通过无锁只读协议消费干净提交树、追加事实账本与 Git 元数据，严禁回灌进本仓、严禁阻塞主流程钩子、严禁向未启用的短期原型仓强塞前置配置、严禁后台直接写脏用户主工作树。

## 4. 前端铁律与立项把关：永远只读，静默内审、踩线直谏

一切面板与侧车（`boxes/observer_ui/`）永久定性为零副作用纯只读观测器，严禁引入任何写接口、开关按钮或双向状态同步，状态变更唯一归口无头 CLI 与宿主原生控制。主控加载本文件后执行**静默内审、踩线直谏**，合规需求直接推进，严禁输出自检八股；凡触碰“前端写交互、跨盒耦合、预埋空气字段、事后检验侵入主流程”红线者当场拦下并改提正交替代方案。
