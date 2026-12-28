# 运行时接口、观测与发布

- Domain: runtime-surface
- Owns: `boxes/fact_ledger/`, `assembly/bbx_cli.py`, `assembly/bbx_mcp.py`, `assembly/build_release.py`, `assembly/_defaults.py`
- Contracts: `contracts/cli/cli_contract.py`, `contracts/cli/receipt_contract.py`, `contracts/ports/ledger_contract.py`

## 1. 边界与职责

- [cli_contract.py](../../contracts/cli/cli_contract.py) 定义命令语法、参数约束与 MCP 投影，不执行命令。`bbx_cli.py` 分派到装配好的能力，`bbx_mcp.py` 只做 Stdio 协议转换，不持有作业或租约。
- `fact_ledger` 独占私有事件追加、残行恢复、会话指针和脱敏统计，不持 OCC 锁。`bbx status` 查询指定仓库的状态、热池、健康探测或近期统计，不发现其他仓库或读取会话轨迹。
- `_defaults.py` 汇集入口配置和超时，宿主目录取自 `runtime_env`。`build_release.py` 构建并验证只读快照，切流归[发布脚本](../../scripts/publish-release.sh)，总装不替盒做业务裁决。

## 2. 核心流与接缝

### 命令与回执

1. 除 `lead`、`recast`、`gc` 外，[CLI 子命令](../../README.md) 均投影为 MCP 工具。桥将工具参数转换为 CLI 参数和载荷，调用前比对目标快照的 `CLI_CONTRACT_VERSION`。版本未知或不匹配时拒绝调用，重连刷新 Schema。已安装的 `bbx-mcp` 未指定 `BBX_RUNTIME_BIN` 时，在无在途调用和待发响应的帧边界热切到同契约且支持接续的当前桥，保留协商协议。回滚到不支持接续的快照时原桥继续转发。MCP 时限取单回合与工兵首轮加全部续读的较大值，每轮含起池、目录查询与分离，另加验测和通信余量。宿主重连后才采用快照中 mcp_config.json 的新 `timeoutSeconds`。
2. CLI 输出完整严格 JSON。MCP 生产者按 [receipt_contract.py](../../contracts/cli/receipt_contract.py) 的 `MCP_OUTPUT_LIMIT_BYTES` 控制整个 UTF-8 帧，含换行。提交票据共享字段由 `SubmitResult`、`LeaseTicket` 与 `TicketBinding` 推导，消费端还原并校验身份，禁止手抄投影字段。
3. 裁决、票据或完整 `request_id` 等证据装不下时，生产者返回 `ok=False`、`evidence_incomplete=True`。桥整包拒绝超限帧，禁止截断已编码的 JSON 或把预览当完整证据。
4. 仅无锁宿主子代理可用 `bbx_consult` 发起只读咨询。完整结果原子归档，成功返回 `out`，失败有正文时返回 `partial_out`。超过 `CONSULT_INLINE_TEXT_BYTES` 时 `raw_text` 保留首尾并置 `raw_text_truncated=true`。
5. 批次摘要的 `staged_slices` 只统计已暂存切片，`ready_slices` 对计划内已暂存或已有吸纳回执的切片去重计数。`local_verify` 与 `join_verify` 分别投影切片和合流验测。

### 事实与观测

- 总装经 `FactLedgerPort.append_event` 交接 `FactEventInput`，取回不透明事件 ID。`Stop` 锁外解析计量事件，再用 `append_events` 单锁按日批写。私有事件按日追加，工作区、会话与诊断指针留在本地。委派事件连本地记录也不保留写范围或锁头。
- 本机用户独立启动顶层 `bbx-observer/`。服务仅在 `127.0.0.1` 接受 GET 请求，通过 SSE 推送状态。它只用 Node.js 内置模块，不启动子进程、不调用模型、不写回数据。
- [读取器](../../bbx-observer/reader.mjs) 从按日追加的事件发现仓库，结合各仓 `.git/bbx/` 的实例、委派、批次与合流记录重建时间轴，通过热池 Unix Socket 仅请求 `status`。工兵按角色占写槽，详情单列沙箱。工兵投影接受 `readonly` 和历史 `worktree`，两者均不计入只读探路。
- 详情请求按记录标识校验仓库归属后才按需读取有限长度的轨迹或审查报告。拒绝符号链接和越界路径。当前回合未绑定会话时保持空值，禁止借用旧回合轨迹。

## 3. 状态与不变式

- 追加前恢复末尾残行。显式 `idempotency_key` 命中时返回已有事件 ID，无显式键的非委派事件按 `preflight_event_id` 去重。`.keys-v2` 分存显式键与事件引用，引用按时间正序取最早回执，存在性查询可倒序短路。普通无键无引用事件不刷索引。观测读取统计损坏的完整记录，不回写修复。
- 发布从指定 Git 提交构建 `bbx-runtime` 与 `bbx-conductor` 两件套快照，未指定提交时要求洁净 `main`。`~/.gemini-codex-runs/releases/current` 是唯一切流指针。独立前端不参与切流。
- 发布与回滚均核验快照只读权限、包完整性、六个运行盒及目标快照的三策略契约。[回滚](../rollback.md)仅准入 `STABLE_RELEASES`，缺盘从本地 Git 导出。快照保留 `current + prev + STABLE_RELEASES`。
- 先排空旧版 OCC 写操作，再持启动锁排空旧池并原子替换指针。排空失败则停止切流。释放启动锁后再跑冒烟，切流或冒烟失败时尝试恢复原链接。旧快照的 OCC 写入者若发现指针已切换则报 `STALE_SNAPSHOT`。

## 4. 策略与门禁归因

- `repo-layout.json` 为布局允许清单，`check_repo_layout.py` 报告越界路径。`doc-budgets.json` 按文件给出行数与词数上限，`check_docs_and_notes.py` 报告超限计数。`check_architecture_docs.py` 校验架构路由和模块归属。
- `check_mcp_schemas.py` 核对工具 Schema，`check_hardcoding_ssot.py` 检查协议与观测诊断。契约测试见 [命令](../../tests/contracts/test_cli_contract.py)、[回执](../../tests/contracts/test_receipt_contract.py)、[账本](../../tests/contracts/test_fact_ledger.py)。快照验收见 [发布冒烟](../../tests/assembly/test_assembly_release.py)。
- `node --test bbx-observer/tests/*.test.mjs` 验证只读访问、时间轴与告警。`make check` 中的 `tests.assembly.test_observer_subproject` 用 Python 写入临时事实并模拟热池，再由 Node.js 读取并核对字段。
