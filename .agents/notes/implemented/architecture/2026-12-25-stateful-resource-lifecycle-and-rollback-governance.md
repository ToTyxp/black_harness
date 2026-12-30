# 有状态资源四层生命周期闭环与稳定基线回滚治理

Status: implemented

## Decision

全仓有状态资源按四域收口至受管原语与明确黑盒所有权：宿主配置与发布域（`BBX_CONFIG_DIR`）、缓存与临时沙箱域（`resolve_cache_dir` 下的 `bbx-cow`、`bbx-reviews`、`bbx-consults`、`bbx-verify`、`bbx-guard`、`bbx-turn-tmp`）、事实账本域（`BBX_LOG_DIR`）以及业务仓 OCC 状态域（`.git/bbx/`、`refs/bbx/**` 与受管工作树根目录）。`contracts/primitives/` 独占受管路径解析、原子写与内核 `flock` 锁探针（含零 `O_CREAT` 非阻塞探针 `contracts/primitives/atomic_io.py` 的 `try_lock_existing`），由静态 AST 门禁 `scripts/checks/check_primitives_ssot.py` 与 `scripts/checks/check_lifecycle_coverage.py` 阻断业务模块私造裸临时根、锁调用或未登记状态目录。[生命周期规范](../../../../docs/lifecycle.md)

运行时资源按「出生建锁、正常内联销毁、异常未确认停止默认隔离、反向全枚举精确 GC」四步闭合。`boxes/codex_runner/` 以单全局 `PoolTurnSupervisor` 管理回合槽位与后台 `DETACHING` 收割，未取得池端停止实证的沙箱与租约默认保留隔离，离线 GC 仅在同时非阻塞持有 `<config_dir>/.pool-launch.lock`、`<config_dir>/pool.lock` 与 `<config_dir>/app-hold.lock` 时回收与永久 `turn-stops/*.json` 七项身份匹配的 `turn-starts/*.json` 并冷轮转达 `128 MiB` 的 `codex-home/logs_2.sqlite*`；`boxes/worktree_occ/_clones.py` 在 `.staging-cow-*` 内先对父目录 `<scratch>/.cow.lock` 持独占锁再原子重命名为 `bbx-cow-*`。总装层在 `bbx merge-main --cleanup` 合入落锁后顺手自清刚封存树干及已合入子支的干净底稿；`bbx gc` 干跑严格保持零 `O_CREAT`，并在 `--apply` 时基于磁盘与 `refs/bbx/**` 反向全枚举、池失联且锁未释放时失败闭合全量保留以及 `vocab/protocol.py` 的 `COLD_ARCHIVE_RETENTION_SEC`（`14` 天）回收孤儿引用、失活沙箱与本仓封存冷归档，同时将结清批次与委派移入 `.git/bbx/archive/` 并永久保留 `.git/bbx/.policy.lock`、`.git/bbx/requests/*.json`、`.git/bbx/merges/*.json`、`.git/bbx/merges/*.history`、`.git/bbx/merges/.*.pending` 与 `turn-stops/*.json` 防重放墓碑。[OCC 回收实现](../../../../boxes/worktree_occ/_gc.py)

事实账本与钩子从源头消除冗余锁竞争和写放大。`assembly/runtime_hook.py` 统一归一化合流会话 SHA 并在锁外解析 `Stop` 事件后交 `FactLedgerPort.append_events` 单锁按日批量幂等追加；`boxes/fact_ledger/_index.py` 在不触碰历史 `.keys-v1` 的前提下维护两逻辑域（显式幂等键 `keys` 与引用别名 `refs`）`.keys-v2` 侧车索引，分离 `has_preflight_event` 目标日定位及倒序短路与 `preflight_event_id` 最早回执匹配语义，只读路径遇并发 `os.replace` 导致 `st_nlink == 0` 或侧车损坏时无锁静默退回权威按日 JSONL 后缀扫描。[账本索引](../../../../boxes/fact_ledger/_index.py)

发布切流与回滚由 `assembly/_defaults.py` 的单一真源 `STABLE_RELEASES`（现锁定为 `M2`）管辖。`scripts/publish-release.sh` 在切流前持发布事务锁排空热池与 OCC 写者，裁剪策略仅保留 `current`、紧邻上一版 `prev` 与 `STABLE_RELEASES`（回滚目标缺盘时从本地 Git 自动导出快照并由目标快照自身解释器自检）。历史兼容严格分治：不可达远古快照的布局分支随稳定基线换代立即删除，服务永驻墓碑读取的剥离表（如 `boxes/worktree_occ/_snapshots.py` 的 `_strip_retired`）随磁盘墓碑长期保留，并由 [脏态回滚测试套件](../../../../tests/suites.json#dirty-rollback) 遍历 `STABLE_RELEASES` 执行真实四域脏态双向回滚验收。[回滚规范](../../../../docs/rollback.md)

## Alternatives considered

- **允许任意历史提交无白名单自由 `--rollback` 并在发布器内长期堆叠远古布局兼容分支**。保留早于稳定基线的旧目录或扁平契约分支会让发布脚本持续膨胀且缺乏真实脏态双向回归保障；收敛至 `STABLE_RELEASES` 单一真源并绑定自动化双向脏态考卷，确保每一受支持回滚目标均经过实盘状态往返验证。
- **在超时或断连瞬间立即同步强删工兵工作树与临时沙箱**。进程退出或客户端断连不能证明沙箱内后台子进程已停止，过早删除会制造悬空写竞争并破坏事后审计；默认隔离保留未确认停止沙箱，待池端进程组收割完毕且锁释放后再由因果活性证明回收，彻底消除在途误删。
- **在 `FactLedger` 中升级或覆写既有 `.keys-v1` 侧车文件并继续对每条普通事件刷写索引**。原地改写 `.keys-v1` 会在回滚至旧版快照时引发侧车版本互踩，而无键事件刷索引造成成倍 `fsync` 写放大；引入独立 `.keys-v2` 两域侧车并对无键无引用事件免刷索引，兼顾跨版本双向和平并存与高吞吐落账。
