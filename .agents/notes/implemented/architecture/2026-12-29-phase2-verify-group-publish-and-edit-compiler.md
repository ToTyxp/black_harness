# 隔离验测、原子组发布与编辑编译器

Status: implemented

## Decision

[纯 Git 候选与按需上下文](2026-12-28-f3-pure-git-cutover-and-ondemand-context.md)固定工兵的输入和候选来源。宿主负责编辑编译、隔离验测、合成、发布与恢复，工兵按冻结输入选择改动。每份 `ScopeLease` 绑定一个线程会话，续读按子票据逐次证明停止。并行度来自独立切片与隔离验测。

### 编辑与共享输入

同一分支、同一基线的工兵提示以 `instance_id`、`base_sha`、`branch_goal`、`plan_role`、`documents` 为公共前缀。计划与 `prior_review` 位于 `run_id`、`slice_id` 和切片私有输入之前，便于复用前缀缓存。缓存命中不影响读集、作用域或审计。

内联编辑与工兵共用 [BatchEdit](../../../../contracts/primitives/batch_edits.py)。工兵逐项给出 `op`、`path`、`old`、`new`、`from_path`、`start_line`、`end_line`，无关字段填 `null`。内联编辑可省略无关字段。缺失路径用 `create`，既有 0 字节空文件或小文件整篇改写用 `replace`。后者要求普通 UTF-8 文本、无 NUL、字节有变化，保留 `100644` 或 `100755` 模式，交付清单仍记 `modify`。

`edit` 的短锚点用唯一非空的字面 `old`，大块或重复结构用 `start_line` 和 `end_line`。两种锚点互斥。行号与上下文同为从 1 起的闭区间，编辑必须满足 `1 <= start_line <= end_line <= line_count`。行段的 `new` 为空串时删除整段及其行尾。非空且未带尾换行时，若原末行有终止符，沿用其 CRLF、LF 或 CR。原末行无终止符时不补换行。

所有锚点在同一份 `base_sha` 原文上编译为字符区间，拒绝模糊匹配、越界、重叠与空差异。宿主写对象前检查 `2 MiB` 上限和 Python 语法，合成后独立审计范围、保护、模式、操作、来源对象与签名。`rename` 同验两端。

P6 与 P7 的六个切片共 65 处编辑经离线重放，目标字节逐一相同。严格回执从 70,254 字节降至 57,435 字节，减少 12,819 字节（18.2%）。上下文已有行号，行段锚点无需额外输入。该测量只覆盖回执体积。

### 隔离验测与原子发布

每片先用 `local_verify` 独立验候选。`wait_any` 对账后按 `planned_slices` 顺序收取同一 `run_id` 当前就绪的 `SUBMITTED` 片。锁内验静态与动态读集，锁外按 `histogram` 重放。中间树仅存对象库，组验期间新就绪片进入下组。

终树汇总本组及同批已吸纳片的 `verify_cmd`，去重排序后调用一次 `verify_many`。同次调用中同提交共用单提交模板，每条命令使用私有 CoW 副本，`max_parallel_verifies` 限并发。隔离目录只暴露候选提交、树和文件，命令结束后复核跟踪文件、索引与引用。未跟踪产物不污染其他命令。

复锁重新核验实例、代次、租约、规约、保护、读集和分支尖端。单片写 `pending_landing`，多片以 `mode="absorb_group"` 写 `pending_f3_landing`，记录 `lease_ids` 与逐片 `group_verifies`。`publication_leases` 保持占位。单次 CAS 验各源引用并推进分支，全组转 `ABSORBED`，逐片记 `join_verify`。首票返回 `group_lease_ids` 与 `group_landed_oid`，续等返回余票。

跨版恢复遵循[回滚规范](../../../../docs/rollback.md)。组发布日志在推进引用前落盘。M2 遇未结组保锁，前滚后按组提交从目标分支是否可达决定补结全组或恢复检出并退回 `SUBMITTED`。恢复不逐片重发。

### 组验与隔离探针

组验按 `(tree_oid, cmd)` 缓存成败，按命令字典序报首败。保序二分直接验明相邻前缀一过一败，避免把门禁结果视为单调函数。健康前缀原子发布，首败片在组前基线上单独重放一次归因并转 `ESCALATED`，后续片保持 `SUBMITTED`。

`failure_attribution` 记录 `failure_class`、`tree_oid`、`failed_cmd` 和 `contributing_slices`。源候选自验失败为 `local_candidate_failure`，同树同命令结果矛盾为 `nondeterministic_command`。

- 在首败前缀树 `T_r` 上，按字典序选取同批已吸纳片与健康前缀的首个失败门禁。若 `r = 1` 或隔离探针也破坏已吸纳片门禁，判 `regression_obligation`。贡献者为该组验命令的全部持有片与首败片。
- 自身命令仅在推进后的基线上失败为 `interaction_failure`。前缀与首败片各自通过、合并失败为 `multi_candidate_interaction`。
- 组验仅首败片自身命令失败、探针仅已吸纳片门禁失败时判 `inconclusive_attribution`，附 `probe_failure`。

### 分片与热池准入

共享接口先单独冻结。同域内写集互斥的两个子任务进入同批 `slices[]`，各自持有租约和聚焦门禁。集中注册表按所有权拆成独立输入，由 `make gen` 或单一汇总切片接线。各片按实际就绪情况参与组验，排他写集 `X` 始终覆盖未建路径，保护规则不释放占位。

[模型策略](../../../../model-policy.json)维持单批默认 4 槽，`max_threads=12`、`max_active_turns=16`、`max_active_worker_turns=12`。工兵按角色占槽，`worker:readonly` 描述沙箱权限。非工兵活跃数低于总槽与工兵槽之差时，优先准入排队的 `review`、`consult`、`exec`。运行器按 `is_worker` 分类，报告 `active_worker_turns` 与 `queued_worker_turns`。

运行器无子进程采样守护进程与 app-server 的 RSS，Darwin 使用 `proc_pidinfo`，Linux 读取进程的 `statm`。`app_rss_bytes` 超过 `soft_max_rss_mb`（默认 4096 MiB）且已有活跃回合时暂停追加工兵，保留非工兵准入和既有回合完结能力。空池仍可启动首个回合。池状态同时报告 `rss_backpressure`、`oldest_worker_queue_ms` 和 `oldest_non_worker_queue_ms`。

`TurnResult.metrics` 分列池内排队 `queue_wait_ms`、从 `turn/start` 至首条输出流事件的 `ttft_ms`、首条消息增量至完结的 `decode_ms` 和解码速率 `decode_tok_per_sec`。这些观测用于区分排队、首条输出等待与解码成本。M2 的 `*_write_turns` 和 `is_write` 仅由观察面板只读归一。

## Alternatives considered

- 单独的文件下标与半开区间元组会在续读时引入下标漂移，还需在上下文闭区间和编辑坐标间转换。统一的路径与闭区间可由同一份结构化契约校验。
- 依赖非空 `old` 无法改写既有空文件。删除再新建会改变操作含义并丢失原模式。`replace` 保留文件身份与既有交付记录格式。
- 单租约并发多个回合会打破池按租约与代次绑定线程的互斥条件，停止证明也无法沿用。独立切片保留逐票停止与恢复语义。
- 共享写集 `X+M` 和行级锁需要额外的并发持有者与历史门禁状态。注册表按输入分片后，既有排他锁和组验即可覆盖所有权与组合风险。
- 可写工兵、原位 jj 变基与跨树干合并列车需要额外工作区、图锁和恢复日志。纯 Git 重放与同批组发布把恢复范围限制在已登记的候选和租约内，各树干保留独立门禁与审查证据。
- 固定扩池到 `(16, 22, 16)` 缺少负载依据。保留槽与 RSS 软水位分别约束非工兵饥饿和追加工兵的内存压力，空池保活避免所有请求同时等待。
