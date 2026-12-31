# 在隔离仓运行 BBX

针对 macOS Apple Silicon、公开契约 16.0。先用[验收规程](acceptance.md)检查候选，再从指定 Git 提交生成只读的 `bbx-runtime` 和 `bbx-conductor`。下文只使用本仓新建的临时目录，不修改用户安装、已有代理或真实账户。

## 构建和检查

在干净的 BBX-GO 检出根执行。使用 Git 和满足 [go.mod](../go.mod) 的本机 Go。正式验收还需要官方竞态检测的 C 工具链。每条命令都要检查退出码。

```text
git status --porcelain
git show -s --format='%H %P %T %s' HEAD
mkdir -p .git/bbx/{home,tmp,cache,mod,bin}
env -i PATH="$PATH" HOME="$PWD/.git/bbx/home" TMPDIR="$PWD/.git/bbx/tmp" \
  GOCACHE="$PWD/.git/bbx/cache" GOMODCACHE="$PWD/.git/bbx/mod" \
  GOENV=off GOWORK=off GOTOOLCHAIN=local GOPROXY=off CGO_ENABLED=0 \
  GOFLAGS="-mod=readonly -buildvcs=false" go build -trimpath -o .git/bbx/bin/ ./assembly/cmd/...
.git/bbx/bin/bbx --help
.git/bbx/bin/bbx submit --help
```

使用 `bbx <命令> --help` 查看参数。独立编译目录便于检查入口。依赖策略、完整提示词、进程和 Git 钩子的工作流使用下一节的快照。

| 操作 | CLI 命令 |
|---|---|
| 建立协作关系 | `branch`、`delegate`、`lead` |
| 登记及等待 | `submit`、`wait`、`abort` |
| 执行和恢复 | `run`、`reverify`、`update-spec`、`recast`、`land-batch` |
| 排查及观察 | `exec`、`consult`、`status`、`gc` |
| 审查和合入 | `review`、`merge-branch`、`merge-main` |

MCP 通过 `bbx-mcp` 的标准输入和输出交接 JSON-RPC 消息。握手后用 `tools/list` 查询 15 个工具。工具名以 `bbx_` 开头，CLI 连字符改为下划线，`lead`、`recast` 和 `gc` 只在 CLI 提供。默认情况下，CLI 状态包含历史记录，MCP 只查活跃分支。两者对同一事实有不同的字段投影。

## 在独立目录演练发布

以下命令在 zsh 运行。沿用同一终端的变量。先记录目标提交，再创建专属场景。场景位于本仓且在 `.git` 之外，保持路径简短，以便容纳池的 Unix 套接字。新建后主检出会暂时显示未跟踪目录，禁止把它加入索引。实际构建在独立、干净的源检出中进行。

```text
P=$(pwd -P)
ID=$(git rev-parse HEAD)
S=$(mktemp -d "$P/scenario-run.XXXXXX")
mkdir -p "$S"/{tools,home,t,cache,mod,empty,c,logs,releases,plugins}
ln -s "$(command -v go)" "$S/tools/go"
ln -s "$(command -v git)" "$S/tools/git"
ln -s /bin/sh "$S/tools/sh"
E=(env -i PATH="$S/tools" HOME="$S/home" TMPDIR="$S/t" GOCACHE="$S/cache"
   GOMODCACHE="$S/mod" GOPATH="$S/home/go" GOENV=off GOWORK=off GOTOOLCHAIN=local
   GOFLAGS="-mod=readonly -buildvcs=false" CGO_ENABLED=0 GOPROXY=off
   GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 LANG=en_US.UTF-8
   CODEX_HOME="$S/empty" CODEX_BIN="$S/tools/unavailable" BBX_PROXY_PORT=0
   BBX_CONFIG_DIR="$S/c" BBX_LOG_DIR="$S/logs" BBX_SMOKE_TMPDIR="$S/t"
   BBX_RELEASES_DIR="$S/releases" BBX_PLUGINS_DIR="$S/plugins")
"${E[@]}" git clone --no-local -q --no-checkout "$P" "$S/source"
cd "$S/source"
"${E[@]}" git checkout -q --detach "$ID"
"${E[@]}" go build -trimpath -o "$S/tools/bbx-release" ./assembly/cmd/bbx-release
"${E[@]}" "$S/tools/bbx-release" --target-sha "$ID" --releases-dir "$S/releases" \
  --plugins-dir "$S/plugins" --config-dir "$S/c"
readlink "$S/releases/current"
readlink "$S/plugins/bbx-runtime"
readlink "$S/plugins/bbx-conductor"
B="$S/plugins/bbx-runtime/bin"
"${E[@]}" "$B/bbx" status --pool
```

`current` 指向 `$S/releases/$ID`，两个插件链接指向同一个 `current` 下的相应子目录。检查实际链接、退出状态、输出和快照权限。发布可能已经完成，但回执管道随后关闭。遇到此类诊断时先核对 `current` 和目标提交，避免重复切流。构建或冒烟检查失败要保留首次错误和前后指针，分别检查是否已切换及是否恢复。

## 用内联编辑验证交付

在本轮目录另建一个 Git 仓库，使用独立身份和固定编辑，不需要模型或登录。验测命令仅检查刚创建的文件。命令中的 `--protect` 指明该分支不能改动的文件。

```text
"${E[@]}" git init -q -b main "$S/project"
cd "$S/project"
"${E[@]}" git config user.name 'BBX Fixture'
"${E[@]}" git config user.email 'fixture@example.invalid'
printf 'frozen\n' > README.md
"${E[@]}" git add README.md
"${E[@]}" git commit -qm 'fixture'
BASE=$("${E[@]}" git rev-parse HEAD)
"${E[@]}" "$B/bbx" branch "$S/project" --branch feat/demo --goal 'Write result' \
  --gate 'test -s result' --protect README.md
"${E[@]}" "$B/bbx" submit "$S/project" --branch feat/demo --request-id example \
  --run-id example --slices '[{"slice_id":"direct","intent":"Create result","scope":{"allowed":["result"]},"edits":[{"op":"create","path":"result","new":"done\n"}],"verify_cmd":"test -s result"}]'
```

从本次 `submit` 回执的 `tickets[0].lease_id` 取得租约 ID。执行第一行，粘贴该 ID 后按回车，再运行后续命令。

```text
read -r LEASE
"${E[@]}" "$B/bbx" wait "$S/project" --branch feat/demo --lease-ids "${LEASE:?missing lease ID}"
"${E[@]}" "$B/bbx" status "$S/project" --branch feat/demo
"${E[@]}" git show feat/demo:result
"${E[@]}" git status --porcelain
test "$BASE" = "$("${E[@]}" git rev-parse main)"
"${E[@]}" "$B/bbx" status --pool
cd "$P"
```

确认等待结果为已吸纳、分支文件为 `done`、主检出干净且 `main` 未移动。相同请求重放需返回同一票据；同标识不同内容须报冲突。遇到停止未确认的任务，需保留租约和原始证据，由公开状态判断何时可以收口。完成演练后保存回执，确认本次作业与池已退出。先用 `pwd -P` 和 `cd "$S" && pwd -P` 核对仓库与场景的物理路径，确认 `S` 是本次在 `P` 下新建的独占子目录，并返回 `cd "$P"`。快照目录只读，清理时只给该场景下的目录恢复所有者写权限，不能跟随符号链接。删除该场景后再次核对 `git status --porcelain` 和 `git rev-parse HEAD`。

## macOS 原生确认弹窗

CLI 的 `merge-main` 和 MCP 的 `bbx_merge_main` 都由 `bbx` 主命令处理。Codex 钩子对原本需要人工确认的操作使用同一确认适配器。AGY 的询问仍由宿主处理。

看到“BBX · 操作确认”弹窗时，请核对本次操作。合入主干前，逐项核对仓库、分支、基准与受审提交的 SHA、改动统计和清理选项。默认按钮为“取消”，按取消键也会取消。只有同意本次操作时，才由本人选择“确认执行”。每次确认只对当前请求有效，脚本和模型不得代答。

Go 校验权限、冻结本次请求，控制超时并管理状态。AppleScript 仅展示 Go 提供的提示并返回用户选择。只有弹窗进程成功且明确返回“确认执行”，Go 才认可本次确认。取消、拒绝、超时、中断、返回异常或弹窗不可用均不放行。合入时，Go 将确认绑定到受审提交，按原有门禁作出最终裁决。

## 实际协作的边界

真实工兵的输出可能需要补读或重新编辑。程序按冻结输入核对范围、尝试次数、Git 目标、候选和验测结果。审查模型负责语义判断，程序将通过的报告绑定到受审提交。提交推进时需要重新确认报告的新鲜度。模型审查通过不能替代用户对本次合入的明确批准。

实模验收使用经确认的独立凭据来源和明确的路由，记录任务及提交、模型档位、等待、用量和费用。使用本地模型前先遵循[资源与通知规则](../AGENTS.md)。原版 Observer 由独立读端验证新的[时间线、报警与终态](observer-acceptance.md)。本页的内联演练无法提供这些外部证据。
