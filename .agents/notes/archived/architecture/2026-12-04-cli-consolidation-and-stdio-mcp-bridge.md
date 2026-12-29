# CLI 子命令收口、无状态 Stdio MCP 薄桥与 V9 退役

Status: archived

归档说明：文中基于同步 work、run --auto-stage、10 个 CLI 子命令 / 8 个 MCP 工具及队长纯 CLI 调用的早期接口形态已被异步票据租约动词与全量 MCP 投影取代，现行 CLI/MCP 契约与帧边界热切桥见 docs/architecture/runtime-surface.md。

## Decision

BBX 无头 CLI 通过撤去 `child-create`、`batch-init`、`run-batch`、`stage`、`probe` 五个分散中间入口并引入 `work` 与 `status --probe`，将公开子命令从 14 个收敛为 10 个，并同步删除 [publish-release.sh](../../../../scripts/publish-release.sh) 中旧 V9 切流与 `--rollback-v9` 兼容路径。正常交付由 `work` 一步接管工作树准备、批次冻结、执行与自动落票，异常恢复通过 `run --auto-stage` 与 `reverify --auto-stage` 续完落票事务，健康探测统一归入 `status --probe`。

为消灭 CLI 传参中的 shell 引号转义翻车、长路径拼装与临时切片 JSON 样板写入，总装层新增纯 Python 标准库无状态 Stdio MCP 薄桥 [bbx_mcp.py](../../../../assembly/bbx_mcp.py)，由宿主依据 [build_release.py](../../../../assembly/build_release.py) 产出的插件 MCP 配置随插件启停自动托管，零端口与零常驻运维。全部工具 Schema、参数组合校验与 argv 编码从 [CLI 契约](../../../../contracts/cli/cli_contract.py) 单源派生，精选 8 个高频工具暴露给主控（核心 `bbx_work`、`bbx_exec`、`bbx_merge_main`、`bbx_status` 与恢复 `bbx_run`、`bbx_land_batch`、`bbx_update_spec`、`bbx_reverify`），极低频 `recast` 与运维 `gc` 保留在 CLI，`bbx-squad-lead` 继续使用纯 CLI。

桥层采用主线程读循环与后台执行槽解耦，在长耗时子进程运行期间持续响应 `ping` 与 `notifications/cancelled`（终止子进程组并清理）；所有选项编码为 `--flag=value` 并以 `--` 隔离位置参数，超 64 KiB 的 `slices` 或 `prompt_text` 自动经 `stdin`（`-`）传入根治 `E2BIG`；每次调用解析当前 `releases/current` 快照并核对 `CLI_CONTRACT_VERSION`，同版本无缝热切，不兼容版本显式报错提示重载。

## Alternatives considered

- 保留 14 个分散 CLI 子命令让主控手工串接准备、执行与落票：迫使主控维护多步中间状态并拉高遗漏验测或落票的概率，故直接收口为 10 个子命令且不留兼容别名。
- 维持纯 CLI 而不提供原生 MCP 工具：实测主控在拼接含引号、换行与嵌套 JSON 的 `--intent`、`--verify-cmd`、`--slices` 与 `--findings` 时高频触发 shell 转义失败并多耗轮次，故增加零运维 Stdio 薄桥。
- 采用常驻 HTTP MCP 服务、UTCP 或 Code Mode：常驻 HTTP 服务需要维护端口、保活与进程生命周期；主流宿主尚未原生支持将 UTCP 静态清单注册进模型 Tool 表；Code Mode 适合数十上百外部工具防上下文膨胀，对 8 个精选动词过重，故三者均否决。
