# 运行时接口、观测与发布

- Domain: runtime-surface
- Owns: `boxes/fact_ledger/`, `assembly/bbx_cli.py`, `assembly/bbx_mcp.py`, `assembly/egress.py`, `assembly/build_release.py`, `assembly/_defaults.py`
- Contracts: `contracts/cli/cli_contract.py`, `contracts/cli/receipt_contract.py`, `contracts/ports/ledger_contract.py`

## 1. 边界与职责

- [cli_contract.py](../../contracts/cli/cli_contract.py) 定义语法、参数约束和工具 Schema。`bbx_cli.py` 分派命令，`bbx_mcp.py` 转换 Stdio 协议，不持有作业或租约。
- `egress.py` 独占四层的 stdout，五个端口分别写 CLI 回执、MCP 帧、钩子 JSON、用户文件和诊断。总装接管参数解析器输出，`review --out` 经注入回调原子写出。
- `fact_ledger` 管事件追加、残行恢复、会话指针与脱敏统计，不持 OCC 锁。`status` 不发现其他仓库或读取会话轨迹。
- `_defaults.py` 汇集配置和超时，宿主目录取自 `runtime_env`。`build_release.py` 构建并验证只读快照，切流归[发布脚本](../../scripts/publish-release.sh)。

## 2. 核心流与接缝

### 命令与回执

1. 除 `lead`、`recast`、`gc` 外，[CLI 子命令](../../README.md) 均投影为 MCP 工具。桥调用前核对 `CLI_CONTRACT_VERSION`，未知或不匹配时拒绝调用，重连刷新 Schema。未指定 `BBX_RUNTIME_BIN` 的安装版桥在无调用和待发响应时，按帧边界热切到同契约且支持接续的桥，保留协议。回滚目标不支持接续时原桥继续转发。
2. MCP 时限取单回合与工兵首轮加全部续读的较大值，每轮含起池、目录查询与分离，另加验测和通信余量。重连后新 `timeoutSeconds` 生效。
3. 仅 `egress.py` 调用 [receipt_contract.py](../../contracts/cli/receipt_contract.py) 的 `encode_cli_receipt`，显式传 `command`。编码器导入时不加载策略。CLI 返回完整严格 JSON，MCP 按 `RECEIPT_SPECS` 的 observe、control、delivery、turn、error 五族单遍选取同名字段。失败时合并错误信封和命令诊断。
4. `MCP_OUTPUT_LIMIT_BYTES` 限制含换行的内层 UTF-8 帧。超限时编码器标记 `truncated`，证据不足标记 `evidence_incomplete`。已提交操作可保留 `ok=true`。桥透传合法且退出状态一致的帧，整包拒绝超限帧，禁截断 JSON。
5. 仅 `bbx_job_host` IPC 用 `compact_submit_result` 与 `restore_submit_result` 无损压缩、还原并校验票据身份。MCP 提交票据仅供登记对账，不用于重建 `binding`。
6. `bbx_status` 默认查活跃分支，`branch` 点查。无活跃实例时直接返回空 `branches`，否则只扫一次热批次。CLI 或 `history=true` 读取历史。`staged_slices` 计已暂存片，`ready_slices` 去重计已暂存或已吸纳的计划片。
7. 仅无锁宿主子代理可用 `bbx_consult`。成功返回 `out`，失败有正文时返回 `partial_out`。超过 `CONSULT_INLINE_TEXT_BYTES` 时 `raw_text` 留首尾并置 `raw_text_truncated=true`。

### 事实与观测

- 总装用 `FactLedgerPort.append_event` 传 `FactEventInput` 并取事件 ID。`Stop` 锁外解析计量，`append_events` 单锁按日批写。指针留在本地，委派事件不存写范围或锁头。
- 本机独立启动 `bbx-observer/`，仅在 `127.0.0.1` 接受 GET，通过 SSE 推送。只用 Node.js 内置模块，禁子进程、模型调用和回写。
- [读取器](../../bbx-observer/reader.mjs) 从事件发现仓库，结合 `.git/bbx/` 记录重建时间轴。热池 Unix Socket 仅查 `status`。工兵按角色占写槽，`readonly` 与历史 `worktree` 均不计只读探路。
- 详情核验仓库归属后限长读轨迹或报告，拒绝软链和越界路径。未绑定会话时禁借旧轨迹。证据不全的截断 `ISSUES_FOUND` 可归属审查步骤，禁计为通过。

## 3. 状态与不变式

- 追加前恢复残行。`idempotency_key` 命中返回原 ID，否则无显式键的非委派事件按 `preflight_event_id` 去重。`.keys-v2` 分存键和引用，引用取最早回执，查存在性可倒序短路。无键无引用不刷索引。观测端只统计损坏记录。
- 从指定 Git 提交构建 `bbx-runtime` 与 `bbx-conductor`，默认要求洁净 `main`。唯一切流指针为 `~/.gemini-codex-runs/releases/current`，独立前端不参与。
- 发布与回滚核验只读权限、包完整性、六个运行盒及目标三策略。[回滚](../rollback.md)仅准入 `STABLE_RELEASES`，缺盘从本地 Git 导出。保留 `current + prev + STABLE_RELEASES`。
- 先排空旧版 OCC 写操作，再持启动锁排空旧池并原子切流。排空失败则停止。释放锁后冒烟，切流或冒烟失败尝试恢复原链接。旧版写入者发现切流则报 `STALE_SNAPSHOT`。

## 4. 策略与门禁归因

- `check_repo_layout.py` 按 `repo-layout.json` 查布局，`check_docs_and_notes.py` 按 `doc-budgets.json` 查篇幅，`check_architecture_docs.py` 查路由和归属。
- `check_output_ssot.py` 查输出归属、编码调用与投影，`check_mcp_schemas.py` 查工具 Schema，`check_hardcoding_ssot.py` 查协议和诊断。见[契约测试](../../tests/suites.json#cli-and-protocol)与[发布冒烟](../../tests/suites.json#assembly-release-smoke)。
- `node --test bbx-observer/tests/*.test.mjs` 验只读访问、时间轴与告警。`make check` 的[跨语言验收](../../tests/suites.json#assembly-mcp-and-hooks)由 Node.js 核对 Python 临时事实和模拟热池。
