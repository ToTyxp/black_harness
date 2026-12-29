# 跨智能体阶段边界交棒、统一 1vN 派工与按成本自主分流

Status: archived

归档说明：文中同步 work() / bbx_work 入口、race=2 竞跑及向工兵透传 --agy-session 宿主会话目录的设计已全部退役，现行异步租约派工与按需上下文设计见 docs/architecture/execution-occ.md 与 .agents/notes/implemented/architecture/2026-12-28-f3-pure-git-cutover-and-ondemand-context.md。

## Decision

主控 AGY 与 Codex 的协同坚持按阶段边界粗粒度交棒，严禁在主控思考中途频繁外包碎片读码而切碎原生思维链。AGY 亲自阅读 `AGENTS.md`、`docs/`、`.agents/notes/` 与公开契约以保住全局设计记忆，并终审最终 `git diff`；成块编码、验测与隔离审查在阶段边界整块交棒给 Codex。

写码通道统一收口为 `work()` 1vN 模型，单任务（`N=1`）与并行切片（`N>1`）共用同一套隔离克隆、冻结验测、自动落票与合流机制，失败后直接依据 `.git/bbx/` 的持久化批次与切片状态恢复，不另设平行热会话拓扑。`work` 与 `exec` 通过 `--agy-session`（MCP 字段 `agy_session`）将 `~/.gemini/antigravity/brain/<cid>/` 零拷贝只读透传给工兵自行查阅原始计划、笔记与流水，消除主控手工抄写长上下文的写成本与翻译损耗。

动码分流在 [GEMINI.md](../../../../boxes/conductor/rules/GEMINI.md) 中采用按成本与复杂度自主权衡，而非一刀切硬禁令：文档、配置、薄接口签名、局部小修，以及单文件轻量小工具脚本或需借主仓本地环境（如 `.env` 联调实测）快速验证的小任务直接在当前工作区原地闭环；跨多文件、大块业务源码、厚脚手架与成套测试、合流后非薄接线修正、大段 UI 迭代及高风险重构优先直走 `bbx_work`（带 `agy_session`），高分歧单片常规用 `race=2` 竞跑，合流后常规用 `bbx_exec` 在 `cow` 隔离副本中并行实证审查。同时在 [WORKFLOWS.md](../../../../boxes/conductor/rules/WORKFLOWS.md) 明确冻结 `verify_cmd` 运行在不含 `.git/info/exclude` 与未追踪本地配置的独立临时检出中，须保持聚焦且离线可复现。

## Alternatives considered

- 在主控思考中途频繁派 Codex 读小段源码并返回摘要：会把主控原生推理切碎成来回乒乓并造成上下文断层，反而降低设计质量，故改为阶段边界粗粒度交棒并由主控亲读关键文档。
- 新增与多切片平行的常热 L2 分支会话通道（`bbx pair`）：为了吃单分支前缀缓存而在 `boxes/worktree_occ/` 外额外维护一套平行锁与热会话状态机，收益低于复杂度增量，故统一归入 1vN `work()` 加 `--agy-session`。
- 将主控原地改码写死为绝对禁令：实测会把几十秒即可本地联调验证的独立小脚本强逼走完整隔离分支，还容易因误将依赖 `.git/info/exclude` 的 `make check-fast` 塞入 `verify_cmd` 而阻塞超百秒，故改为按成本与环境自主分流。
