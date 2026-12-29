# 否决用仓外可变侧表阻断已结算纯 Git 候选回滚与死票穷举证明器

Status: rejected

## Context and constraints

纯 Git 候选切换（[纯 Git 候选与按需上下文](../../implemented/architecture/2026-12-28-f3-pure-git-cutover-and-ondemand-context.md)）引入 `dynamic_read_pins` 后，稳定基线 `M2` 无法核验动态读集，因此必须阻止回滚后的 `M2` 吸纳或继续变基新版已结算候选与挂起事务，同时不能阻断已结清仓库正常 `--rollback`。早期方案把所有已结算纯 Git 候选持续登记在仓外 `<config_dir>/context-leases/*.json` 侧表中，并配套 `require_unreplayable` 死票穷举证明器解除封锁。现行源头自封锁字段详见[回滚规范](../../../../docs/rollback.md)。

## Rejection rationale

1. **仓外可变侧表与 Git/OCC 真实状态存在结构性双写失步**：把静态候选的回滚封锁寄托在仓外侧表上，迫使暂存、部分合流、`recast` 撤销、中断变基、`branch --reset`、整仓搬家与 GC 每一条边都同步清理侧表。连续十余轮审查对抗暴露出二十余处状态组合缺口与约四百行补偿代码（如部分合流残余、跨代次中断引用与二次回滚许可证漏清/误清），证实「以可变侧表补静态对象」必然触发状态组合雪崩。
2. **源头自携带标记与分立挂起键实现零侧表封锁**：已结算纯 Git 候选在提交消息末行自携 `Format: f3-pure-git`，`M2` 自有 `git_fence` 会确定性拒收；挂起变基与多片组发布使用独立持久化键（`pending_f3_rebase`、`pending_f3_landing`），旧版不会误消费。仓外 `<config_dir>/context-leases/` 得以收缩为仅覆盖「在途未结算的 `need_context` 活跃续读回合」，结算或 `ABORTED` 落盘即清。

## Alternatives considered

- **继续修补 `require_unreplayable` 穷举器**：每新增一种批次恢复或部分合流路径都须补写不可重放分支，既违背源头闭合又易在崩溃边界漏锁或死锁回滚。
- **彻底删除 `<config_dir>/context-leases/` 连在途续读也不登记**：在途 `need_context` 会派生 `{attempt_id}:ctx{n}` 子票据，`M2` 不知晓子回合停止证明；仅为在途活跃期保留登记使生命周期严格闭合于单次未结回合内。
- **通用重启前提**：跨版本隔离已落盘静态对象时一律优先采用对象自携带版本标记或分立持久化键，严禁再为静态候选建立跨目录可变同步侧表。
