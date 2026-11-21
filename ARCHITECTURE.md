# ARCHITECTURE — BBX (`codex-blackbox` V8.0) 全局黑盒总图

> 第一读者是人；仅描述国家地图级模块职责、上下游流向与全局红线，不记录行号级实现细节。

## 1. 全局数据流简图

```mermaid
flowchart LR
  Main["宿主主干 main<br/>（稳留只读，支持多窗口并行）"] -->|"child-create"| Child["独立子工作区 feat/slug<br/>（主控立骨架 / 微手术 / E2E 收口）"]
  Child -->|"worktree.sh create"| Squad["隔离孙克隆 wt-mod<br/>（Carbon 队长 + Sol 步进提交）"]
  Squad -->|"stage-agile 暂存 -> 收齐后 land-batch 原子重放"| Child
  Child ==>|"child-merge 纯快进（人工确认）"| Main
  Main -->|"publish-plugin-release.sh"| Snap["只读插件快照 (chmod a-w)"]
  Snap --> Panel["/bbx-panel + BBX Control 二态侧车"]
  Snap --> Hook["plugin_hook.py 守卫与遥测"]
  Squad --> Pool["bbx_codex_pool.py 常驻池"] --> GW["codex_net_gateway.py SG/AU 网关"]
  Hook --> Triage["triage_mailer.py 零外泄分诊报警"]
```

## 2. 黑盒职责边界表

| 黑盒模块 | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |
| `unified-security-guards` | 统一收拢于 `plugin/guards/` 的全仓安全围栏（路径与命令红线、平铺 Shell 防呆、Codex RPC 审批与 Git `Protected>Allowed`/2 MB/软链交付围栏） | 不承接出站网络代理选路、不堆叠对抗式假沙箱解析 | `钩子 / 审批 / 提交链 -> 确定性放行或拦截` |
| `bbx-global-schema` | 二态工作区状态（母仓暂停键归一化）、微卡片与 `dispatch/receipt` 强校验，并向 `plugin/guards/git_fence.py` 转发暂存与提交链围栏 | 不发外部网络请求、不维护旧裸库与双模切档 | `暂存区 / 提交链 / 信封 -> 确定性裁决` |
| `squad-isolation-runtime` | 三级分支管理、步进库对象级 APFS CoW 与锁内直连 `git fetch` 祖先校验、先审后收 `salvage-steps`、`stage-agile + land-batch` 同批原子重放与安全 `gc` | 严禁直推 `refs/heads/main`、不误删未合入克隆或引用 | `编队提交链 -> 3 秒看板 + 子分支 / 主干快进` |
| `codex-pool-probe` | 按需常驻 `app-server` 复用会话、无总墙钟上限 + 工具感知空闲检测与异常钩子（`worker-anomaly.json`），驱动 `worker / reviewer / plan-audit` | 不接管代理出站选路、不因静默单测误杀在途工具 | `派工 / 只读审查请求 -> 结构化回执或异常记录` |
| `bbx-squad-lead-agent` | `Carbon` 队长驱动 `Sol` 原子步进、审验与 `review_delta` 续跑，自治裁决 `exit 73/75/79` 信号，死结时升档 `Astra` | 严禁队长亲手代改业务源码、严禁越权调用 `child-merge` | `主控切片指令 -> 三字段回执 + board + 交付 SHA` |
| `lifecycle-telemetry-hook` | 正向认证根会话、全会话保护私有凭证，拦截子代理 `git push`、宿主提权破坏、`child-merge` 与发布器等人类专属命令并记录遥测 | `paused` 仅停采常规结果遥测，安全拦截持续生效 | `工具 / 会话事件 -> 放行或拒绝 + events/*.jsonl` |
| `bbx-control-panel` | 常驻 `BBX Control` 侧车与 `/bbx-panel`：提供 `active / paused` 二态启停、`scan` 巡检，优先解析 `ARCHITECTURE.md`（兜底 `openspec/atlas.md`） | 不改写宿主 `config.json`、不外泄密钥或完整本地路径 | `侧车 / 斜杠指令 -> workspace_state.json + 面板` |
| `codex-net-gateway` | 双回环口同协议探测 `SG/AU` 地域围栏、代次锁防竞态与 `SOCKS5h` 域名隧道转发 | 不解密 TLS、不放行明文 HTTP 或裸 IP / Fake-IP | `Codex CLI / Desktop -> 合规 SG/AU 代理上游` |
| `desktop-proxy-switcher` | 母仓同源纳管、WAL + CAS 修订号事务切换、暂存编译重签安装桌面 `.app` | 不继承危险 `NO_PROXY`、不原位篡改签名包体 | `桌面交互 -> ~/.codex/.env + 网关选路策略` |
| `plugin-release-publisher` | 从母仓 `main` 导出 `chmod a-w` 只读快照、强验三份规则白名单、原子切换全局软链并轮换常驻池与网关 | 严禁从脏树或非 `main` 分支发布 | `母仓 refs/heads/main -> ~/.gemini/config/plugins/codex-blackbox` |
| `scheduled-triage-mailer` | 游标增量扫描异常事件、无新异常零 API / 零邮件、白名单脱敏分诊与 SMTP 报警，配合 `resolve_ticket.py` 销账 | 绝不外发报错原文与本地路径、不后台自动改码 | `events/*.jsonl -> inbox.jsonl + 报警通知` |

## 3. 全局架构红线

1. **三级分支铁律**：宿主主目录稳留 `main`；一切改码（含主控微手术与孙编队重放）统一在独立子工作区 `feat/*` 收口，唯独 `child-merge` 纯快进合回 `main` 必经人类确认。
2. **源头零膨胀围栏**：大文件（`> 2 MB`）、本地数据库与模型权重严禁入库；未获派工显式授权，子智能体禁改根目录门面文档或在根新建散乱文件，临时探针限于 `.task-tmp/`。
3. **双轨按需重装审查**：日常零自动双审；`/bbx-plan-max` 保留 Astra 单席手术刀审计划，代码级 `Astra × Carbon` 双席盲审必须经人类显式要求并二次确认范围与档位后在 `scratch/` 只读执行。
4. **只读快照与统一围栏隔离**：运行态插件一律指向 `chmod -R a-w` 固定版本快照；全仓运行期与 Git 交付安全围栏统一收口于 `plugin/guards/`，子代理钩子隔离私有密钥、`~/.codex` 敏感配置、BBX 配置与审计日志（放行 `~/.codex/worktrees`），隔离编码员由 OS Seatbelt 物理隔离于 `~/.codex` 之外。
5. **合规出站围栏**：所有 Codex 会话强制经本机双回环网关校验 `SG/AU` 出口与 WSS 握手可用性，地域漂移即刻掐断存量连接。
