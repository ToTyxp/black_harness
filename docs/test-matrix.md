# BBX Go 迁移行为验收矩阵

用这张表从原版行为找到 Go 测试、反例与应留存的证据。先核对会丢任务、重复派工、错误合入或误释放工作区的失败窗口，再逐组签收。**有测试入口、有执行记录和已证明行为等价是三种不同的结论。**

## 复核同一候选

1. **锁定对照。** 原版固定为 `34b70c13aa33e8052f001f2d97695b91aea87f88`。该版 `tests/suites.json` 的 15 组模式匹配 124 个 Python 测试文件和 17 个 Observer Node 测试文件，文末列出原文件定位。混合文件中的删减按[迁移边界](migration.md)逐项处理。
2. **找到实际入口。** 在候选树的[套件清单](../tests/suites.json)中查 `id`、`owner` 和 `gate`。分别核对 `required` 的必需项、`release` 的发布项与 `external` 的外部证据，不能用局部启用代替整套放行。`@名称` 对应[迁移登记目录](../tests/fixtures/migration/)中的同名 JSON，沿 `package`、`contract`、`fixture`、`integration` 查包、契约测试、原版样本和跨层入口。`路径:测试名` 直接定位指定包的测试。
3. **核对独立证据。** 用同一提交、树和本轮测试事件检查命令、输入、结果、计数和副作用。若名字在包内和 `tests/integration` 各出现一次，先查集成入口实际调用哪条路径。包装器转调同一用例只产生一份行为证据。需要真实进程或 Git 状态时还要查系统层。
4. **如实记录缺口。** 下表是静态定位及签收条件。缺入口、缺反例、用例跳过、只有旧结果或外部依赖未满足时，保留对应项待验。不能用其他组的通过数、模型回复或 100% 语句覆盖抵消。

例如核查中断后重放，可先定位 `TestBBXMCPRuntime`，再按[隔离验收规程](acceptance.md)查看或复现。以下命令只定位源码，不运行测试。

```text
git show -s --format='%H %P %T %s' HEAD
git show HEAD:tests/suites.json
git show HEAD:tests/fixtures/migration/jobhost.json
git grep -n '^func TestBBXMCPRuntime(' HEAD -- 'tests/system/*_test.go'
```

核对名字时只接受 Go 顶层测试声明，排除夹具源码中的同名字串。最终以本轮事件的包名、完整测试名和退出状态关联原始断言。原版独立读端按 [Observer 专项规程](observer-acceptance.md)另验。

## 合流前先验证的失败窗口

| 优先场景 | 原版公开用例 | 同一任务必须同时满足的条件 |
|---|---|---|
| 登记已写，主机尚未取得执行权 | `test_s3_wal_without_host_is_not_relaunched`、`test_request_index_failure_preserves_one_host_launch` | 中断后用原请求重放，票据、代次和首次提交证据不变。检查启动次数、索引告警、预算及分支引用。禁止通过重放另起主机。 |
| 取消与实际启动竞争 | `test_abort_queued_lease_prevents_start_when_slot_reopens`、`test_s3_unreachable_live_pool_cannot_prove_exit` | 分别在排队、发送后尚未回执及已启动时取消。没有匹配证明时保留 UNKNOWN、租约和费用，只有同一尝试的未启动证明才可退回相应占用。 |
| 并发等待与验后漂移 | `test_s2_parallel_wait_rechecks_tip_after_verification`、`test_absorb_group_abort_after_advance_settles_all_members` | 两个等待者同时进入。验测期间改变目标或读针，再在引用更新前后中断。恢复应只公布一次，不能拆散同批终态、遗漏失败或吸收旧树。 |
| 委派与接管竞争 | `test_revocation_wins_while_gate_is_unlocked`、`test_each_commit_and_rename_source_audited_even_on_takeover` | 撤销抢先时不得合入。接管逐提交核对重命名来源和实际提交范围，拒绝错误实例、草案漂移和父分支保护更新。 |
| 审查刷新与目标漂移 | `test_plan_change_at_refresh_archives_full_review_without_repeating_gate`、`test_archive_rejects_rebinding_a_refresh_or_stale_semantic_evidence` | 对比计划摘要、审查基线、目标树、归档链和 gate 次数。纯同步和人工编辑分开断言。旧审查不能为新目标签字。 |
| 已安装快照与原版观察端 | `test_snapshot_batch_handoff_rebase_and_gc`、`test_resumed_exec_matches_each_ledger_interval` | 用同一快照从真实入口生成事件和终态，原版 Observer 能读取本轮任务并正确归因，读取前后业务文件、引用和索引不变。缺少本轮数据时维持待验。 |

## 从进程行为查证据

下列均为 [tests/system](../tests/system/) 的入口。固定响应由本地 Go 测试程序提供，进程、管道、文件、锁、真实 Git 引用和账本是可观察证据。固定回执只验证确定性处理，不能证明模型的真实生成质量、语义审查或外部服务可用性。

| 行为与源码 | 系统测试 | 关键断言和证据边界 |
|---|---|---|
| [真实命令行](../tests/system/bbx_cli_test.go) | `TestBBXCLIProcess` | 对照冻结的帮助和输入错误，核验 stdout、stderr、退出码和拒绝事件。业务执行看下面的工作流。 |
| [MCP 协议](../tests/system/bbx_mcp_test.go) | `TestBBXMCPProcess` | 比对 15 个工具、握手、参数和 stdin、超限和恢复。这里的命令端只回显输入。 |
| [MCP 到真实 CLI 与作业主机](../tests/system/bbx_mcp_runtime_test.go) | `TestBBXMCPRuntime` | 保护路径拒绝不留运行。内联登记后断桥重连，同请求同票据、同主机，改参报冲突。等待吸收只产生一轮，尝试数为零。主工作区不动，状态对应实际提交，主机与验测进程退出。 |
| [安装快照的桥接续](../tests/system/bbx_mcp_current_darwin_test.go) | `TestBBXMCPCurrent` | Darwin 下不设 `BBX_RUNTIME_BIN`，只对测试子进程订阅 `NOTE_EXEC`。契约不符拒绝调用，不支持接续时保持原桥，调用未结束时不得换代。确认半帧已发出且管道无未读字节，再切换 `current` 并补完帧。核对同一 PID 在空闲和帧边界换代、协议保持与连续批帧顺序。CLI 为固定 Go 对端。 |
| [分支与内联修复](../tests/system/bbx_workflow_test.go) | `TestBBXWorkflow` | 核对建支更新、历史投影、脏区拒绝、修复后复验、暂存和重铸。拒绝时保留未跟踪文件及旧候选。 |
| [并行交付](../tests/system/bbx_concurrency_test.go)及[验测清理](../tests/system/bbx_concurrency_gate_test.go) | `TestBBXConcurrency`、`TestBBXVerifierEarlyExit` | 跨分支同名路径独立，同一请求至多一次登记。验测中目标漂移拒绝，主机被中断时保留未知状态。早退后锁、验测进程和独占目录均释放。 |
| [普通子分支](../tests/system/bbx_branch_merge_test.go)和[委派](../tests/system/bbx_delegation_test.go) | `TestBBXOrdinaryBranchMerge`、`TestBBXDelegation` | 旧 SHA 拒绝不改状态。合法交付检查父树文件、分支实例、委派状态、工作区清理、冷历史及永久记录。普通子分支合入不能证明主干确认成功。 |
| [队长中继](../tests/system/bbx_lead_test.go) | `TestBBXLead` | 固定通信对端覆盖错误身份、主干缺新审查、子分支交付与恢复、协议失败和 SIGTERM 清收。核对会话复用、实际调用次数、脏文件及锁，真实 AGY 交互另验。 |
| [池与执行入口](../tests/system/bbx_pool_workflow_test.go) | `TestBBXPoolProtocol`、`TestBBXExecAndConsult` | 使用固定协议对端，检查成功、部分输出、失败和停止不确定时的占用，以及排空后套接字、观察文件、锁与进程清理。 |
| [工兵派工与恢复](../tests/system/bbx_worker_test.go) | `TestBBXWorkerJob`、`TestBBXWorkerRecovery` | 固定回复请求续读，核对读针 blob、首轮与续读授权、实际验测和吸收。阻塞首轮不得发布，后续显式续跑复用会话、保留旧轮，批量交接匹配暂存提交。 |
| [运行、审查与中止](../tests/system/bbx_cancel_test.go) | `TestBBXRunCancellation`、`TestBBXReviewCancellation`、`TestBBXJobAbort` | 以同代次的实际登记为同步点，区分确认中断与结果未知。只发一次中止，核对 PID、回合身份、退出码、占用和未发布状态。 |
| [审查门禁](../tests/system/bbx_review_gate_test.go)和[固定报告](../tests/system/bbx_review_runtime_test.go) | `TestBBXReviewGateFailure`、`TestBBXReviewRuntime` | 门禁拒绝时验测退出码、审查退出码、账本与未归档状态相符。传输成功但报告无效不得消耗有效轮次。通过后目标前进令旧证据过期。缺确认端口时必须拒绝且主干不动。 |
| [发布回执](../tests/system/bbx_release_pipe_test.go) | `TestPublishedReleaseSurvivesClosedPipe` | 发布进程遇到真实断管时，核对已切换的三个指针、写回执失败诊断和退出码。该用例的冒烟对端是固定替身。 |
| [钩子观测输入](../tests/system/bbx_observer_test.go) | `TestRuntimeHookObserverInput` | 只核 Go 生产者写出的事件身份、归属和重放字节。原版 Node 的读数、关联和只读校验另附。 |
| [历史复验](../tests/system/check_history_test.go) | `TestParallelHistory` | 五笔提交中故意保留两类中间错误。核对每笔真实事件、独立报告、提交顺序和整体拒绝。超额配置应在开工前拒绝。 |
| [工程检查器](../tests/system/check_test.go) | `TestCommitThroughInstalledHooks` | 在独立仓安装真实钩子，核对违规候选被拒、修复后提交成功和仓库状态。 |

### 需要另行验收的事项

- **原版对照和人工评审。** `python-baseline` 需保留冻结输入、原版公开输出和差异解释。`manual-review` 需记录评审人及其核对的父树、候选树和批准项。源码有登记或样本文件，仍要复核样本是否覆盖承诺的语义。
- **真实模型协作。** `real-agent` 由获准的真实 Agent 生成候选并完成语义审查。保留模型与档位、身份、耗时、Token、费用及未知项。固定算法独立校验输入、状态转移、证据完整性和合入资格，以任务与提交 ID 对接两份结果。
- **原生弹窗。** 按[运行手册](runtime.md)分别验证 CLI、MCP 的主干合入和原需人工确认的 Codex 钩子。逐次核对弹窗与冻结请求是否一致，验证默认取消。拒绝、超时、中断、未知返回或弹窗不可用时均不得放行。另验 AGY 的询问仍交给宿主。
- **主干确认。** 无确认能力时应返回 `MERGE_CONFIRMATION_REQUIRED`，原因是 `unavailable`。模拟同意只验证程序分支。缺少用户本人当次确认、受审提交与实际合入回执的对应证据时，不签收主干合入正例。
- **并发与中断的组合。** 单个主机被中断不能证明混合批次在写引用前后都能原子结算。普通子分支合入也不能证明委派撤销与冻结接管竞态、父计划变化后的完整刷新。逐个核对上方失败窗口，缺同树记录的组合继续待验。
- **原版 Observer 和正式安装。** `observer` 另附同一候选产生的完整分支、任务时间轴、热池、审查与合入事实，及原版显式读取、自动发现和读前读后文件比对。发布替身测得的成功和仅有账本样本都不足以完成正式签收。

## 15 组行为矩阵

每行保留一类可独立验证的行为。相邻列列出可以复用的入口，末列说明还要采集什么。跨组只允许引用同一份原始证据，不能把一次运行重复算作多个独立验证。

### 守卫、编排和执行

| 原套件与行为 | 基础入口 | 联动核验 | 必须观察的结果 |
|---|---|---|---|
| `security-guard` 凭据、宿主来源和锁 | `TestGuardAuthHandoff`、`TestTranscriptReadBoundary` | `TestGuardPreflightHandoff`、`TestGuardChainHandoff` | 可信父消息、伪造锁、错误对话和截断记录分别走公开宿主入口。被拒操作在外部动作前停止，拒绝码和预检事件相联。 |
| 同组，路径、Git 和批量写入 | `TestGuardTraversalHandoff`、`TestGitScanHandoff`、`TestPathRulesFrozenOverlap` | `TestGitFenceHandoff`、`TestFileWritesHandoff` | 同查旧址、新址、目录后代、未创建路径与别名。重命名来源、符号链接迁移、并发范围交叉任一违规都不能留下局部改动。 |
| 同组，角色、委派、沙箱及 RPC | `TestGuardScopeHandoff`、`TestGuardPolicySandboxMatrix` | `TestTurnSandboxHandoff`、`TestCodexApprovalHandoff` | 逐角色核对允许和拒绝。工兵不得取得交互批准，错误身份、越级委派或私有根重叠须在实际命令、文件和回调三条入口一致拒绝。 |
| `conductor-and-observer` 声明式资产与角色约束 | `TestFrozenConductor`、`TestConductorAgentIsolation`、`TestConductorReviewContract` | `TestConductorRuntimeReferences`、`TestReleaseContract` | 核对编排规则、提示词、策略引用、示例参数与单层委派。删除一个必要资产、改错模型示例或扩大角色权限，发布和契约检查都应报出来源。 |
| 同组，AGY 计量和中继 | `TestAGYMeterHandoff`、`TestGuardRelayHandoff` | `TestRelayFrozenDispatch`、`TestRelayBoundCollection`、`TestBBXLead` | 连续与断尾事件、重复上报、退订、超时和进程退出后检查绑定、去重、诊断截断及活跃会话保护。此组不代验独立 Observer。 |
| `codex-runner` 模型路由、目录与审批 | `TestModelPolicyTurnResolution`、`TestRunnerPortWorkerHandoff` | `TestRunnerCatalogHandoff`、`TestCodexFrameStream` | 固定目录和策略输入覆盖档位上限、刷新错误、无效回执、超限帧和审批拒绝。记录请求参数与实际启动次数。 |
| 同组，队列、公平性和热池 | `TestRunnerDrainContract` | `TestPoolPressure`、`TestAdmissionRaces`、`TestPrivatePoolService` | 槽满、内存压力、代理或配置变化、旧实例排空和替换失败时核对队列次序、占用上限与单一归属。活跃回合不可被误排空。 |
| 同组，并发路由、分离和停止 | `TestWorkerRequiresReadonly` | `TestTurnRouteContractPort`、`TestAppServerContractPort`、`TestDetachTransfersPendingRequests`、`TestLeaseStopEvidence` | 同时派发多个输入，逐一匹配不同有效终态。取消前、发送后、迟到回复、共享服务退出和切换代次分别断言未误派工、未重复计费、未提前释放。 |

### 租约、工作树和恢复

| 原套件与行为 | 基础入口 | 联动核验 | 必须观察的结果 |
|---|---|---|---|
| `lease-kernel` 票据、主机与幂等性 | `TestSubmitReceiptWire`、`TestJobHostRestoresOriginalBatch`、`TestOCCLeaseIndexHandoff` | `TestSubmitContractPort`、`TestOCCCampHandoffHandoff` | 真实主机须接到正确 PID 交接和完整 GO 帧才运行。空帧、半帧、超时、启动失败和只读日志分别核对派工次数、原票据、失败记录与诊断脱敏。 |
| 同组，授权、停止和撤销 | `TestOCCLeaseOwnerHandoff`、`TestOCCPoolLostHandoff` | `TestOfflineReservationAuthority`、`TestAbortContractPort`、`TestOCCParkLostHandoff`、`TestBBXJobAbort` | 旧代次、错误池、相同租约多个活跃行、错误配置与缺少宿主退出证明不得退费或放锁。核对停止证明、审计和工作区三者。仅版本回滚专用的租约侧表退役。 |
| 同组，批量恢复与并发等候 | `TestOCCPendingLeasesHandoff`、`TestOCCLeaseTransitionHandoff` | `TestOCCWaitAnyHandoff`、`TestLeaseRecoveryHandoff`、`TestRestoreGroupContractHandoff` | 全组前进后中断、健康成员与失败成员共存、重复等待、限定票据等待。失败仍可读，每一有效成员只结算一次。 |
| `occ-core` 仓库身份与冻结基线 | `TestOCCRepositoryPort`、`TestOCCSnapshotPort`、`TestOCCBranchWire` | `TestOCCWorkspacePort`、`TestBranchConfigureContractHandoff` | 真 Git 仓绑定和迁移路径。目录搬迁可修复，复制不能继承所有权。同名新实例不可读取上一个实例的授权和历史锁。仅旧实体克隆退役。 |
| 同组，编辑、上下文与预算 | `TestBatchEditsPathRules`、`TestOCCContextContractPort`、`TestOCCBudgetContractPort` | `TestWorkerAttemptEvidence`、`TestOCCWorkerContractPort`、`TestBBXWorkerJob` | 合法与越界行段、同文件多次编辑、重试、耗尽和无启动证明。核对冻结输入字节、上下文轮次、授权次数、候选 diff 与失败无副作用。 |
| 同组，候选验测与读针 | `TestOCCCandidateTreePort`、`TestOCCPinsPort`、`TestOCCCheckoutPort` | `TestVerificationHandoff`、`TestCandidateAuditContractPort`、`TestVerifyLogHandoff` | 检出、索引、HEAD 均为同一候选。验测期间修改受管文件、引用或读针须失效。区分空闲超时和墙钟超时，保留日志两端及退出码。 |
| 同组，重铸、变基和并行回合 | `TestOCCAdvancePort`、`TestOCCAttemptsContractPort` | `TestOCCRebaseContractPort`、`TestOCCRecastContractPort`、`TestOCCRoundExecutionContractPort`、`TestBBXWorkerRecovery` | 已付费结果和证据可恢复，禁止重派。新旧代次、失败成员和独立候选互不替代。共享验测只对对应的最终树生效。 |
| 同组，日志、暂存和交接 | `TestOCCJournalGitProof`、`TestOCCDirtyPort`、`TestOCCMergeReceiptPort` | `TestStageReceiptContractHandoff`、`TestJournalFinishContractHandoff`、`TestPreparedLandingContractHandoff` | 在写日志、发布引用、改工作区和确认回执之间逐处中断，重开核对紧邻后继关系、幂等性、脏区保留和失效证据拒绝。 |
| `occ-gc` 干跑与四类引用 | `TestGCRefBucketsPort`、`TestGCLockContractPort`、`TestGCCacheContractPort` | `TestCollectContractPort`、`TestCLIGCHandoff` | 干跑前后比较文件和锁清单。实际清理须先核工作区、实例与活跃任务。对比删除数、拒绝原因、Git 引用和永久证据。 |
| 同组，冷归档和中断恢复 | `TestOCCLeaseOwnerHandoff` | `TestGCArchiveContractPort`、`TestGCInterruptedPort`、`TestGCOwnerContractPort` | 仅旧 jj 清收退役。保留冷归档可追溯、脏数据保护、复制与迁移区分，以及未完成整批不可部分删除。不能按 `legacy` 文件名整套剔除。 |
| `occ-plan-tree` 父子拓扑和内外两级合入 | `TestBranchSnapshotWire`、`TestOCCMergeReceiptPort` | `TestOCCFinishMergeHandoff`、`TestCLIMergeBranchProjection`、`TestBBXOrdinaryBranchMerge` | 核对父实例、审查基线和子分支范围。合入前重新检查保护和引用。模拟两个同级分支抢先合入，旧目标必须重新验测。 |
| 同组，委派生命周期与清理 | `TestOCCDelegationPlanHandoff` | `TestOCCDelegationContractHandoff`、`TestOCCDelegateScopeHandoff`、`TestDelegateContractPort`、`TestBBXDelegation` | 串联开启、缩小、升级、冻结接管、中止。每个中断点都核对可写范围和父分支所有权。已撤销分支不得通过普通子分支入口合入。 |
| 同组，交付证据传承 | `TestReviewPortHandoff` | `TestBranchReviewHandoff`、`TestOCCLatestReviewWire` | 历史通过记录不能替代本轮门禁。审查后出现新的提交、父计划改动、未认领输出或上游同步，都须按各自证据重新判定。 |

### 审查、公开契约和工程围栏

| 原套件与行为 | 基础入口 | 联动核验 | 必须观察的结果 |
|---|---|---|---|
| `review-engine` 预检、模式和归档 | `TestReviewPolicyGateCommands`、`TestReviewReportPort` | `TestReviewEnginePort`、`TestReviewModesPort`、`TestReviewEnvelopePort`、`TestBBXReviewRuntime` | 基于同一差异、原始计划和角色选择模式。无效回执、超预算和诊断缺损不得写入通过记录，已有归档不能被覆盖。 |
| 同组，增量与刷新 | `TestReviewPortHandoff` | `TestReviewPlanRace`、`TestReviewSchemaAndArchives`、`TestReviewInheritance` | 比较完整、增量与只跑门禁的刷新。摘要、树、覆盖区间、语义审查或父链不符时拒绝复用。同步夹带人工编辑触发完整审查。 |
| `cli-and-protocol` 语法、宿主参数与 MCP | `TestGrammarContract`、`TestMCPContract`、`TestMCPHostToCLI`、`TestMCPPatchToDecodedOptions` | `TestCLIPlanSessionHandoff`、`TestBBXCLIProcess`、`TestBBXMCPProcess` | 核对 18 条 CLI 命令、15 个 MCP 工具及 16.0 契约。文件、stdin、行内 JSON 和宿主注入分别验证相同参数、错误与退出。非公开工具不得出现在工具清单。 |
| 同组，回执和状态投影 | `TestReceiptStrictFrames`、`TestPublicExitStrictReceipt`、`TestSubmitReceiptWire` | `TestCLIStatusHandoff`、`TestCLIProjectionHandoff` | CLI 保留完整事实。MCP 默认活跃，显式历史开关可回查。超限、非法 UTF-8、失败及不完整证据单列。公开投影不能替代内部票据恢复。 |
| 同组，账本、原语、端口和值对象 | `TestFactLedgerPortHandoff`、`TestLedgerBindingPersistence`、`TestRuntimeEnvGitWorktree`、`TestPathRulesFrozenOverlap` | `TestWorkerDeniedEvidence` | 绑定路径与消息须跨包往返。并发追加、断尾、索引损坏、重放和跨工作区隔离分别核对事件 ID、文件字节、统计和脱敏。定向检查 Unicode、符号链接与字节路径。 |
| `repo-fences` 静态规则和套件认领 | `TestFast`、`TestPrimitiveOwnership`、`TestContractOwnership`、`TestBadRegistration` | `TestActivationNamedEntries`、`TestActivationSelectors` | 每条规则需要一个合规树和一个仅触发该规则的反例。登记文件、预期样本、包和入口必须同树。伪造登记、缺失用例、反向导入及错误目录均阻断。 |
| 同组，提交路径、并行测试与诊断 | `TestAlternateIndex`、`TestMergeRejectsRepairedHistory`、`TestPackageIsolationAndFailureOrder`、`TestCommitThroughInstalledHooks` | `TestReplayMerge`、`TestRaceToolMissing` | 临时 Git 仓复现选择性暂存、坏中间提交、遗漏包、缓存、跳过及竞态工具缺失。确认首错、退出码和未覆盖块能回到原提交。 |
| 同组，历史复验并发与隔离 | `TestFrozenReplay`、`internal/check/unit:TestBudgetLimits`、`TestParallelReplayKeepsOrder` | `TestConcurrentAffectedTrees`、`TestParallelHistory` | 任务按冻结首父和候选树确定影响范围。核对独立索引、临时目录、并发上限、损坏历史与候选移动。只有历史无缺漏且全部合格才验末树。真实历史的[串行与并行逐包对照](acceptance.md)另附两轮原始块与测试终态。 |

### 发布、总装和独立 Observer

| 原套件与行为 | 基础入口 | 联动核验 | 必须观察的结果 |
|---|---|---|---|
| `dirty-rollback` 混合套件 | `TestOCCDirtyPort`、`TestJobHostRestoresOriginalBatch` | `TestLeaseRecoveryHandoff`、`TestOCCWorkspacePort` | 仅退役 M2 与 HEAD 之间的回滚、跨版本前滚对账及兼容状态。保留脏区不得覆盖、路径搬迁防冒领、已扣预算、首次主机启动唯一、批量失败不可半结算和正常版本内中断恢复。 |
| `assembly-release-smoke` 构建与切换 | `TestReleaseContract`、`TestRejectAdditionalReleaseFiles`、`TestOCCWriterSnapshotHandoff`、`TestPublishCutover` | `TestPublishedReleaseSurvivesClosedPipe`、`TestReleasePolicyCommand` | 跨代稳定名单退役。比较 Git 固定树和源码构建的真实资产，验证只读权限、命令可执行、策略与超时一致。写者未排空时不可切换，失败时原有效实例仍可用。 |
| 同组，实际安装冒烟 | `TestReleaseSmoke`、`TestSmokeRejectsBadReplies`、`TestReleasePolicyHandoff` | `TestReleasePolicyCommand`、`TestBBXCLIProcess` | 在独立安装目录使用同一版本二进制，核对状态、钩子决定和工具清单。切换前后的桥都要记录真实可执行路径和版本，不能让旧桥代验新版本。 |
| `assembly-mcp-and-hooks` stdio 与进程生命周期 | `TestMCPBridgeSession`、`TestMCPMainHandover`、`TestGroupCancellation` | `TestBBXMCPProcess`、`TestBBXMCPRuntime`、`TestBBXMCPCurrent` | 初始化、工具调用、批帧、超限、重号、撤销、断管和快照切换逐一留帧。核对响应顺序、原 stdin、退出及后代进程释放。 |
| 同组，宿主事件、确认与安装 | `TestPreToolDenyReceipt`、`TestHookPostFailureDeduplication`、`TestHookStopUsageAndPlan`、`TestMCPMergeDecision` | `TestCodexActiveRelease`、`TestCodexModeBinary`、`TestCodexHookProfileOwnership` | 核对角色、确认文案和合入前目标。拒绝、取消、超时和不可用时引用不变。确认替身只证明判定分支，真实宿主入口、安装失败还原和正式交互须另验。 |
| 同组，观测事件所有权 | `TestRejectionEvidence`、`TestLedgerProjectionInputs` | `TestObserverProjection` | 检查运行状态、计量和审查归档之间的引用。一条调用只有一次计费。跨工作区、越权身份或缺证据时，不展示私有内容。 |
| `assembly-occ-delivery` 分支交付 | `TestCleanupEventAfterMerge`、`TestOCCWriterSnapshotHandoff` | `TestBranchHandlerContractPort`、`TestSubmitContractPort`、`TestWaitContractPort`、`TestCLIReviewEvidence`、`TestCLILandEvidence` | 串行验证建支、派工、等待、修复、审查、合入、再开及清理。比对每步 Git 树、回执、票据和引用。真实进程须能从新的 CLI 或 MCP 会话恢复。 |
| 同组，争用、预算和审计 | `TestOCCBudgetContractPort`、`TestJobHostRestoresOriginalBatch` | `TestOfflineReservationAuthority`、`TestWorkerAttemptEvidence`、`TestWorkerDeniedEvidence` | 使用同批两片、共享池及相同请求的竞争调用。在派工前拒绝、发出后结果不明、提交前漂移和锁丢失时，检查占用、收费、停止及告警全部一致。 |
| 同组，委派、计划与审查交接 | `TestConductorReviewContract`、`TestBranchSnapshotWire` | `TestBBXLead`、`TestDelegateContractPort`、`TestCLIMergeBranchProjection` | 真实计划包含两个并行子分支和一个委派。验证交接后权限、未认领输出阻断、对齐证据、计划变更需刷新、收尾可重入。保留每次决策的候选 ID。 |
| `observer-node` 独立读端 | 原版 `reader*.test.mjs`、`server.test.mjs` | `TestRuntimeHookObserverInput` 与原版读取 | 原仓保持只读，不迁移其 Node 代码。给定 Go 本次生成的分支记录、合入证据、日 JSONL、池状态，核对仓库与会话隔离、查询范围、停止状态和缺失文件处理。 |
| 同组，时间轴、告警和关联 | 原版 `timeline.test.mjs`、`slicer*.test.mjs`、`tracer_dag*.test.mjs` | [Observer 原版读端专项](observer-acceptance.md) | 沿同一任务、分支实例、轮次和审查链核对图节点、事件去重、告警生命周期与终态。区分未知耗时与零耗时。保存读前读后校验结果，不使用临时转换器补齐字段。 |

## 16 个原版检查入口如何留证

表中名称对应原版 `scripts/checks/<名称>.py`。检查命令的共同前缀为 `.git/bbx/bbx-check`，当前归属以 [套件清单](../tests/suites.json) 为准。每行的正例和反例要在同一规则版本下独立执行。人工检查项附父树差异和评审结论。下列入口是建议的采证位置，清单启用状态不能当作执行成绩。

| 原检查 | Go 入口与可定位用例 | 放行证据 | 必须拒绝或补证的情况 |
|---|---|---|---|
| `check_fast` | `fast`、`TestFast`、`TestSelectedGraph` | 完整候选的命令、树 ID、输出和退出码 | 任意子检查失败但总入口成功 |
| `check_repo_layout` | `fast`、`TestReject`、`TestFileMode`、`TestRejectAdditionalReleaseFiles` | 文件路径、类型、大小、权限和实际快照清单 | 越界文件、脚本、额外发布物或遗漏必需项 |
| `check_box_boundaries` | `fast`、`TestForbidden` | 生产及测试导入边与模块归属 | 盒间直连、契约逆向依赖、语汇访问 I/O |
| `check_primitives_ssot` | `fast`、`TestPrimitiveOwnership` | 导出名唯一，另列真实跨层或跨盒使用方 | 重复归属、改名复制或无复用依据 |
| `check_architecture_docs` | `fast`、`TestDocsAndOwnership` | 四层文档、模块清单和对应公开入口 | 缺层、路径漂移或新增模块无归属 |
| `check_docs_and_notes` | `merge`、`TestActivationTransition`、`TestBrokenIntermediateCommit` 加独立评审 | 父树、候选文档、固定原版 SHA 和批准条目 | 浮动基线、未批准删减或无说明的接口差异 |
| `check_test_suites` | `fast`、`TestActivationNamedEntries`、`TestContractOwnership`、`TestMissingAndInactiveEvidence` | 登记、样本、完整测试名和实际本轮事件 | 空用例、伪造名字、无归属或无执行结果 |
| `check_no_test_backdoors` | `unit`、`TestUnacceptableRun`、`TestOmissions` | 生产边界、真实包执行和独立断言复核 | 测试特判、普通实现移入测试文件、跳过或空断言 |
| `check_hardcoding_ssot` | `merge`、`TestProductCommandOwnership` 加策略归属评审 | 列出每个常变项的默认来源和调用方，变更后核对各入口 | 多处独立默认、把当前值写入无关测试 |
| `check_lifecycle_coverage` | `integration`、`TestUnstagedRepairAndStaleReports`、`TestGroupCancellation`、`TestBBXVerifierEarlyExit` | 成功、失败、取消后对比进程、锁、临时目录和索引 | 残留、未确认停止即释放，或下一轮读取上次状态 |
| `check_handoff_contracts` | `integration`、`TestRunnerPortWorkerHandoff`、`TestSubmitReceiptWire`、`TestRuntimeBindsIsolatedPorts` | 发送与接收两侧同一身份、字段、错误码和副作用 | 错误代次、私读状态或静默默认替代必需字段 |
| `check_mcp_schemas` | `system`，结合 `TestMCPContract`、`TestMCPPatchToDecodedOptions`、`TestBBXMCPProcess` | 真实工具清单、字段类型、必需项、委派变体和宿主解析结果 | 非公开工具、放宽枚举、错误互斥或宿主不支持的正则 |
| `check_output_ssot` | `system`，结合 `TestReceiptFidelity`、`TestFrameDrain`、`TestBBXMCPRuntime` | 原始 stdout、stderr、退出码、完整 CLI 与 MCP 内外帧 | 输出多头写入、非法截断、伪成功、泄露私有字段 |
| `check_guard_ssot` | `integration`、`TestGuardFacadeHandoff`、`TestGuardRPCHandoff`、`TestGuardConfirmationHandoff` | 策略、编排示例和真实宿主裁决对同一输入一致 | 主机、审批与运行器对同一权限各取默认值 |
| `check_model_policy` | `unit`、`TestModelPolicyContract`、`TestModelPolicyTurnResolution`、`TestModelTiersHandoff` | 固定策略版本、角色、请求、有效模型和档位 | 越权升级、无依据回退或实际路由与声明不符 |
| `check_review_ssot` | `unit`、`TestReviewPolicyContract`、`TestConductorReviewContract`、`TestReviewModesPort` | 路由、模板、信封和选定模式的输入证据 | 同一事实出现相互矛盾的审查策略或复用过期报告 |

## 如何把候选入口转为验收记录

1. **锁定版本。** 记录 Go 候选提交、全部父提交和树，原版 SHA、样本路径、构建环境、实测工具版本及命令。核实引用的测试入口确实出现在该树。未接入、已改名或无法复现时记明影响，不沿用旧结果。
2. **保存正反输入。** 每个失败窗口使用同一基线、同一故障时点和同一组身份。保留初始树、实际请求、已有租约和预期。原版对照只使用冻结公开回执，不能拿新版输出刷新期望。
3. **执行并分层保存。** 运行 `fast`、`unit`、`integration`、`system`、`race` 和合流复验。按本轮输出引用 `.git/bbx/unit-*/<转义包名>/{events.jsonl,unit.cover}`、`.git/bbx/integration-*/integration.jsonl`、`.git/bbx/system-*/system.jsonl`、`.git/bbx/race-*/race.jsonl`。通配符仅说明目录形式，登记时写确切路径。静态检查和合流另留 stdout、stderr、返回码及逐提交记录。
4. **给出可证伪的结论。** 成功例检查全部必要字段和副作用。拒绝例还要核对预期错误类别、发生位置和未改变的数据，不能凭任意非零码放行。记录执行人、独立评审者、结论和未执行原因。保留首次失败及修复提交，不覆盖原记录。
5. **独立核对真实交付。** 用同一任务 ID、提交 ID 串起真实生成与语义审查记录。单列模型、档位、等待、Token 和费用，未知值保留未知。原版 Observer 另附读取入口、状态、告警和前后文件比对。日常固定响应测试不得启动模型，也不得替代这两类验收。

一次边界验证可按下表留证。这些示例说明应保存哪些结果，不计入通过数。

| 原行为 | 进入条件与断言 | 应附证据 |
|---|---|---|
| `lease-kernel` 同请求重放 | 首次登记后令索引写失败，再次提交同参数。两次票据身份相同，实际主机只启动一次，原告警可查。 | 固定请求、两份回执、进程启动记录、日账本和重开后的租约状态 |
| `check_output_ssot` 收到失败帧 | 子进程退出非零，内层对象声称成功。外层须报告失败，保留本次请求 ID 与诊断。 | 进程退出码、内外原始帧、测试名和本轮系统事件 |
| `assembly-occ-delivery` 清理后复验 | 同一候选演练重复清理和重新查询。保留永久证据，不出现第二次合入或活跃资源误删。 | 清理前后引用、任务图、计费、审查档案及原版 Observer 本轮读数 |

## 原版文件定位索引

下表展开原版模式以避免漏掉混合场景。名称以 `assembly-` 开头的三个套件与 `dirty-rollback` 的文件在 `tests/assembly/test_<名>.py`，其余 Python 文件在 `tests/contracts/test_<名>.py`。独立读端在 `bbx-observer/tests/<名>.test.mjs`。同一文件中的保留语义按上表核对，未知项继续待证。

| 原套件 | 固定版本匹配的测试文件名 |
|---|---|
| `assembly-mcp-and-hooks` | `agy_meter_hooks`、`assembly_hooks_and_observer`、`assembly_mcp_snapshot`、`assembly_observer_ledger`、`bbx_mcp`、`codex_confirmation`、`codex_hook`、`codex_mode_install`、`observer_subproject`、`observer_subproject_failclosed`、`observer_subproject_output_ssot`、`observer_subproject_publications`、`observer_subproject_runtime` |
| `assembly-occ-delivery` | `assembly_batch_smoke`、`assembly_blocked_recovery`、`assembly_branch_delivery`、`assembly_branch_protection`、`assembly_branch_review`、`assembly_handoff`、`handoff_integrity_scenarios`、`lead`、`lease_host`、`occ_review_refresh`、`phase2_deputy_scenarios`、`runner_occ`、`wave1a_budget_ledger_scenarios`、`wave1a_occ_scenarios`、`wave1b_async_scenarios`、`wave1c_guard_scenarios`、`wave_a_plan_tree_review2` |
| `assembly-release-smoke` | `assembly_publish_from_git`、`assembly_release`、`assembly_release_cutover`、`runtime_ports`、`v10_assembly_smoke` |
| `cli-and-protocol` | `cli_contract`、`cli_contract_mcp`、`cli_contract_output_ssot`、`cli_mcp`、`fact_ledger`、`fact_ledger_index`、`mcp_schemas`、`path_rules`、`port_conformance`、`primitives`、`primitives_ssot`、`receipt_contract`、`runtime_env`、`vocab_protocol` |
| `codex-runner` | `codex_protocol_schema`、`codex_runner`、`codex_runner_admission`、`codex_runner_catalog`、`codex_runner_deadlines`、`codex_runner_lifecycle`、`codex_runner_pool`、`codex_runner_stops`、`codex_runner_streams`、`codex_runner_turns`、`model_policy` |
| `conductor-and-observer` | `agy_meter`、`agy_relay`、`conductor_and_observer` |
| `dirty-rollback` | `assembly_dirty_rollback`、`assembly_dirty_rollback_recovery`、`assembly_dirty_rollback_workspace` |
| `lease-kernel` | `job_host`、`lease_kernel`、`lease_kernel_authority`、`lease_kernel_group_recovery`、`lease_kernel_interrupts`、`lease_kernel_recovery`、`occ_leases` |
| `observer-node` | `app`、`diagnose`、`output_ssot`、`reader`、`reader_lifecycle`、`reader_publications`、`reader_shell_containment`、`reader_workspace_auth`、`server`、`slicer`、`slicer_host_containment`、`slicer_rollout_agy`、`timeline`、`tracer_dag`、`tracer_dag_correlation`、`tracer_dag_metering`、`tracer_dag_reviews_delegates` |
| `occ-core` | `batch_edits`、`occ_branch_binding`、`occ_branch_snapshot`、`occ_budget`、`occ_candidates`、`occ_context`、`occ_context_batch`、`occ_coordinator`、`occ_f3_workflow`、`occ_handoff`、`occ_journals`、`occ_parallel_rounds`、`occ_rebase_recast`、`occ_rebase_recast_recovery`、`occ_recovery`、`occ_reverify`、`occ_rounds`、`occ_stage_recovery`、`occ_verifier`、`occ_verify`、`worktree_control_contracts`、`worktree_occ` |
| `occ-gc` | `occ_gc`、`occ_gc_legacy` |
| `occ-plan-tree` | `occ_delivery_merge`、`occ_merge_cleanup`、`occ_plan_tree`、`occ_plan_tree_delegation`、`occ_plan_tree_delegation_recovery`、`occ_plan_tree_reviews` |
| `repo-fences` | `architecture_docs`、`cleanroom_fences`、`cleanroom_fences_boundaries`、`test_output_ssot`、`test_runner`、`test_suites` |
| `review-engine` | `occ_branch_reviews`、`occ_branch_reviews_refresh`、`review_engine`、`review_engine_modes` |
| `security-guard` | `codex_guard`、`relay_guard`、`security_guard`、`security_guard_boundaries`、`security_guard_branch_bbx`、`security_guard_branch_shell`、`security_guard_coordinator`、`security_guard_delegation`、`security_guard_delegation_gates`、`security_guard_rpc`、`security_guard_sandbox` |
