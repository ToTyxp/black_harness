---
description: "排查构建产物触发 CLONE_DIRTY 或切片元数据误删时，查阅工作树洁净判定、主控写入限制与复验恢复机制。"
kind: "postmortem"
---
# 0003 · P1 构建产物触发 CLONE_DIRTY 与主控误删切片元数据

## Executive summary

在跨语言 Node/pnpm 仓库运行 `bbx work` 时，两条已提交且测试全绿的切片在多轮空转后于落票前被拒，并引发主控手删 `.task-tmp` 毁库与绕过落票。根因由五处确定性缺陷叠加而成：`boxes/worktree_occ/_git.py` 的 `clean(worker=True)` 刻意不读取仓库 `.gitignore`，导致工兵运行测试产生的 `node_modules` 与工作区 `dist` 构建产物必然触发 `CLONE_DIRTY`；回执既不列出脏路径，`boxes/worktree_occ/_clones.py` 也未在 `step-repo.git/info/exclude` 隐藏 `.task-tmp`，致使普通 `git status --porcelain` 隐藏构建产物、唯独报出 `?? .task-tmp/` 诱导主控误删；`boxes/security_guard/policy.py` 未对主控封锁切片工作树写入，放行了 `rm -rf` 删除切片 `.task-tmp`；`boxes/worktree_occ/_rounds.py` 的 `reverify` 硬拒末轮因验测环境缺失返回 `blocked` 的已过围栏提交，且 `recast_slice` 在工作树已损坏时被同一 `WORKER_GIT_DENY` 拦死；`boxes/worktree_occ/_verify.py` 缺少客户端实际读取的 JS/TS 缓存配置键且未检查缓存目录可写性。既有测试主要运行于无构建依赖的纯 Python 夹具且未覆盖主控误操作切片工作树与 `blocked` 复验链，因此漏检。

## Guardrails

- 工作树洁净判定仅采信候选提交树中已提交且未修改的 `.gitignore` 规则，保留布尔短路并为 `audit` 与自动自愈回执输出折叠截断后的 `dirty_paths`；工兵克隆自动写入 `step-repo.git/info/exclude` 以在普通 `git status` 下隐藏 `.task-tmp`（受 Git 规则优先级约束，若仓内 `.gitignore` 含匹配否定规则则普通 `git status` 仍可能报出 `?? .task-tmp/`，稳定排查请使用 `git status --porcelain -- . ':(top,exclude).task-tmp'`，BBX 自身洁净判定始终在顶层 pathspec 排除 `.task-tmp`）；`reverify` 按最近真实工兵回合精确放行仅修 `verify_cmd` 的已过围栏 `blocked` 提交；`recast_slice` 支持归档已损坏工作树并从可信基线重建；`_verify.py` 补齐实机生效的 JS/TS 缓存键与可写性探测。[工作树契约测试](../../tests/suites.json#occ-core)
- 跨盒布局纯值常量 `WORKTREE_ROOT_PREFIX` 与 `CHILD_WORKTREES_DIR` 收敛于 `vocab/ids.py`；安全守卫将 `.bbx-worktrees-*` 下除 `children` 子目录（`child_wt`）外的全部路径划为主控只读区，跨 Shell（含通配 `cd`、非只读构建命令与 Git 写命令）、文件编辑工具以及可信 CLI/MCP 的 `--out` 写入一律返回 `deny`，同时放行只读排查、`git clean -ndx`、`child_wt` 编辑、工兵 RPC 审批与绑定 `squad_lead` CLI。[安全守卫契约测试](../../tests/suites.json#security-guard)
- 发布快照装配冒烟测试贯穿带 `.gitignore` 构建产物的 `blocked → update-spec → 零工兵调用 reverify --auto-stage → land-batch → merge-main` 全链路，并在真实 `PreToolUse` 钩子入口断言主控删 `.task-tmp/` 与 `--out` 写切片被拒、`child_wt` 编辑与绑定 `squad_lead` 同片复验放行。[发布快照装配冒烟测试](../../tests/suites.json#assembly-release-smoke)
