# Black-Box Atlas — 全局黑盒职责活地图（防长尾遗忘索引 · V7.2）

> **维护铁律**：每次立项切分新模块或合流新阶段时同步更新本表；每次向用户发起设计确认前，从本表提取一句话定位头置于**聊天框正文**首行（勿塞入 `ask_question` 问题框）。

## 1. 母仓平台全局数据流简图（`codex-blackbox` V7.2）

```mermaid
flowchart LR
    B0["母仓基线 B0 (plugin/)"] --> Pub["publish-plugin-release.sh\n只读快照导出 & 网关串行交接"]
    B0 --> SwInstall["install-desktop-switcher.sh\n同源构建重签安装桌面切换器"]
    Pub --> Panel["/bbx-panel + BBX Control\n双模(agile/strict)正交开关 & 候选放行"]
    Pub --> Hook["plugin_hook.py\n正向主控认证 Fail-Closed 锁 & Sol/Astra 遥测"]
    Pub --> Chief["Chief Architect\n正交模块默认以 --goal 齐发"]
    Chief --> Squad["agents/bbx-squad-lead.md\n多支 Carbon+Sol 并行编队 & 强类型信封"]
    Pub --> Runtime["plugin/runtime/\n--no-local 隔离克隆 + 步进库单OID导入 + 线性合流"]
    Pub --> GW["codex_net_gateway.py\n双回环口 SG/AU 选路网关"]
    Squad --> Runtime
    Runtime --> Board["3 秒追踪看板 + 交付 SHA"]
    Board --> Chief
    Runtime --> Pool["bbx_codex_pool.py\n按需常驻 app-server 与工作树会话路由"]
    Pool --> GW
    Pool --> Probe["events/*.jsonl\ncodex-bridge.sh probe --stats"]
    SwInstall --> GW
    Hook --> Triage["triage_mailer.py (Role A)\n零原文外发分诊 & SMTP 报警"]
    Triage -.-> Surgeon["/bbx-doctor + resolve_ticket.py (Role B)\n会话内主刀排障销账"]
```

## 2. 黑盒职责边界登记表

| 模块 ID (`Module ID`) | 状态 | 一句话只管什么（Core Responsibility） | 明确不管什么（Non-Goals / 防越界） | 上游输入 -> 下游输出 |
| :--- | :---: | :--- | :--- | :--- |
| `bbx-global-schema` | `🟢 V7.0` | 正交工作区状态（新仓默认 `agile`、存量保 `strict`）、双向切档主干对齐、`Protected>Allowed` 逐提交父子树审计、三行微卡片与 `dispatch/receipt` 强类型校验 | 不执行外部网络请求、不信任提交者自填 `Reviewed-By` 文本替代宿主评审票 | `任务单 / Git 提交 / 派工回执 -> 确定性校验裁决` |
| `squad-isolation-runtime` | `🟢 V7.2` | `--no-local` 隔离克隆、Seatbelt 兼容 `.task-tmp/step-repo.git` 步进提交、隔离区 `index-pack/fsck` 固定 OID 导入、`land-agile` 无重叠自动线性重放与 `strict` 线性合流 | 不直接以宿主权限解释 Worker 可写 Git 配置、不在脏检出主干强推覆盖 | `编队提交链 -> 3 秒看板 + 线性主干 / 固定模块 SHA` |
| `codex-pool-probe` | `🟢 V7.2` | 一个按需常驻 app-server，经私有 Unix 套接字复用文字会话，记录审批、压缩和输出字节数，两个只读评审角色默认 `medium` | 智能网关继续负责出站选路 | `worker / reviewer / plan-audit → 最终回执 + 本地探针样本` |
| `bbx-squad-lead-agent` | `🟢 V7.2` | `Carbon` 队长用 `dispatch.json` 驱动 `Sol` 原子步进、整包审一次、按错留测与同会话 `review_delta` 续跑，确认编码死结时用 `Astra` 救援 | 严禁亲手代改业务源码、严禁编写凑数废话测试、严禁调用人工放行票入口 | `主控薄任务指令 -> 三字段回执 + board + 交付 SHA` |
| `lifecycle-telemetry-hook` | `🟢 V7.1` | 正向认证用户根会话（未知/失锁子代理 Fail-Closed 禁写）、三角色最小权限锁、审批与压缩升级事件、`probe --stats` 统一窗口 | 不发起任何网络请求、工作区 `paused` 时停采但永不放松子代理与未知会话锁 | `宿主工具/会话事件 -> 拦截裁决 + 本地 events/*.jsonl` |
| `bbx-control-panel` | `🟢 V7.0` | 右上角常驻 `BBX Control` 侧车与 `/bbx-panel`：支持 `agile/strict` 双向切档、`pause/resume` 正交启停、严格档候选单点批准与 3 命令精简视图 | 不触碰宿主 `config.json`、不外泄 `triage.env` 密钥或完整本地路径 | `侧车 / /bbx-panel -> workspace_state.json + 实时面板` |
| `codex-net-gateway` | `🟢 已封板` | 双回环口同协议探测 `SG/AU` 围栏、代次锁防竞态与 `SOCKS5h` 域名隧道转发 | 不解密 TLS、不放行明文普通 HTTP 或裸 IP/Fake-IP | `Codex CLI/Desktop 连接 -> 合规 SG/AU 代理上游` |
| `desktop-proxy-switcher` | `🟢 已封板` | 母仓同源纳管、WAL 预写日志 + CAS 修订号事务切换、暂存编译重签安装桌面 `.app` | 不继承危险 `NO_PROXY`、不原位篡改破坏 `.app` 签名资源 | `用户桌面交互 + C_SHA -> ~/.codex/.env + 网关策略` |
| `plugin-release-publisher` | `🟢 V7.1` | 从已提交 `B0` 导出 `chmod a-w` 只读插件快照（含 `runtime/`、`schemas/`、`agents/`）、校验两份全局规则、原子切换软链、轮换常驻池并串行交接网关服务 | 不允许发布未提交脏文件、不修改宿主 `config.json` | `母仓 refs/heads/main -> ~/.gemini/config/plugins/codex-blackbox` |
| `scheduled-triage-mailer` | `🟢 已封板` | 完整行游标增量扫描、无异常 Diff 零 API/零邮件、严格元数据白名单 TLS 分诊与防重发报警 | 绝不外发报错原文与本地路径、不修改任何仓库代码 | `events/*.jsonl -> inbox.jsonl (OPEN) + 报警邮件` |
| `interactive-log-surgeon` | `🟢 已封板` | `/bbx-doctor` 凭 `event_id` 反查本地原始现场、修复母仓跑通自检并追加 `RESOLVE` | 不在后台无人值守自动改码、不直接篡改只读快照目录 | `/bbx-doctor + inbox.jsonl -> 新 B0 快照 + RESOLVE` |

## 3. 主控编队与验收

- **正交默认齐发**。可拆出 ≥ 2 个无重叠 `Allowed Scope` 时，同一回合批量 `worktree.sh create ... --goal "<一句话总目标>"` 并并发唤起 `bbx-squad-lead`。共享入口胶水先打薄桩或收尾合入。敏捷档 `land-agile` 将无重叠提交自动线性重放到 `main`。
- 队长回传 `{status, evidence, assumptions}` + 脚本合成的 3 秒追踪看板 `board`（🎯 发信冻结、📦 Git 真值、⚠️ 中文暗礁）+ 交付 SHA。敏捷档为 `LANDED_AGILE=<sha>`，严格档为 `PINNED_OID=<sha>`。未取得 SHA 时仅回三字段与可用看板。
  - `completed` 的 `evidence` 留空 `""` 或用 ≤ 80 字符补充看板外的关键实测。`failed`、`input-required`、`rejected` 用 ≤ 200 字符写清中文根因，省略原始堆栈。
  - `assumptions` 优先 `[]`，每条 ≤ 60 字符。3 准写为未定接口的默认约定、实际方案取舍、未覆盖的外部环境前提。3 禁写为复述 Git 改动、空泛免责、把已知缺陷写成假设。
- Sol 两轮修补未过或 `exit 79` 且压缩额度用尽时执行 `worktree.sh recast`。需求歧义或切片过大则提纯派工后继续用 Sol。仅在确认高耦合并发或复杂算法死结时，精准点射 Astra 做编码救援。

## 4. Astra 评审与常驻池操作

- 只读 `reviewer` 和 `plan-audit` 默认 `--effort medium` 单发点射，禁止自动多轮追 `PASS`。`/bbx-plan-max` 与 `/plan` 的 Astra 核验按用户显式要求触发。重度跨系统架构演进可显式用 `--effort high` 或 `--effort max`。
- Astra 按物理与协议可行性、未来演进弹性、反臃肿正则三维审查。主控直接修正 `feasibility_gaps`，涉及编码时按范围派编队。`horizon_tradeoffs` 附「未来收益 vs 当下代价」交用户拍板。调用方显式指定输出 Schema 时按该结构出票。

- `plugin/runtime/codex-bridge.sh probe` 核验 CLI 和网关，显示常驻池状态。`probe --stats` 先核验 CLI 和网关，再以 JSON 返回池状态及最近 20 条计量样本。
- `plugin/runtime/bbx_codex_pool.py status|stop|restart` 管理本机池。首个派工按需启动，默认空闲 30 分钟退出。发布时停止接纳新请求，已有轮次结束后退出。
- 工作线程使用 `bbx_isolated` 权限配置，评审和计划审计使用 `bbx_readonly`。两个角色都使用隔离的 Codex 目录和文字模型目录。评审可传 `--effort low|medium|high|xhigh|max`。
- 审批控制文件 `approval_policy.json` 位于宿主配置目录，可用 `deny_roots` 增加拒绝路径，用 `read_only_roots` 增加只读工具的缓存路径。无法判定的审批在轮次终止后退出 73，待审信息落到工作树的 `.task-tmp/pending-approval.json`。
- 队长可以在轮次终止后直接写入 `.task-tmp/captain-approval-decision.json`，也可使用 `bbx_ctl.py pool-decision --workspace <wt> --session-id <id> --request-id <id> --command-sha256 <sha256> <approve|deny>`。恢复时将请求 ID 和命令摘要与宿主账本核对，匹配的裁决只消费一次。
- Sol 第二次上下文压缩中断轮次并退出 79。使用 `resume-worker sol` 恢复时增加一次压缩额度，Astra 无压缩次数上限。
