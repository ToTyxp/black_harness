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

### 正式钩子进程到原版读端

组装预览的 `bbx-runtime-hook` 通过 `--event PostToolUse` 接收了三次固定输入。第一次成功，第二次为退出码 19 的截断失败，第三次重放同一失败。三次进程均退出 0，标准输出和诊断为空。业务失败码保留在账本里，原成功回执为 `probe`，失败的独立键为 `post_error_probe`。

日 JSONL 只有两条，重放没有改写记录。原版显式查询和自动发现均识别两条工具回调，归属率 1，零损坏、零孤儿，前后 36 项清单一致。这项结果来自冻结预览树 `7ede110fd1554098bc1282871a0b00d443498265` 加本轮钩子，不等于最终候选已签收。输入使用固定回执，没有发起评审任务或调用模型。

[离线系统用例](../tests/system/bbx_observer_test.go) 可在日常构建中独立验证生产者。它启动 Go 钩子并检查输出、事件身份、时间戳、仓库归属和重放后的原始字节，不运行 Node。只有专项验收才报告原版读端结果。

## 独立执行

使用同一份未修改的原版检出、Node、Go 和 Git。在 zsh 中从 BBX-GO 的物理根目录执行。以下命令为本次运行新建[隔离构建环境](acceptance.md)，各步骤使用同一终端。`OBSERVER` 指向原版可执行入口的绝对路径，`ACCEPTANCE_GO` 指向本次交接包内的临时 Go 验收程序 `observer-acceptance-v2.go`。该程序不参与产品构建，不会从网络取得依赖或替你启动任务。先确认环境变量已经设置。

```text
: "${OBSERVER:?请提供原版 Observer 绝对路径}"
: "${ACCEPTANCE_GO:?请提供本轮验收程序的绝对路径}"
mkdir -p .git/bbx
RUN=$(mktemp -d "$(pwd -P)/.git/bbx/observe.XXXXXXXX")
mkdir -p "$RUN"/{home,tmp,cache,mod,gopath}
BUILD=(env -i PATH="$PATH" HOME="$RUN/home" TMPDIR="$RUN/tmp"
       GOCACHE="$RUN/cache" GOMODCACHE="$RUN/mod" GOPATH="$RUN/gopath"
       GOENV=off GOWORK=off GOTOOLCHAIN=local GOPROXY=off CGO_ENABLED=0
       GOFLAGS="-mod=readonly -buildvcs=false")
"${BUILD[@]}" go build -o "$RUN/check" "$ACCEPTANCE_GO"
"${BUILD[@]}" go build -o "$RUN/bbx-runtime-hook" ./assembly/cmd/bbx-runtime-hook
"$RUN/check" -mode hooks -hook "$RUN/bbx-runtime-hook" -observer "$OBSERVER" -case "$RUN/callbacks" -out "$RUN/callbacks-proof"
"$RUN/check" -mode demo -observer "$OBSERVER" -case "$RUN/examples" -out "$RUN/baseline"
"$RUN/check" -mode verify -observer "$OBSERVER" -case "$RUN/examples/hook" -out "$RUN/positive"
```

以下两个反例必须各自退出 1。核对原因与上表一致。命令本身无法执行、版本错误或参数错误不能作为反例通过的证据。

```text
"$RUN/check" -mode verify -observer "$OBSERVER" -case "$RUN/examples/missing-owner" -out "$RUN/unowned"
"$RUN/check" -mode workflow -observer "$OBSERVER" -case "$RUN/examples/hook" -out "$RUN/incomplete"
```

`hooks` 使用本仓构建的钩子和全新 Git 仓，写入三次回调，复核重放后的账本和原版归属。`producer.json` 记录二进制路径和摘要，`input-*.json` 记录输入。`demo` 在全新目录构造三组账本样本。`verify` 和 `workflow` 只读已经存在的本轮场景。每次指定全新的输出目录，输入与输出分离，两者均在本仓内。场景下的 `repo/` 是独立 Git 主检出，`home/` 是本次 HOME，`logs/` 是 BBX_LOG_DIR，`config/` 是 BBX_CONFIG_DIR。目录只能容纳本次试验的数据。原版可通过以下两条命令重新读取同一场景。运行前将 `SCENE` 设为该目录的绝对路径。

```text
: "${SCENE:?请提供专用场景目录}"
OBS=(env -i PATH="$PATH" HOME="$SCENE/home" TMPDIR="$RUN/tmp"
     CODEX_HOME="$SCENE/home/.codex" BBX_LOG_DIR="$SCENE/logs"
     BBX_CONFIG_DIR="$SCENE/config" GIT_CONFIG_NOSYSTEM=1 GIT_OPTIONAL_LOCKS=0)
"${OBS[@]}" "$OBSERVER" --verify "$SCENE/repo"
"${OBS[@]}" "$OBSERVER" --verify
"$RUN/check" -mode workflow -observer "$OBSERVER" -case "$SCENE" -out "$RUN/workflow"
```

### 如何核对程序给出的证据

- `source.json` 记录原版版本、入口、Node 版本和场景路径。原版入口位于原仓 `bbx-observer/bin/`。原版的可见更改和非基线 HEAD 均阻止运行。
- `explicit.json`、`discovery.json` 保存未改写的原版标准输出，配套的 `*-process.json` 保存参数、状态和诊断。两种入口都必须恰好识别这一个仓，读数必须与 Go 账本一致。冷读、热读分别保留耗时。
- 按类别核对 `raw_counts`、`accounted_counts`、`orphan_counts` 和 `corrupt`。常规场景要求全部归属、零损坏、零孤儿、无环、幂等，核对混合执行节点、重复计量和未落地的推理节点。反例单独验收。
- `before.json` 与 `after.json` 比对同一场景的目录、权限、大小、修改时刻、文件 SHA-256 和符号链接目标，包含 Git 引用、索引和账本。运行时协调其他写入者停写。出现漂移时保留首份差异并停止签收。
- `verified.json` 仅表示该组预期读数已核对。工作流模式额外要求非空实例、运行、轮次、尝试、回合、审查、合入、钩子和成功与异常事实。它始终将 `workflow_signed_off` 设为 false。原版聚合输出不能证明具体任务 ID、告警和热池终态。

## 面板核验示例

验收人员先查看任务运行时的槽位和时间线，再选择工兵、审查及告警节点。对照同一时刻的 `status --pool`、分支回执与事件 ID。交互停留时间单列，避免把观察者等待计入算法或推理时间。

真实 Go 运行时使用固定工兵应答进行预演，首轮受阻后续办，验测通过，子支合入父支。原版面板显示两轮工兵、审查 `r1 trunk_final` 和 `PASS`，受审提交与子支合入结果一致，树干仍等待用户确认。独立中止预演显示工兵占用一个槽，停止未确认后同一槽位保留，面板新增一项 `LEASE_UNKNOWN` 告警，点击后可见回合退出码 130 和对应账本事件。两种场景都对比了观测前后的业务目录清单。

这些结果来自预览树 `f742cd2697c141e30760ce44768674cbc8282b35`。固定对端的会话 `s1` 可以显示切片信息，步进轨迹返回 HTTP 502。真实模型的会话轨迹、用户确认、最终提交与完整发布仍须分别验收。

## 完整工作流的签收记录

用同一候选 Go 二进制和同一专用场景，由真实 CLI、MCP 和宿主钩子先后产生事实。登记候选提交及树、二进制摘要、命令、执行者、复核者和证据目录。沿用上一节绑定了本次 `SCENE` 的环境，运行 `"${OBS[@]}" "$OBSERVER" --port 0`。仅访问它打印的本机回环地址。查看结束后停止本次启动的观察进程。保留带时间和任务标识的公开读数，避免复制正文、路径密钥或无关会话。

| 本轮必须具备的事实 | 对照原版读端与 Go 执行回执 |
|---|---|
| 主仓、分支实例、计划和任务 | 分支、实例 ID、run ID、slice ID、轮次及尝试 ID 一一对应。热读和冷读不增加事件。另测不属于当前仓或会话的记录不可混入 |
| 开工、失败和恢复 | 逐条核对预检、启动、失败告警、停止、重放和恢复的时序与终态。保留失败退出码及缺证信号。重放不能重复创建任务或重复计费 |
| 验测、审查与真实合入 | 以公开回执核对审查对象、已验 SHA、实际主分支合入 SHA 和永久证据。归属完整且审查通过的任务才能计为成功。截断或证据不足的审查不能代替通过 |
| 热池与工作角色 | 用本轮 Go 池和原版只读状态对照 `bbx status --pool`，记录读写角色、占槽、当前回合、取消和排空终态。不得连接用户正在使用的池 |
| 授权的真实模型协作 | 真实生成、语义评审和任务结果由评审者核查，记录等待、模型、档位、Token 和费用。固定算法只核对协议、回执、计量及事件关联。两类证据按任务和提交关联，未取得的成本写未知 |
| 清理后的相同候选 | 清理过程单独记录。再次对同一脚本和二进制运行验收，核对可追溯历史、业务文件不变和活动资源已释放 |

尚未提交上述同一轮证据时，账本样本不能计作完整 Go 运行时兼容。原版故障仅记录公开入口、输入、预期、实际与受阻项。不得修补原版、转换源数据或用旧记录补齐本轮缺口。
