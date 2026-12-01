# ARCHITECTURE — BBX (`codex-blackbox` V9.0) 全局黑盒总图

> 第一读者是人；仅描述国家地图级模块职责、上下游流向与全局红线，不记录行号级实现细节。

## 1. 全局数据流简图

```mermaid
flowchart LR
  Main["宿主主干 main<br/>（常规小改原地直改；编队时稳留只读）"] -->|"按需 child-create / 直接 batch-init"| Child["独立子工作区 feat/slug<br/>（编队交付收口 / 按需零切片避让）"]
  Child -->|"bbx.py batch-init (1次 ask 冻结 spec)"| Squad["隔离孙克隆 wt-slice<br/>（bbx.py run --auto-stage 乐观直发 / 异常按需唤队长）"]
  Squad -->|"git_fence + sandbox-exec 验测 -> land-batch 原子重放"| Child
  Child ==>|"bbx.py merge-main 纯快进（人工确认）"| Main
  Main -->|"publish-plugin-release.sh"| Snap["只读插件快照 (chmod a-w)"]
  Snap --> Panel["/bbx-panel + BBX Control 二态侧车"]
  Snap --> Hook["plugin_hook.py 守卫与遥测"]
  Squad --> Adapter["bbx_adapters.py 薄工兵适配器 (本机 TCP 预检)"] --> Pool["bbx_codex_pool.py 常驻池"] --> Clash["Clash Verge BBX 组 (127.0.0.1:18795 -> 悉尼固定出口)"]
  Hook --> Triage["triage_mailer.py 零外泄分诊报警"]
```

## 2. 黑盒职责边界表

| 黑盒模块 | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |
| `unified-security-guards` | 统一收拢于 `plugin/guards/` 的全仓安全围栏与 `defaults.py` 扁平默认参数表（工作区默认开关/模型档位/本机代理端口与阈值 SSOT、路径与命令红线、实路径防混淆代理人校验、Codex RPC 审批与 Git `Protected>Allowed`/软链/Commit Trailer 交付围栏）。本地提交钩子与宿主落地审计默认拦截 `> 2 MB` 的 Git blob 和受限数据库、模型权重及资产后缀，共用经显式批准的 `scope.allow_large_assets` 路径豁免 | 不承接出站网络代理选路、不堆叠对抗式假沙箱解析 | `钩子 / 审批 / 提交链 -> 确定性放行或拦截 + 共享默认契约` |
| `bbx-global-schema` | `bbx_schema.py` 负责二态工作区状态（母仓暂停键归一化）、原子 JSON 写入、微卡片与 `BBX-Run/Slice/Round` Trailer 钩子入口，并向 `plugin/guards/git_fence.py` 转发暂存围栏；`bbx_ledger.py` 管理追加式账本；`bbx_hygiene_cursor.py` 在公共 Git 目录维护主干减法游标与离线报告路径 | 不发外部网络请求、不维护旧版 `v1` 双向信封自证校验 | `暂存区 / 提交信息 / 工作区状态 / 主干游标 -> 确定性裁决` |
| `bbx-core-runtime` | 纯 Python 控制面（`bbx.py` 薄路由入口、`bbx_errors.py` 统一异常、`bbx_rounds.py` 切片执行与恢复、`bbx_delivery.py` 批次合流与主干快进、`bbx_review.py` 只读与隔离审查、`bbx_git.py` 克隆重放/`bbx-step-git.sh`/一次性 CoW 审查副本与 `sandbox-exec` 验测、`bbx_retries.py` 重跑归因、`plugin/runtime/hooks/` 提交钩子、`bbx_adapters.py` 与 `CODE_REVIEW_PROMPT.md`）；`bbx_atlas.py`、`atlas_rows.py` 和 `atlas_interfaces.py` 生成 Atlas | 严禁直推 `refs/heads/main`、不在内核耦合业务仓文档门禁 | `切片规约 -> 单行 JSON / 看板 / 不可变账本 / 重跑归因 / 隔离审查与主干快进` |
| `codex-pool-probe` | 按需常驻 `app-server` 复用会话、工具感知空闲看门狗与盒内验证子代理审批继承，支持 `sol / astra / reviewer / plan-audit` 及自由 `--model` 选模（`bbx_codex_pool.py`、`bbx_pool_rpc.py`、`bbx_pool_turn.py`、`bbx_pool_policy.py`、`bbx_pool_home.py`、`bbx_pool_bridge.py`、`bbx_exec_supervisor.py`） | 不接管代理出站选路、不因静默单测误杀在途工具 | `适配器回合请求 -> 结构化回执/审查正文与本轮模型指标` |
| `bbx-squad-lead-agent` | `plugin/agents/bbx-squad-lead.md` 声明按需上场的磁盘现场接盘与陌生模块探路专家，接管 `SPEC_INCOMPLETE`、中断、越界与验测失败切片并完成续跑、重铸或 `stage` | 常规齐单切片零介入、严禁亲手代改业务源码、严禁越权改 `verify_cmd` 或调用 `merge-main` | `失败/陌生切片现场 -> 修复交付 + staged_oid` |
| `lifecycle-telemetry-hook` | `plugin_hook.py`、`bbx_hook_events.py` 与 `telemetry_store.py` 认证根会话与子代理锁、执行 Autopilot 首尾人工确认、记录遥测并按 V9 预检事件 ID 避免重复上报 | 暂停时停止常规遥测，凭据与宿主机权限检查持续生效 | `会话 / 工具事件 -> 放行或拦截 + events/*.jsonl` |
| `bbx-control-panel` | 常驻 `BBX Control` 侧车，`/bbx-panel` 打开面板并暂停或恢复项目，`/bbx-auto` 切换 Autopilot，`/bbx-map` 刷新拓扑与公开接口地图 | 不改写宿主 `~/.gemini/config/config.json`，不外泄完整本地路径 | `侧车 / 斜杠指令 -> workspace_state.json + 拓扑接口视图` |
| `plugin-release-publisher` | 从母仓 `main` 导出 `chmod a-w` 只读快照、强验三份规则白名单、切前排空旧池、原子切换全局软链、全链路失败回滚并支持 `--rollback <sha>` | 严禁从 `plugin/` 脏树或非 `main` 分支发布 | `母仓 refs/heads/main -> ~/.gemini/config/plugins/codex-blackbox` |
| `scheduled-triage-mailer` | 后台 `launchd` 定时游标增量扫描异常事件、无新异常且无待重试通知零 API / 零邮件、白名单脱敏分诊与 SMTP 报警，配合 `resolve_ticket.py` 销账 | 绝不外发报错原文与本地路径、不后台自动改码 | `events/*.jsonl -> inbox.jsonl + 报警通知` |
| `capture-compliance-auditor` | 基于 `scripts/bbx_capture/` 与 `bbx-capture-audit.py` 执行离线全流程排练与真实抓包合规审计，仅覆盖 mock 测不到、出事代价大的协议与安全红线（代理闭锁、OS 沙箱、凭据脱敏、只读发布） | 不介入日常线上热路径、不修改生产配置、不把普通业务逻辑细节塞进抓包审计规则 | `排练或抓包会话 -> 结构化合规审计报告` |
| `repo-hygiene-gates` | 提供新仓一键初始化脚手架 `plugin/scripts/init_repo_hygiene.py`（内置 `plugin/scripts/hygiene_checks/` 标准门禁模板含目录布局门禁 `check_repo_layout.py`）、CLI 参考表生成器 `scripts/gen_cli_reference.py`、仓库自有布局/文档与单向棘轮守卫 `scripts/checks/`（`ratchet.py`、`check_repo_layout.py`、`check_docs_and_notes.py`、`plugin_sources.py`、`check_no_test_backdoors.py`、`check_guard_ssot.py` 及 `repo-layout.json`）以及独立每日 22:00 离线减法巡检 `scripts/simplification_patrol.py`（配合 `patrol_evidence.py`、`patrol_javascript.py`、`patrol_python.py`） | 不侵入 `bbx.py` 运行时协议、不在后台自动改码或提交 | `仓库文件树与主干快照 -> 确定性门禁裁决与离线减法报告` |

## 3. 全局架构红线

1. **正交隔离与编队三级分支铁律**：BBX 底座默认常驻，文档（含 `/bbx-map`）、配置、规则与主控单线常规小需求在当前工作区原地直改、不建子工作区；仅当派 Codex 隔离编队（无须预提交骨架时可直调 `batch-init` 自动建/复用子工作区）或主控按需单独用零切片子工作区避让并窗冲突时，进入「主 → 子（`feat/*`）→ 孙（`wt-*`）」三级分支隔离，且 `bbx.py merge-main` 纯快进合回 `main` 必经人类确认（即使开启 `/bbx-auto` 亦不可绕过）。
2. **源头零膨胀围栏**。本地提交钩子和宿主落地审计默认拦截 `> 2 MB`（2,097,152 字节）的 Git blob。数据库、模型权重及资产的受限后缀（`.sqlite`、`.sqlite3`、`.db`、`.pt`、`.pth`、`.onnx`、`.safetensors`、`.ckpt`、`.gguf`、`.h5`、`.parquet`、`.mp4`、`.mov`、`.zip`）按不区分大小写匹配，任意大小均受限。经显式批准写入 `scope.allow_large_assets` 的路径模式可在两端豁免大小和后缀检查，仍受允许范围与保护契约约束。根目录门面文档改动及根目录新建文件须经派工显式授权，临时探针限于 `.task-tmp/`。
3. **双轨按需审查与模型解绑**：日常零自动双审；`/bbx-plan-max` 保持 `bbx_readonly` 原地只读审计划，`bbx.py review --mode reviewer` 默认在系统临时目录一次性 APFS CoW 副本（`bbx_isolated`）中可执行验测并支持 `--model` 自由选模、审毕销毁副本零污染原仓；`Astra × Carbon` 双席盲审须经人类显式要求并二次确认范围与档位后在会话工件 `<artifact>/scratch/` 执行。
4. **只读快照与统一围栏隔离**：运行态插件一律指向 `chmod -R a-w` 固定版本快照；全仓运行期与 Git 交付安全围栏统一收口于 `plugin/guards/`；隔离编码员、CoW 代码审查与宿主 `verify_cmd` 验测均由 OS Seatbelt 物理隔离于凭据与 BBX 内部目录之外，只读计划核验复用内核 `bbx_readonly` 沙箱。
5. **合规出站与代理环境隔离**：所有 BBX Codex 会话强制经本机回环代理端口 TCP 闭锁预检，在隔离 `CODEX_HOME` 内锁定 8 键回环代理与 `NO_PROXY` 且以代理配置摘要阻断活跃池跨口串路，出站流量统一交由 Clash Verge 经机场前置跳板与悉尼独立 IPv4 固定出口中转发信。
