# 顶层独立只读观测前端解耦与两件套快照

Status: implemented

## Decision

BBX 将只读观测前端彻底迁出四层 Python 底座，在仓库顶层设立独立零依赖 Node.js 子项目 `bbx-observer/`（仅绑定 `127.0.0.1`、仅开放 `GET`、零 Python、零外部子进程），由本机用户进程直接以 `O_RDONLY` 与防符号链接检查读取 `~/.config/bbx-runtime/` 事件日志、热池 Unix Socket（`pool.sock`）与各仓库 `.git/bbx/` 状态，并按需懒加载轨迹和已归档审查报告。入口与 [启动脚本](../../../../bbx-observer/bin/bbx-observer) 及 `make observe` 解耦于热池发版周期，改动前端不再触发快照切流或热池排空。[架构总览](../../../../docs/architecture.md)

四层底座同步彻底退役 `boxes/observer_ui/`、`contracts/ports/observer_contract.py`、`scripts/gen_observer_projection.py` 以及 `bbx status` 上的全部 `--observer*` 参数与 Python 侧 `Observer*` DTO，根除受限分支队长或副队长借道 `bin/bbx` 读取受保护会话日志的 Confused Deputy 边界漏洞。[发版装配](../../../../assembly/build_release.py) 与 [publish-release.sh](../../../../scripts/publish-release.sh) 将事前快照收敛为两件套（`bbx-runtime` 与 `bbx-conductor`），同时在 `validate_release_snapshot(rollback=True)` 中保留对历史三件套（含旧版 `sidecars/`）快照的回滚校验兼容。

跨语言一致性由两条确定性门禁共同锁死：[check_handoff_contracts.py](../../../../scripts/checks/check_handoff_contracts.py) 硬拒 `bbx-observer/` 中出现 `.py` 文件与外部命令执行调用，`check_hardcoding_ssot.py` 延续对观测端空 `catch` 与裸诊断透传的静态扫描；[test_observer_subproject.py](../../../../tests/assembly/test_observer_subproject.py) 在 `make check` 内由 Python 写入真实 `.git/bbx/`、事件文件与模拟热池套接字，再交由 Node `reader.mjs` 直读校验，防止跨语言字段漂移。[运行面契约](../../../../docs/architecture/runtime-surface.md)

## Alternatives considered

- **保留四层内 `boxes/observer_ui/` 与 `bbx status --observer-detail`，仅补充更细的权限校验**：只要 `bin/bbx` 仍具备跨仓发现与读取会话轨迹日志的能力，受限代理就存在通过 CLI 代理越界读日志的攻击面，且前端迭代仍被迫耦合三件套快照发版与热池排空。
- **保留 `observer_projection.generated.mjs` 代码生成链**：观测前端脱离 Python 运行时后已不再消费 Python `Observer*` DTO 投影；以真实 Python 落盘 → Node `reader.mjs` 直读的跨语言契约测试替代生成脚本，既消除双份定义也减少发布期产物。
- **为 `build_release.py` 同步删除历史三件套回滚校验**：应急回滚仍可能指向旧三件套快照，保留 `rollback=True` 分支符合生命周期单调律且不影响当前两件套导出。
