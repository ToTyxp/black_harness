# BBX-GO 围栏验收与维护

步骤 0 验收检查器、提交路径和测试体系。业务模块、真实模型和原版 Observer 仍待验收。以[迁移边界](migration.md)和[场景清单](../tests/suites.json)区分已启用规则和后续工作。

## 在干净检出中复现

在独立 Git 仓库根目录执行，要求 `.git` 为本仓目录。首个目标平台为 macOS Apple Silicon。准备 Git、满足 [go.mod](../go.mod) 的本地 Go 和官方竞态检测需要的 C 工具链。构建时仅向 Go 传入所需环境，工具缓存与临时文件留在仓内。

```text
git status --porcelain
git show -s --format='%H %P %T %s' HEAD
git --version
mkdir -p .git/bbx/{home,tmp,cache,mod}
env -i PATH="$PATH" HOME="$PWD/.git/bbx/home" TMPDIR="$PWD/.git/bbx/tmp" \
  GOCACHE="$PWD/.git/bbx/cache" GOMODCACHE="$PWD/.git/bbx/mod" \
  GOENV=off GOWORK=off GOTOOLCHAIN=local GOPROXY=off CGO_ENABLED=0 \
  GOFLAGS="-mod=readonly -buildvcs=false" go build -o .git/bbx/bbx-check ./cmd/bbx-check
.git/bbx/bbx-check fast
.git/bbx/bbx-check install
.git/bbx/bbx-check merge
```

开始时 `git status --porcelain` 应无输出。逐条检查退出码，非零时保留首次诊断，修复后重验。首次验收使用无参数的 `merge`，复核完整历史并在最终隔离树上全量验证。该命令只验收，不合并分支。保留本轮输出并核对每条 `commit`、`final` 所列的提交、树和首父，完整父列表由 `git log --reverse --format='%H %P %T %s'` 提供。

登记清单前的历史使用当前 `HEAD` 已提交的策略。无 Go 源文件的提交只检查文件准入，并将单测标为不适用。首个 Go 包起即核验依赖、架构和覆盖率。任一父分支开始登记清单后，不能通过合并丢弃它。日常提交按候选导入关系选取变更包和反向依赖，删除、改名或影响不明时全量验证。仅修改 Markdown 时仍执行静态检查。

## 日常入口与放行条件

下表命令均在仓库根目录执行，前缀为 `.git/bbx/bbx-check`。

| 参数 | 检查对象与判定 |
|---|---|
| `fast` | 核对当前树的文件、Go 语法、依赖、[四层边界](architecture.md)、文档与清单。检查策略见 [check-policy.json](../check-policy.json)。 |
| `unit` | 逐包运行全部单测，核对本轮覆盖报告和源码清单。`unit bbx-go/internal/check/coverage` 只定位单包问题。 |
| `commit` | 以有效 Git 索引和父提交为准，在隔离树检查受影响包。部分暂存时，工作区中未暂存的修复不能使违规版本通过。 |
| `commit HEAD` | 复查指定提交。可将 `HEAD` 换成待核对的完整提交 ID。 |
| `integration` | 执行 `tests/integration`，用临时 Git 仓核对索引、候选、报告和退出码。旧报告不能抵消本轮失败。 |
| `system` | 执行 `tests/system`，从真实二进制安装钩子，检查违规提交被拒、修复后可提交及磁盘状态。 |
| `race` | 单独运行官方竞态检测。只有该子进程启用 CGO，工具缺失或检测失败都阻止合流。 |
| `merge` | 按顺序复验历史，再对最终候选核对全局规则、全仓单测、集成、系统和竞态。中间坏提交会阻断验收。 |
| `merge main` | 仅当本地目标分支 `main` 已验收且是候选的祖先时，才以它为复核起点。记录其实际 ID。目标或候选移动后重新核验。 |

**提交钩子** 通过 `install` 接入本仓的 `pre-commit`、`commit-msg`、`post-commit`。已有其他钩子或安装失败时保留现场，交由仓库负责人处理。检查器更新后重新构建并安装。禁止候选自行放宽现行策略，扩展白名单须先获批准。

已安装的二进制负责拦截，候选检查器的单测必须包含新增规则的正反例。检查器本身有变更时，在干净候选中按上文重新构建并用新二进制运行 `fast` 和 `merge`。已存提交的 `check-policy.json` 按字节锁定，变更该文件需要另行批准并交付相应的策略迁移。

**提交要求** 每个提交只做一件事，配套实现和回归测试一起交付。标题如 `fix(coverage):拒绝空报告`。本流程按新增提交验证，不支持 `--amend` 改写首父关系。提交后核对真实提交、父提交及树，`post-commit` 失败无法撤回已生成的提交。即便本地钩子成功，合流仍独立复验。

## 如何读证据

- **单元测试** 每包使用 `-count=1` 和本轮独立的覆盖报告。核对 `.git/bbx/unit-*/<URL 转义包名>/events.jsonl` 与同目录 `unit.cover`。例如包路径中的 `/` 写作 `%2F`。逐块要求 `NumStmt > 0` 时 `Count > 0`。即使显示 100.0%，漏掉一条仍失败。纯声明文件单列，无可计语句时不得虚报覆盖。
- **钩子回执** 对照 `.git/bbx/receipts/<完整提交 ID>` 的第一行树 ID 和第二行首父 ID。若回执缺失或不符，停止放行并独立复验。提交钩子可被跳过，不能替代历史复核。
- **其他层级** 分别保留 `.git/bbx/integration-*/integration.jsonl`、`.git/bbx/system-*/system.jsonl`、`.git/bbx/race-*/race.jsonl`。只使用与本轮命令对应的目录，三者均不补单测覆盖。缺失结果、空套件或跳过场景不得计为通过。
- **复现失败** 从事件的 `Package`、`Test`、`Output` 和 `Elapsed` 定位包、场景、断言和耗时。按报告中的复现命令在同一提交、同一隔离构建环境重跑，修复后再跑完整层级。选择性重跑只供定位，保留首次失败。
- **独立评审** 执行人记录命令、平台、Go 与 Git 版本、构建条件、提交 ID、父提交 ID、树 ID、预期、实际、证据路径及未运行原因。评审者对照父树检查修改意图、断言、错误语义、副作用、动态命令与状态归属，记录结论。根提交对照空树。

## 维护与后续交付

测试负责人按同一机器、提交、工具链、样本和并发条件多次计时。冷运行使用仓内新建的空构建缓存并保留依赖，热运行复用构建缓存。另列测试结果缓存命中，禁止计入实跑。报告中位数和慢样本，样本不足时列原始值。[计划](../STEP-0-PLAN.md)中的速度预算用于比较，实测结果单列。模块负责人修复慢项和偶发失败，提速需独立提交并证明场景、断言未减少。

首次交付业务模块时，按清单同步激活对应检查、正反例和冻结对照，保留混合套件中仍有效的行为。日常验收由固定算法检查协议、状态转换、回执与合入条件。最终验收另由真实模型生成候选并作语义评审，以任务和提交 ID 关联两类证据，分别记录程序耗时、模型等待、Token 与费用。涉及本地模型时遵守[设备独占和通知要求](../AGENTS.md)。

交付前清理本轮临时样本、脚手架和无用构建残留，保留有效证据与受管钩子。在同一干净候选上复验，独立评审完成后记录工程基线。最终业务签收还须通过原版 Observer 只读核对本轮真实数据。缺少实模或观测证据时保留待验状态。
