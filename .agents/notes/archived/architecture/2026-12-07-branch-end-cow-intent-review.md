# 分支收口 Codex CoW 集中意图对齐与 repo_head_sha 证据链

Status: archived

归档说明：由分支队长手工调用 bbx exec --sandbox cow 执行分支收口审查的早期机制已被独立 boxes/review_engine/ 黑盒与树干出口三态集中审查取代，现行设计见 .agents/notes/implemented/architecture/2026-12-21-trunk-exit-three-mode-review.md 与 docs/architecture/review-delivery.md。

## Decision

切片工兵负责实现并实跑聚焦的 `verify_cmd`，落票以冻结验测结果为依据。待 `feat/<slug>` 分支内各波次合流至 `child_wt` 后，由分支队长携带主控会话 ID（`--agy-session <coordinator_cid>`，且批次级 `agy_session_dir` 不可被单个切片覆盖）调用 `bbx exec <child_wt> --sandbox cow --multi-agent`，传入 [审查提示词](../../../../boxes/conductor/prompts/CODE_REVIEW_PROMPT.md) 和 [输出 Schema](../../../../boxes/conductor/prompts/CODE_REVIEW_SCHEMA.json)。独立 Codex 审查分身对照主控原始计划和用户原话核验意图，实跑合流后的门禁和探针，并检查漏测。发现意图偏差或测试缺口时由队长补派一轮 `bbx work` 并复审。

为杜绝拿旧快照审查报告交卷，[bbx_cli.py](../../../../assembly/bbx_cli.py) 在 `bbx exec` 回执中确定性写入实际检出的 `repo_head_sha`。分支队长在每次补派修复、薄接线或同步上游产生新 `HEAD` 后须对新组合复验，交卷回执必须满足 `reviewed_sha == verified_sha` 并附带 `main_base_sha`、审查结论与实测摘要，使主控无需重读实现源码即可完成确定性终审。

## Alternatives considered

- **强制每个切片工兵自写完备单测并由底座硬拦截缺测落票**：对小改动切片会造成大量冗余测试成本，对跨模块耦合的多切片任务会产生互相冲突的临时 mock 并在合流后返工，得不偿失。
- **在切片工兵内部再派生分身做自审**：会在 Codex 工兵内部叠出深层嵌套且只看得见单切片局部视图，无法在合流后的完整分支视角核对全局意图与跨切片集成。
- **沿用无 `repo_head_sha` 的纯文本审查摘要**：当分支经历补修或同步上游后，纯文本结论无法确定性证明审批的 `verified_sha` 就是实际受审的提交组合，回执的 `repo_head_sha` 提供可直接核对的提交标识。
