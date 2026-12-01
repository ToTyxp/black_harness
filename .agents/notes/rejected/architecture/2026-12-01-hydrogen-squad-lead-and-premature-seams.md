# 否决廉价模型队长编排、单实现异构预留与钩子猜意图状态机

Status: rejected

## Context and constraints

在演进跨智能体编排底座期间，曾先后评估或试探三条看似能“省成本、留扩展或减确认”的路径：① 将异常处理队长 `plugin/agents/bbx-squad-lead.md` 切换为轻量 Hydrogen 模型或叠一层常驻子编排器；② 在仅有单一 Codex 执行器时向 `plugin/guards/bbx_cli_spec.py` 与 `plugin/runtime/bbx_adapters.py` 铺设 `--backend` 异构工兵参数；③ 在 `plugin/scripts/plugin_hook.py` 中用正则匹配自然语言放行句、按字节偏移回扫会话流水维护 `.git/bbx/instances/` 意图链，并拦截 `ask_question` 自动代答推荐项。

## Rejection rationale

1. **否决 Hydrogen 队长与多层编排套娃**：OCC 乐观直发上线后约 64% 常规切片零队长介入直接落票，队长介入占比已由 26% 降至约 9%，触发场景全部是工兵已卡住的复杂缺项或门禁失败现场（典型逆向选择）；降配模型省不出可观额度反而放大误判打回，且宿主 `invoke_subagent` 不支持锁定该专有档位，跨模切换还会打碎主会话高达 82.5% 的前缀缓存命中率。
2. **否决单实现阶段提前暴露 `--backend` 参数**：在第二种真实工兵后端出现前把 `--backend` 写入公开命令行、账本与 `plugin/runtime/bbx_hook_events.py` 分支，不仅制造了永远走不到的死代码，还诱发了将模型档位名（`sol`、`astra`）与后端名混同判定的语义腐蚀。
3. **否决钩子正则猜意图与 `ask_question` 自拦截循环**：用确定性正则猜测人类自然语言是否构成开工授权既脆弱又越俎代庖，而真实宿主 `run_command` 返回值外层带有时间戳与退出码包装头，直接导致 `plugin/runtime/bbx_hook_events.py` 对输出裸调 `json.loads` 在全部 36 次真实合流中 100% 静默失败（`intent_source` 全空且泄漏 `.lock` 文件）；同时“规则先强迫智能体提问、再写钩子拒绝提问替人选推荐项”纯属用代码状态机抵消规则自造摩擦。

## Alternatives considered

- **修补宿主输出解析继续维持 `.git/bbx/instances/` 侧车状态机**：剥离 `Command output:` 外壳即可让现有侧车文件写出非空记录，但下游意图审查完全可由 `.git/bbx/runs/` 中已冻结的批次目标与切片契约支撑，继续维护百余行字节偏移与正则状态机无实际业务收益，故选择直接裁撤状态机、仅保留最小输出剥壳服务预检去重与基础合流计数。
- **保留 `--backend` 作为内部隐藏标志**：即使对用户隐藏命令行说明，保留在序列化结构与分支判断中仍会误导后续维护模型补写无效兼容代码，故在出现第二个真实异构执行器并能按交集提取契约前彻底清零；仅当未来确需接入第二种独立 CLI 工兵且具备端到端真实调用场景时，再立新提案评估。
