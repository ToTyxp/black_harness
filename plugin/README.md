# Codex Blackbox Plugin (`codex-blackbox` · V8.0)

BBX V8.0 采用极简敏捷内核。Chief Architect 统筹，Carbon 队长在隔离孙克隆中派遣 Sol。Sol 用原子提交交付，按错留测，队长审验后自动线性合入目标子分支。

- **主 → 子 → 孙三级分支隔离**。宿主主目录稳留 `main`，每个对话使用独立的 `feat/<slug>` 子工作区。孙克隆合入子分支后，主控在子工作区完成全仓验收和漂移对账。用户确认后纯快进到 `main`。
- **`/bbx-panel`** 打开 `BBX Control`，在 `active` 与 `paused` 间启停项目流程。`scan` 刷新扫描结果。
- **`/bbx-plan-max`** 显式请求 Astra 做一次只读计划核验，分别列出 🔴 `feasibility_gaps` 与 🔵 `horizon_tradeoffs`。
