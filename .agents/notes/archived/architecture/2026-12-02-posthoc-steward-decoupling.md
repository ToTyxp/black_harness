# 事后治理黑盒正交解耦、0-day 死代码棘轮与会话脱水归档

Status: archived

归档说明：现行设计见 .agents/notes/implemented/architecture/2026-12-03-posthoc-unified-llm-state-machine.md。

## Decision

BBX V10 将死代码机械扫雷、逻辑减法巡检、规划会话文稿归档与运行异常邮件复盘统一归口至独立事后黑盒 `boxes/posthoc_steward/`，经独立总装入口 `assembly/steward_cli.py` 随 `~/.gemini-codex-runs/releases/current` 导出第 4 个只读无头工具包 `bbx-steward`（不软链进宿主聊天插件目录），并由 `scripts/checks/check_box_boundaries.py` 静态禁止 `assembly/container.py`、`assembly/bbx_cli.py`、`assembly/runtime_hook.py` 及其他黑盒反向导入该模块。

面向任意使用 BBX 的目标仓库，系统通过仓外状态根 `~/.local/state/bbx/steward/` 实现零前置改造的 0-day 兼容与反面护栏：未显式 `enable` 的临时原型仓零打扰，显式启用时通过 `boxes/posthoc_steward/snapshot.py` 物化默认分支干净树自动首扫冻结初始棘轮基线，后续由 `boxes/posthoc_steward/dead_code.py` 对新增 Python 孤儿模块、未引用顶层符号、「仅被测试引用」僵尸导出及沙箱隔离离线 Knip 发现零容忍拦截，满提交阈值时复用同一干净树在 `boxes/posthoc_steward/patrol.py` 执行 Explorer → Skeptic 只读主动减法复核。

文稿自动归档与异常复盘全程与主流程解耦：`assembly/runtime_hook.py` 仅在规划会话 `Stop` 与 `merge-main` 完成时写入一行幂等会话指针并由 `contracts/ledger_contract.py` 的只读游标契约暴露；`boxes/posthoc_steward/doc_archiver.py` 按磁盘真实文件修改时间等待会话静置后，在宿主机侧流式脱水并定点回填截断字段生成仓外纪要（配合 `boxes/security_guard/policy.py` 单调封禁工兵读取 `~/.local/state/bbx`），通过内联提示词蒸馏与目标仓门禁委托暂存合规 `.agents/notes/` 草稿；`boxes/posthoc_steward/triage_digest.py` 将脱敏异常游标折叠与带冷却窗口的标准库超时安全 SMTP 发信拆为两阶段，并在 `scripts/publish-release.sh` 保留向历史三件套及 V9 快照平滑回退的兼容分支。

## Alternatives considered

- **在主流程 Git Hook 或 `runtime_hook.py` 中同步拦截死代码扫描并实时解析 `transcript.jsonl`**：因同步扫描会拖慢每轮工具调用与提交延迟、对短期 MVP 原型仓造成无谓摩擦，且重蹈钩子内字节偏移解析大体积会话流水的覆辙而否决。
- **要求每个业务仓预先拷贝一套检查脚本与配置文件才能启用巡检**：因跨多仓复制脚本带来持续同步漂移税，改用仓外注册表配首扫自动基线实现零拷文件 0-day 启用，同时当目标仓自身存在 `scripts/checks/check_docs_and_notes.py` 时直接子进程委托校验以消除双份解析器漂移。
- **后台定时任务直接往用户主工作树写入未提交的 `.agents/notes/` 文件或软链原仓 `node_modules` 裸跑缓存**：因后台改写主工作树会阻塞 `merge-main` 快进，而裸软链会让缓存写穿原仓且在未装工具时产生伪空基线，故改为仓外草稿暂存加一键事务落盘及只读沙箱包裹执行。
