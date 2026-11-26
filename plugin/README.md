# Codex Blackbox Plugin (`codex-blackbox` · V9.0)

BBX V9.0 采用纯 Python 统一内核（`bbx.py`）与正交轻重分流：BBX 安全围栏、地图与遥测底座常驻，常规文档、配置与主控单线小需求默认在当前工作区原地直改；仅派 Codex 编队（或主控按需零切片避让并窗冲突）时启用「主 → 子 → 孙」三级分支隔离与 OCC 乐观直发，异常才按需唤起 `bbx-squad-lead` 接盘。

- **正交隔离与编队交付**。日常直改免建子工作区；派 Codex 编队时（无须预提交骨架可直调 `batch-init` 自动建/复用 `feat/<slug>` 子工作区），孙克隆经 `git_fence` 与 `sandbox-exec` 实测后原子合入子分支，最终经人类确认 `verified_sha` 纯快进到 `main`。
- **`/bbx-panel` / `/bbx-auto` / `/bbx-map`**。分别提供 `BBX Control` 二态启停、首尾双锚点 `Autopilot` 开关与旧仓黑盒地图原地升级。
- **`/bbx-plan-max`**。显式请求 Astra 做一次只读计划核验，分别列出 🔴 `feasibility_gaps` 与 🔵 `horizon_tradeoffs`。
