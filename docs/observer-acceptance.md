# 用原版 Observer 验收 Go 运行时

这项验收回答两个问题。原版读端能否直接读取 Go 写出的事实，能否把它们归到本轮的分支、任务和提交。只有第二项也通过，才能签收端到端兼容。

原版固定在 `34b70c13aa33e8052f001f2d97695b91aea87f88`。仅使用独立的 `bbx-observer/bin/bbx-observer` 公开入口，保留原版和本机用户数据只读。日常系统测试保持离线。原版缺失、版本不符、场景为空或记录未归属时，该项验收保持未通过。

## 本轮初验

在 macOS Apple Silicon、Go 1.27.5、Node 26.15.1 上，用真实 Git 临时仓和独立的 HOME、配置目录、日志目录，调用 `assembly/ledger.New` 和 `AppendEvents`。输入为合成的事件，重开账本后核对返回的事件 ID、总数和异常数。原版直接读取生产账本写入的日 JSONL，期间没有启动模型。

| 输入 | 原版公开结果 | 判断 |
|---|---|---|
| 独立空仓 | 指定仓库的 `--verify` 退出 1，返回 `EMPTY_BASELINE` | 正确拒绝空输入 |
| 预检和一次工具回调 | 显式查询与自动发现均退出 0。两条事件全部归属，其中一次 hook、一次 OCC 操作。连接率 1，幂等，无损坏、孤儿或环 | 仅账本读取通过 |
| 预检和缺少任务归属的失败回合 | 两次均退出 0，但只归属 1/2，连接率 0.5，`TURN_OWNER_MISSING=1` | 验收程序退出 1 |
| 仅用两条已归属事件申请工作流验收 | 两次均缺少分支实例 | 验收程序退出 1，提示 `workflow lacks instances` |

初次完整 Git 克隆的两组非空场景各比较了 336 行文件摘要及元数据，前后一致。独立程序重跑时新建最小 Git 仓，空仓清单 32 项，两组非空清单各 36 项，逐项相同。清单长度随 Git 版本及仓库内容变化，仅比较同一场景的前后结果。

## 独立执行

使用同一份未修改的原版检出、Node、Go 和 Git。从 BBX-GO 的物理根目录执行，沿用[隔离构建环境](acceptance.md)。`OBSERVER` 指向原版可执行入口的绝对路径，`ACCEPTANCE_GO` 指向本次交接包内的临时 Go 验收程序 `observer-acceptance.go`。该程序不参与产品构建，不会从网络取得依赖或替你启动任务。先确认环境变量已经设置。

```text
: "${OBSERVER:?请提供原版 Observer 绝对路径}"
: "${ACCEPTANCE_GO:?请提供本轮验收程序的绝对路径}"
RUN=$(mktemp -d "$(pwd -P)/.git/bbx/observe.XXXXXXXX")
CGO_ENABLED=0 go build -o "$RUN/check" "$ACCEPTANCE_GO"
"$RUN/check" -mode demo -observer "$OBSERVER" -case "$RUN/examples" -out "$RUN/baseline"
"$RUN/check" -mode verify -observer "$OBSERVER" -case "$RUN/examples/hook" -out "$RUN/positive"
```

以下两个反例必须各自退出 1。核对原因与上表一致。命令本身无法执行、版本错误或参数错误不能作为反例通过的证据。

```text
"$RUN/check" -mode verify -observer "$OBSERVER" -case "$RUN/examples/missing-owner" -out "$RUN/unowned"
"$RUN/check" -mode workflow -observer "$OBSERVER" -case "$RUN/examples/hook" -out "$RUN/incomplete"
```

`demo` 在全新目录构造三组样本。`verify` 和 `workflow` 只读已经存在的本轮场景。每次指定全新的输出目录，输入与输出分离，两者均在本仓内。场景下的 `repo/` 是独立 Git 主检出，`home/` 是本次 HOME，`logs/` 是 BBX_LOG_DIR，`config/` 是 BBX_CONFIG_DIR。目录只能容纳本次试验的数据。原版可通过以下两条命令重新读取同一场景。运行前将 `SCENE` 设为该目录的绝对路径。

```text
: "${SCENE:?请提供专用场景目录}"
env -i PATH="$PATH" HOME="$SCENE/home" TMPDIR="$RUN" CODEX_HOME="$SCENE/home/.codex" BBX_LOG_DIR="$SCENE/logs" BBX_CONFIG_DIR="$SCENE/config" "$OBSERVER" --verify "$SCENE/repo"
env -i PATH="$PATH" HOME="$SCENE/home" TMPDIR="$RUN" CODEX_HOME="$SCENE/home/.codex" BBX_LOG_DIR="$SCENE/logs" BBX_CONFIG_DIR="$SCENE/config" "$OBSERVER" --verify
"$RUN/check" -mode workflow -observer "$OBSERVER" -case "$SCENE" -out "$RUN/workflow"
```

### 如何核对程序给出的证据

- `source.json` 记录原版版本、入口、Node 版本和场景路径。原版入口位于原仓 `bbx-observer/bin/`。原版的可见更改和非基线 HEAD 均阻止运行。
- `explicit.json`、`discovery.json` 保存未改写的原版标准输出，配套的 `*-process.json` 保存参数、状态和诊断。两种入口都必须恰好识别这一个仓，读数必须与 Go 账本一致。冷读、热读分别保留耗时。
- 按类别核对 `raw_counts`、`accounted_counts`、`orphan_counts` 和 `corrupt`。常规场景要求全部归属、零损坏、零孤儿、无环、幂等，核对混合执行节点、重复计量和未落地的推理节点。反例单独验收。
- `before.json` 与 `after.json` 比对同一场景的目录、权限、大小、修改时刻、文件 SHA-256 和符号链接目标，包含 Git 引用、索引和账本。运行时协调其他写入者停写。出现漂移时保留首份差异并停止签收。
- `verified.json` 仅表示该组预期读数已核对。工作流模式额外要求非空实例、运行、轮次、尝试、回合、审查、合入、钩子和成功与异常事实。它始终将 `workflow_signed_off` 设为 false。原版聚合输出不能证明具体任务 ID、告警和热池终态。

## 完整工作流的签收记录

用同一候选 Go 二进制和同一专用场景，由真实 CLI、MCP 和宿主钩子先后产生事实。登记候选提交及树、二进制摘要、命令、执行者、复核者和证据目录。原版面板通过 `"$OBSERVER" --port 0` 使用同一隔离环境启动，仅访问它打印的本机回环地址。查看结束后停止本次启动的观察进程。保留带时间和任务标识的公开读数，避免复制正文、路径密钥或无关会话。

| 本轮必须具备的事实 | 对照原版读端与 Go 执行回执 |
|---|---|
| 主仓、分支实例、计划和任务 | 分支、实例 ID、run ID、slice ID、轮次及尝试 ID 一一对应。热读和冷读不增加事件。另测不属于当前仓或会话的记录不可混入 |
| 开工、失败和恢复 | 逐条核对预检、启动、失败告警、停止、重放和恢复的时序与终态。保留失败退出码及缺证信号。重放不能重复创建任务或重复计费 |
| 验测、审查与真实合入 | 以公开回执核对审查对象、已验 SHA、实际主分支合入 SHA 和永久证据。归属完整且审查通过的任务才能计为成功。截断或证据不足的审查不能代替通过 |
| 热池与工作角色 | 用本轮 Go 池和原版只读状态对照 `bbx status --pool`，记录读写角色、占槽、当前回合、取消和排空终态。不得连接用户正在使用的池 |
| 授权的真实模型协作 | 真实生成、语义评审和任务结果由评审者核查，记录等待、模型、档位、Token 和费用。固定算法只核对协议、回执、计量及事件关联。两类证据按任务和提交关联，未取得的成本写未知 |
| 清理后的相同候选 | 清理过程单独记录。再次对同一脚本和二进制运行验收，核对可追溯历史、业务文件不变和活动资源已释放 |

尚未提交上述同一轮证据时，账本样本不能计作完整 Go 运行时兼容。原版故障仅记录公开入口、输入、预期、实际与受阻项。不得修补原版、转换源数据或用旧记录补齐本轮缺口。
