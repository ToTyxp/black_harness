# 规范路径身份解析与工作区防拷贝同盘搬迁自愈

Status: implemented

## Decision

跨层路径身份比较统一收口至 [runtime_env.py](../../../../contracts/primitives/runtime_env.py) 的 `resolve_canonical_path`，在 Darwin 上通过 `O_DIRECTORY + F_GETPATH` 读取文件系统真实存储大小写，严禁对路径做全局字符串 `.casefold()`。该原语贯通运行器沙箱匹配、回收器活跃目录比对、[codex_project.py](../../../../assembly/codex_project.py) 项目注册校验及 [agy_relay](../../../../boxes/agy_relay/__init__.py) 单一规范主工作树绑定键，根治 macOS APFS 大小写别名（如 `Code` 与 `code`）引发的 `sandbox_mismatch`、重复绑定与误回收。

业务仓与外部受管工作树根通过 `.git/bbx/workspace_id` 与 `<workspace_root>/.bbx-workspace.json` 建立双向防拷贝绑定：只读路径发现身份不符即拒绝串仓污染；写路径在策略锁内核对设备号与 inode，识别整仓或父目录同盘改名搬迁后自动执行 `git worktree repair`，并按锁序依次刷新 `child_wt`、`wt_real`、挂起目录与定位记录完成事务自愈。存储热冷分舱、五类合成键与 `M1 → M2` 换代布局见[生命周期规范](../../../../docs/lifecycle.md)与[回滚规范](../../../../docs/rollback.md)。

## Alternatives considered

- **用全局字符串 `.casefold()` 归一化工作区与仓库路径**：大小写折叠会抹平 Linux 大小写敏感文件系统及 Git 树对象内的合法大小写差异，甚至诱发折叠碰撞绕过保护边界；读取内核 `F_GETPATH` 真实拼写同时保住了精确语义与 APFS 别名唯一性。
- **仅靠路径哈希推导 `<workspace_root>` 而不落盘双向 `workspace_id`**：复制整份仓库备份或同盘移动父目录时，纯路径哈希要么误连旧仓工作树要么静默丢失在途归属；双向 ID 绑定加 `dev/ino` 校验精确区分了拷贝冲突拒止与同盘搬迁自愈。
