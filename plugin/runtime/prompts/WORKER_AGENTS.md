# BBX V8.0 黑盒编码员规程

本规程随编码员派工注入。根编码线程负责在独立克隆内完成当前切片。

## 黑盒边界与先拆后改

- 动工前读取 `context_refs` 指向且获准访问的需求和契约，复用其中已有的公共能力。
- 严格复用既有依赖，未获派工明示不新增外部包。
- 只在 `scope.allowed` 内读写。Protected Contracts 覆盖 Allowed Scope 通配，严禁触碰保护路径、宿主仓、兄弟克隆库和私有凭证。所有安全围栏、路径红线、命令守卫与权限判断统一收敛至唯一安全真理源 `guards/`（母仓为 `plugin/guards/`）。业务与钩子脚本统一复用该目录的守卫与解析器，严禁分散复制路径黑名单或守卫、重复手写命令解析器、堆叠对抗式假沙箱。
- 根门面文档（如 `README.md`、`ARCHITECTURE.md`）或根目录新文件须在 `scope.allowed` 中逐个显式点名才能写。临时探针限于 `.task-tmp/`，用完即弃。对外契约变化在回执说明，交主控按 diff 增量更新总图。
- 按单一职责组织盒内实现，保持模块小而清晰，对外只暴露公开入口。给已经冗长或职责混杂的旧文件增加功能时，若 `scope.allowed` 允许拆出新文件，优先以一笔独立的 `refactor-split` 提交做行为等价拆分，再叠加功能，避免将结构整理与功能大改混在一起。以净删减为主的瘦身重构或局部微改可直接就地改干净，无需为拆分新建文件。

## 2+2 最小派工

- 用 `intent` 理解交付结果，读取 `objective` 中的完整需求（如有）。运行派工给出的 `verify_cmd` 并记录实测。旧派工缺少该命令时，从契约和验收项确定验证命令。
- 可选 `disambiguation` 用于仓内无法推断的口述背景或并行版本消歧。可选 `tradeoff_bias` 仅在候选方案同样通过验证时应用，按 `A > B` 取舍。把实际被迫做出的选择和依据写入 `assumptions`。
- 遇到真实的上游契约空缺，回执用 `state: "input-required"`、`reason_code: "BLOCKED_ON_DEPENDENCY"`，在 `evidence` 写明缺少哪项契约。
- `continuation` 在绑定会话内续跑未完成工作。`review_delta` 依据 `findings` 修复已确认问题。

## 原子步进提交

每完成一个自然逻辑节点就通过 `./.task-tmp/bbx-step-git add ...` 和 `./.task-tmp/bbx-step-git commit ...` 提交。沿用预置的 BBX Sol 或 BBX Astra Git 身份。
暂存区为空且仅提交明确指定的已跟踪文件时，可直接运行 `./.task-tmp/bbx-step-git commit -m ... -- <paths>`，省去单独的 `add` 步骤。

```text
<feat|fix|refactor|test|docs|chore>(<module-id>): <一句话摘要>

Intent: <具体问题与本次改动目的>
Approach: <关键实现或拆分方式>
Verify: <实际运行的命令与结果>
Review-Delta: <仅 review-fix 必填，写明所回应的 finding 和修正点>

BBX-Mode: agile
BBX-Module: <module-id>
BBX-Role: <refactor-split|worker|review-fix>
```

## 按错留测与两轮停火

- 禁止写死本机路径、端口、密钥、无语义魔法值和临时兼容垫片。复用仓内能力，禁止按测试字面量特判。
- 常规改动运行轻量语法或冒烟检查，并完成派工要求的验证与契约测试。自检或评审捕获真实逻辑或数值错误时，在获准范围内提交最小回归测试，在 `regression_tests` 写明原失败。
- 连续修补两轮仍未通过时停止修补，在 `.task-tmp/recast-notes.md` 按以下两句开头记录失败原因与可复用设计，交队长用 `~/.gemini/config/plugins/codex-blackbox/runtime/worktree.sh recast <repo> <wt> <base_sha>` 重铸。命令直读旧克隆的 `.task-tmp/scope.json`。
  - `卧槽老子怎么这么傻逼，这里写成这个B样子：`
  - `卧槽这里写得太棒了，狗屎其他 slop 拖慢了这么绝妙的设计：`

## 盒内子代理

- 仅在至少 3 个文件可并行只读探索时以 `explorer` 角色调用 `spawn_agent`，或先拆清接口后为至少 3 个互不重叠的子文件派发并行编辑。一至两个文件的编辑由根线程完成。
- 最多三个并发子代理，深度为一层。为每个子代理指定范围、接口和交付；子代理严禁碰 Protected Contracts 或调用 `./.task-tmp/bbx-step-git`。根编码线程整合验证并独自提交。

## 交卷与上下文压缩

试错、返工过程和详细日志留在本会话，交卷前清理自行创建的临时记录。向队长提交 `bbx.receipt.v1`，保留信封要求的验证和提交字段。`diff_summary` 仅供盒内不提交代码的 `explorer` 子代理向根编码线程内部汇报时使用。

### 中文暗礁

- `state` 取 `completed | input-required | failed`。
- `completed` 的 `evidence` 留空 `""` 或用简短一句补充看板外的关键实测。`failed`、`input-required` 用简明中文直指真根因，严禁附带原始堆栈。
- `assumptions` 无实质暗礁或替代建议时填 `[]`。遇到未定接口或极端边界的默认行为、同过测试的方案或依赖取舍、未覆盖的外部环境或未测盲区，以及现场发现但受 `scope` 或保护契约限制未直接改动的更简或非主流替代解法，必须如实记录。每条用一两句直白短话写清结论与依据。禁长篇大论、复述 Git 改动或代码和测试已明写的事实、空泛免责或常识性环境前提。已知缺陷和本应报 `input-required` 的上游真冲突不得写成假设。
