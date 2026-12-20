# 周期性全仓降熵与跨界接缝对称差分排雷方法论

Status: implemented

## Decision

BBX V10 将全仓周期性降熵、跨界数据传输排雷与硬编码防回潮治理沉淀为按需加载的仓管规程与单进程静态棘轮双轨体系。[REPO_HYGIENE.md](../../../../boxes/conductor/rules/REPO_HYGIENE.md) 定义周期性全仓排雷四步法：第一步用只读确定性 AST 与多语言探针提取全仓模块依赖图、Tarjan 强连通分量、跨边界生产端与消费端字段集合对称差分以及零丢弃字面量折叠聚类，直接暴露模块环路、静默丢字段、裸 JSON 解码、空 `catch` 与重复阈值；第二步将拓扑环、数据动脉断点与硬编码分布渲染为全景对比视图，先整块删除失去实证价值的兼容分支与盲目重试，再按最小耦合切面分波重构；第三步在只读隔离沙箱运行独立对抗审计并构造恰界与越界极值探针核验传输限幅、无损票据恢复、私域字段剥离与路径保护边界；第四步在同一交付波次将防复发规则接入 [check_fast.py](../../../../scripts/checks/check_fast.py)，由 [check_box_boundaries.py](../../../../scripts/checks/check_box_boundaries.py)、[check_primitives_ssot.py](../../../../scripts/checks/check_primitives_ssot.py)、[check_handoff_contracts.py](../../../../scripts/checks/check_handoff_contracts.py) 与 [check_hardcoding_ssot.py](../../../../scripts/checks/check_hardcoding_ssot.py) 单进程执行结构、原语、交接与算术常量折叠检查。

日常编码与分支审查侧保持极薄入口：[AGENTS.md](../../../../AGENTS.md) 收敛三条防退化编码铁律（源头闭合禁下游拆补、耦合下沉禁局部打洞、单轨状态且联动阈值公式化），[CODE_REVIEW_PROMPT.md](../../../../boxes/conductor/prompts/CODE_REVIEW_PROMPT.md) 将本次差异新引入的双源投影白名单、事后字节裁剪、无依据双形状静默回退与绕开三分真源的策略默认值列为 `P1` 阻断项，而对改动文件的行数与函数圈复杂度仅在审查预检与合入主干确认前输出非阻断体量轻提示。

## Alternatives considered

- **仅依赖大模型全仓漫游通读或单次 PR 差异审查寻找结构腐化**：单次差异审查缺少跨模块全局视角，全仓纯模型漫游在数十个模块间统计字段集合差集或强连通环时易漏算；改为先由确定性 AST 探针产出精确集合差分与环路事实，再由人类与模型聚焦设计取舍和极值对抗。
- **在主工作树共享 `.git/hooks/` 安装可执行 `pre-commit` 脚本**：共享钩子目录会影响所有关联 `feat/*` 工作树，破坏 [_git_policy.py](../../../../boxes/security_guard/_git_policy.py) 对免确认非交互合并要求的无自定义可执行钩子前提；改为继续通过分支 `gate` 与 `bbx_review` 预检执行确定性门禁，并由发布脚本校验只读快照结构与冒烟检查。
- **对生产源码文件行数与函数圈复杂度设置静态门禁硬上限**：硬阻断阈值会诱导为凑行数机械拆碎内聚解析器或调高豁免基线；改为不设硬阻断，仅用标准库 `ast.parse` 对本次分支实际改动到的生产源码输出低频增量非阻断体量提示供合入 `main` 前审视。
