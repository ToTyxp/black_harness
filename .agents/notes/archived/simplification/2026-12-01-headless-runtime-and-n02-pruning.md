# 无头沙箱底座拆包与官僚模块集中清零

Status: archived

## Decision

归档说明：本笔记记录 V10 初版拆包清零时将巡检隔离为休眠试验舱的过渡形态，现已由独立事后治理黑盒 `boxes/posthoc_steward/` 与第 4 只读快照包 `bbx-steward` 正式接替。

BBX V10 将原单体插件重铸为 `vocab/`、`contracts/`、`boxes/`、`assembly/` 四层单向黑盒拓扑，并经单一中间软链 `~/.gemini-codex-runs/releases/current` 原子导出无头执行底座 `bbx-runtime`、零代码编排规则包 `bbx-conductor` 与纯只读观测面板 `bbx-observer` 三件套快照。

本次重铸彻底清零八类历史冗余负担：① 移除侧车意图修订状态机、会话流水字节偏移扫描、中文放行正则与拦截 `ask_question` 自动代答闭环，在唯一钩子入口 `assembly/runtime_hook.py` 剥离宿主 `Command output:` 外壳以支撑 `preflight_event_id` 去重，首尾人工锚点分别收敛至原生计划确认与 `merge-main` 确认；② 移除确定性重跑归因器与 `retry-report` 子命令并归档停用遗留定时侧车；③ 移除手写 AST 架构地图引擎与 `atlas` 子命令；④ 移除旧离线减法巡检脚本、语言扫描器与主干游标；⑤ 移除 `-a never` 降级执行栈、全量预留后端标志与私有模型别名黑话，让隔离 `CODEX_HOME` 继承用户原生配置并统一走 `boxes/codex_runner/` 常驻热池；⑥ 移除可写面板控制脚本与状态切换技能，`boxes/observer_ui/` 仅暴露无副作用只读查询；⑦ 移除 28 个文件的平行模拟排练框架，切换为 `tests/contracts/` 单盒契约考卷、`scripts/checks/check_box_boundaries.py` 静态围栏与 `tests/assembly/` 只读快照总装冒烟；⑧ 整块剥离后台邮件分诊与定时 LaunchAgent 守护任务（异常事实统一归口本地 `boxes/fact_ledger/` 脱敏游标供外部独立读取），并将巡检隔离为未注册进总装层的单向试验舱。

## Alternatives considered

- **仅修补现有单体插件而不拆包清零**：保留原单体 16 个子命令与可写侧车，仅修补未认证子代理提权漏洞与宿主输出解析。因单体结构继续将高频演进的编排提示词与低频安全底座锁死在同一发布单元，且持续承担上万行 AST、归因与模拟排练维护税而否决。
- **将拆出能力物理分散至多个独立 Git 仓库**：把无头底座、编排规则、只读面板与分诊报警拆为多个独立仓库。因单人高频演进期跨仓同步 `contracts/cli_contract.py` 与账本字段摩擦过高，改用同仓四层隔离配 AST 静态导入围栏并导出独立宿主插件，兼顾契约原子同步与宿主独立开关。
- **在底座契约预先保留增量地图或宿主双次复现探针字段**：为尚未启动的能力提前在 `contracts/runner_contract.py` 预留空转字段。因违背零空气字段纪律而否决。
