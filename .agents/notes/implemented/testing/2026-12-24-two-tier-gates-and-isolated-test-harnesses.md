# 双级确定性门禁减法、叶子测试汇点围栏与跨会话隔离测试底座

Status: implemented

## Decision

事前验收入口在 [Makefile](../../../../Makefile) 中收敛为 `make check-fast` 与 `make check` 双级门禁，退役基于 Git 差异猜测受影响测试集的路由脚本与排除参数。`make check-fast` 在单解释器 [check_fast.py](../../../../scripts/checks/check_fast.py) 内顺序执行全部静态围栏、生成器 `--check` 与 [run_node_tests.mjs](../../../../scripts/run_node_tests.mjs)；`make check` 追加归档笔记历史不可变校验与全量契约、总装测试。

静态检查与测试拓扑实行双向纯度封锁：[scripts/checks/_common.py](../../../../scripts/checks/_common.py) 统一无状态扫描与 AST 辅助原语，`check_fast.py` 自检 `CHECKS` 元组与磁盘模块严格相等；[check_box_boundaries.py](../../../../scripts/checks/check_box_boundaries.py) 禁兄弟检查器互导、禁 `scripts/` 导入 `boxes.*`，并将全部 `test_*.py` 锁定为依赖图叶子汇点（共享夹具归 `tests/_support/`，单盒契约测不跨盒导邻盒）。

测试执行底座从源头闭合零测逃逸与孤儿进程泄漏：[run_node_tests.mjs](../../../../scripts/run_node_tests.mjs) 消费结构化测试事件，任一测试文件或全局真实执行数为 `0`（含剔除 `skip`/`todo`）即返退出码 `65`，继承临时根 UTF-8 超 `75` 字节时自动退回 `/tmp` 下 `0o700` 短目录防 Unix Socket 超限；[run_tests_parallel.py](../../../../scripts/run_tests_parallel.py) 保持零 Git 依赖，提供 `--first` 无损优先队列（首错延迟缩 `81.7%`）、尾部失败摘要保底，并在任务清理时通过 `start_new_session` + 跨会话 `killpg` 收割派生守护进程。

## Alternatives considered

- **继续维护基于 Git 差异的 `check-affected` / `check-core` 路由器**：静态导入映射在动态加载、策略配置变更与跨进程 CLI 调用下易漏跑关联回归；聚焦切片 `verify_cmd` 加树干全量 `make check` 已兼顾速度与完备性。
- **在 `check_fast.py` 引入跨检查器全局 AST 内存缓存**：单解释器合并已将 `make check-fast` 压至约 `1.54s`（峰值 RSS 约 `50.8 MiB`），全局缓存会额外增加约 `128 MiB` 常驻内存而端到端收益微乎其微。
- **在 OCC 验证器下游扩写 `node --test` 文本摘要正则识别零测**：如 [OCC 废案记录](../../rejected/architecture/2026-12-23-occ-secondary-index-and-verify-workarounds.md) 所证，文本正则会误拦回放历史摘要的普通命令；源头入口返 `exit 65` 才闭合。
