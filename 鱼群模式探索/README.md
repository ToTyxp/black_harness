# 鱼群模式探索（Isolated Exploration Workspace）

本工作区承载 BBX 仓库内**独立隔离**的高吞吐“鱼群”多智能体派遣范式探索、场景化确定性验证靶场（含 `@deepseek-ai/dsh`、极简异步微循环、MoonBit 目标语言靶场等）与原生轨迹工程实验。

## 定位与隔离边界

- **仓内托管、代码硬隔离**：已登记于根目录 [repo-layout.json](../repo-layout.json) 纳入 Git 版本管理，但与 BBX V10 四层主干（`vocab/`、`contracts/`、`boxes/`、`assembly/`）保持双向零导入依赖，由根目录 [scripts/checks/check_box_boundaries.py](../scripts/checks/check_box_boundaries.py) 静态强拦。
- **零发布污染**：三件套只读发布快照（`bbx-runtime` / `bbx-conductor` / `bbx-observer`）由 [assembly/build_release.py](../assembly/build_release.py) 按白名单导出并校验快照顶层集合，本工作区永不进入发布包。
- **独立迭代低摩擦**：仅修改本工作区文件时，[scripts/route_affected_tests.py](../scripts/route_affected_tests.py) 自动将其归类为隔离工作区变更，运行 `make check-fast` 即可完成围栏验证，不触发无关的 BBX 主干全量测试。

## 工作区目录

- [AGENTS.md](AGENTS.md)：本工作区专属工程规范、隔离红线、确定性底座与大模型划界规则及卫生约束
- [docs/2026-12-03-swarm-research.md](docs/2026-12-03-swarm-research.md)：初始调研基线（复制自根目录 `IDEAS.md` 的鱼群模式核心结论、MoonBit 靶场选型与完整调研报告）

## 核心探索方向速览

- **六大物理真相**：外部确定性验证漏斗防 `17.2x` 误差放大、Non-Thinking 反射档与前缀预热防 `40x` 延迟/`50x` 缓存踩踏、两拍法锁死 `FAIL_TO_PASS` 红灯断言、`<1s` 微探针 + APFS CoW 突破本机阿姆达尔瓶颈、`1-of-N` 择优即弃或脚本零交集预切避免合流雪崩、单层扁平扇出优化关键路径步数。
- **四大场景战术卡（S1–S4）**：`S1` 强反馈暴力试错（`1-of-N`）、`S2` 大范围只读撒网探路（`N-of-1`）、`S3` 探索性原型打样（`1-of-N` 人工择优）、`S4` 跨多文件机械杂活（`N-of-N` 脚本零交集）。
- **四项原生轨迹工程（T1–T4）**：`T1` $O(1)$ 防蠢硬熔断、`T2` 纯只读空管雷达、`T3` 事后对比蒸馏（*Trace2Skill* / *CODESKILL*）、`T4` 双轨帕累托靶场（`TTVG × 真实成本 × 脏代码率`）。

## 验证命令

在仓库根目录执行以下命令验证工作区布局与隔离围栏：

```bash
make check-fast
```
