# 有状态资源生命周期

## 四层治理

- **L1 创建归属**。创建者负责资源直至退役。[宿主目录](../contracts/primitives/runtime_env.py)统一解析配置、日志与缓存根，缓存依次取 `BBX_CACHE_DIR`、`XDG_CACHE_HOME`、`~/.cache`。[原语围栏](../scripts/checks/check_primitives_ssot.py)限定临时目录、进程和锁的创建方。
- **L2 退役回收**。正常由持有者释放。异常按磁盘身份认领，失活不明则保留。时间仅判冷归档与暂存残留。
- **L3 跨版本恢复**。按[回滚规范](rollback.md)验证稳定版接管作业、新版读回追加事实。
- **L4 契约维护**。资源变更同步本表、准入与测试。`make check-fast` [核对缓存根与仓库子目录](../scripts/checks/check_lifecycle_coverage.py)，设计取舍归[决策账本](../.agents/notes/)，逃逸缺陷归[事故复盘](postmortem/)。

## 四域资源归属

| 域与创建真源 | 资源 | 活性证明 | 正常释放 | 异常隔离 | 回收与永久保留 |
| --- | --- | --- | --- | --- | --- |
| 仓库 · [OCC](../boxes/worktree_occ/) | 分支检出、虚拟切片、`.git/bbx/instances/` 与 `.git/bbx/delegation_branches/` 快照 | 实例、租约、挂起操作、对象 ID | 吸纳释租，合入可自清 | `UNKNOWN` 占位，`ESCALATED` 待处置 | 保留脏稿与游离提交 |
| 仓库 · [交付](../boxes/worktree_occ/_journals.py) | 票据、委派、合入证据与 `refs/bbx/v10/pending-merges/<key>` | 策略锁、请求身份、主干可达性 | 合入写回执，结清后撤临时引用 | 挂起记录保留绑定，目标已推进且未包含合入提交时作废并撤引用 | 墓碑永久保留 |
| 仓库 · [状态](../boxes/worktree_occ/_state.py) | `.git/bbx/leases/` 开放索引、`.git/bbx/locks/runs/` 批次锁与 `.git/bbx/locks/slices/` 切片锁 | 租约与文件锁 | 结清撤索引，操作后释锁 | 忙锁保留，兼查旧锁 | 仅收失活索引与归属已清的空闲零字节锁 |
| 宿主 · [CoW](../boxes/worktree_occ/_clones.py) 与[运行器](../boxes/codex_runner/runner.py) | `bbx-cow/bbx-cow-*`、`bbx-turn-tmp/turn-*` | 出生锁与池私有活跃集 | 未派发或确认停止后删除 | 未确认停止时隔离，后台收割仍占用 | 全量巡检复核身份后删除失活目录，停止凭据永久保留 |
| 宿主 · [守卫](../boxes/security_guard/_git_policy.py) | `bbx-guard/bbx-merge-probe-*` | 合并探测进程 | 退出删除临时对象库 | 中断可残留 | GC 仅收超过一小时的冷残留 |
| 宿主 · [验测](../boxes/worktree_occ/_verify.py) | `<cache_dir>/bbx-verify/` 工具链缓存、`<config_dir>/gate-slots/slot-*.lock` 分支门禁槽 | 进程共享缓存，门禁独占槽锁 | 门禁结束释锁 | 进程退出释锁，缓存不可写时用临时缓存 | 临时缓存随验测释放，共享缓存与锁文件跨批复用 |
| 宿主 · [热池](../boxes/codex_runner/daemon.py) | 池、线程、应用进程与配置根下的观测和诊断文件 | 池锁、`<config_dir>/app-hold.lock`、池实例和回合绑定 | 排空并收割进程组 | 孤儿进程持锁时保留沙箱 | `<config_dir>/pool-observer.json` 仅供观测，`<config_dir>/app-server.stderr.log` 与 `<config_dir>/pool-daemon.stderr.log` 限幅滚动 |
| 宿主 · [运行器](../boxes/codex_runner/runner.py) | 配置根下的 `turn-starts/*.json` 与 `codex-home/logs_2.sqlite*` | 离线 GC 依次非阻塞持有 `<config_dir>/.pool-launch.lock`、`<config_dir>/pool.lock`、`<config_dir>/app-hold.lock` | 仅收同名 `turn-stops/*.json` 证明停止且七项身份一致的启动记录 | 锁忙或身份不明时保留 | 主库、`-wal` 与 `-shm` 合计达到 128 MiB 时冷轮转，下次起池重建。永久保留 `<config_dir>/codex-home/sessions/`、`state_5.sqlite*` 与 `thread_history_1.sqlite*` |
| 宿主 · [只读咨询](../assembly/bbx_cli.py) | 缓存根下 `bbx-consults/consult_<UTC日期>_<随机串>.md` 与 `.md.partial` | 原子改名发布，以文件修改时间判冷 | 成功保留全文，失败保留已抢救正文 | 跳过在途临时文件、符号链接与热文件 | 全量 GC 仅收至少 14 天未改的归档常规文件，预览不建目录或锁 |
| 宿主 · [审查归档](../boxes/worktree_occ/) 与[队长通信](../boxes/agy_relay/__init__.py) | `bbx-reviews/inst_*`、配置根下 `<config_dir>/leads/` 绑定 | 实例、Codex 分支绑定键及绑定锁 | 保留报告和续接信息 | 热项、活跃项或忙锁跳过 | 仅收本仓封存实例至少 14 天未改的归档和绑定，复核锁文件，排除会话目录 |
| 事实账本 · [存储](../boxes/fact_ledger/storage.py) 与[索引](../boxes/fact_ledger/_index.py) | 按日 JSONL、`.keys-v2` | `<log_dir>/.events.lock` 串行追加，索引核验文件身份、偏移与尾锚 | 批写重放按命中日文件补刷后释锁 | 追加前处理残尾，缓存失效从原文重建 | 保留事实，禁止 GC 删账或改写 `.keys-v1` |
| 宿主 · [OCC](../boxes/worktree_occ/_locators.py) | `<config_dir>/context-leases/*.json` | 首次续读派发前登记开放租约 | 回合结算或 `ABORTED` | 停止未知保留 | [回滚](rollback.md)核验逐票停止证明 |
| 发布 · [构建器](../assembly/build_release.py) 与[发布器](../scripts/publish-release.sh) | 只读快照、插件链接与 `current` | 发布互斥、OCC 写入排空与池启动锁 | 切流冒烟通过后退役 | 失败时尝试恢复原链接 | 发布器保留 `current + prev + STABLE_RELEASES`，仓库 GC 不裁剪快照 |

**工作树归属**。仓外复用 `<workspace_root>/.worker-cwd`（`0700` 空目录）。虚拟片 `wt_real` 仅占位。读时核验 `.git/bbx/workspace_id` 与 `<workspace_root>/.bbx-workspace.json`，拒绝拷贝冲突。写时持策略锁复核。同盘搬家核对设备和 inode，执行 `git worktree repair` 并[更新路径](rollback.md)。

**永久保留边界**。仓库保留 `.git/bbx/.policy.lock`、`.git/bbx/merges/*.json`、`.git/bbx/merges/*.history` 及待恢复的 `.git/bbx/merges/.*.pending`。`.git/bbx/jobs/` 预留作业。全量 GC 先补 `.git/bbx/requests/<sha256>.json` 票据与 `.git/bbx/archive/run-names/` 名称索引，再将最近 20 批外封存结清的 `.git/bbx/runs/` 记录移入 `.git/bbx/archive/runs/`。父子封存后[标记快照](rollback.md)，已结委派从 `.git/bbx/delegations/` 移入 `.git/bbx/archive/delegations/`。配置根 `turn-stops/*.json` 永存各回合停止与未启动证明，逐票核验才可中止释租。

## 合入与收尾巡检

1. `bbx merge-main <repo> <branch> <verified_sha> --cleanup` 由[总装](../assembly/container.py)按回执实例清理，凭主干可达回执的 `parent_instance_id` 纳入子支，支持封存后重放。稳定干净的废批可回收遗留克隆，`.recast-*` 归档仅随回执列明的稳定批次回收。清理异常记诊断，合入回执仍有效。
2. 收尾用 `bbx gc <repo>` 干跑。仓库与配置根零 `O_CREAT`。策略锁内逐个非阻塞探测批次、切片与遗留图锁，即探即释。外部检查前释锁。核对 `warnings`、`refs`、`orphan_ref_buckets`、`runner` 与 `relay`，忙锁跳过。
3. [回收器](../boxes/worktree_occ/_gc.py)枚举 `refs/bbx/**`。活跃归属、符号引用、未接管且父支活跃的升级草稿归 `active`，已处置且对象匹配归 `disposed`。无主提交按分支或标签是否可达分入 `orphan_reachable` 或 `orphan_unreachable`。后两桶仅全量巡检可收，删除不可达引用前核实无需救回提交。
4. 人工确认（`force_ask`）后执行 `bbx gc <repo> --apply`。重新盘点，导入引用核对当前头或重铸记录中来源为 `imported_ref` 的旧头，按实际对象 ID 条件删引用，清理失效登记、干净无锁孤立子树、已结清的重建残留和空目录。核对实际删除清单并再次干跑。

**遗留清收**。`.git/bbx/jj/` 与 `.git/bbx/jj-locks/` 仅供清收。退役草稿按 `retired_workspace` 的原代次、基线与候选核验。跨哈希 `wt_real` 须指向同级非软链旧根。大小写别名按规范路径哈希匹配，`samefile` 证明 Git 公共目录同节点。无绑定搬迁须核对子树指针、原路径摘要、原仓消失及本仓反向登记。核验根、批次、切片、实例、代次、`wt-*` 与 `branch_jj` 的 Git 和 jj 双向指针、`expected_op_id`、终态与处置证明。归属不明、`JJ_OP_CONFLICT`、脏稿或越界保留整批。各根克隆清空才撤图和空目录，同实例共享 `jj/<inst>.json` 至全部结清。资源全无只归档，禁删旧根。

**队长绑定**。按规范主工作树路径和实例 ID 锁定单键，确认联系后原子写入会话与 `primary_key`。历史镜像须证明主键属于本仓封存实例，且 `binding_keys` 同含主键与文件名。持锁复核归属与冷期后删除。

**沙箱检查顺序**。CoW 与回合临时目录名含配置根真实路径摘要，仅由同配置的池证明失活，归属不明时保留。CoW 在 `.staging-cow-*` 内先锁住工作区父目录的 `<scratch>/.cow.lock` 再改名。回收先枚举两类目录。CoW 探锁并持有到删除，暂存目录须超过 60 秒。随后查询私有 `active_sandboxes`，排除排队、执行及 `DETACHING` 至收割结束的回合，删除前用 `samestat` 复核。池不在线时须池锁和应用持有锁均空闲才可判空，活性未知时两类沙箱全部保留。

## 有状态资源准入

1. 指定唯一创建方、域、受管根与命名规则，核对围栏。
2. 定义唯一身份、发布点与锁序，验证创建中不被回收。
3. 明确释放时机、责任方与幂等重入行为。
4. 模拟断连、退出与部分落盘，验证隔离、恢复与解封。
5. 验证枚举完整、干跑无创建、执行复核身份，列明永久项。
6. 分类磁盘状态，验证各稳定版双向读写与回放。
7. 更新归属表、契约与测试，运行静态门禁和入口冒烟。
