# BBX (`codex-blackbox` V8.0)

原生 Antigravity 全局黑盒编队总控插件母仓：以 **单一敏捷内核 + 「主（`main`）→ 子（`feat/*`）→ 孙（`wt-*`）」三级分支隔离** 驱动 `Chief Architect` 与 `Carbon + Sol` 自治编队并行交付。

## 核心特性

- **三级分支零污染并行**：宿主机主目录稳留 `main` 支持多窗口并发；任务在独立子工作区收口，孙克隆步进提交自动线性重放回子分支，仅最终 `child-merge` 乐观纯快进合回 `main` 需人工确认。
- **清晰主控与工兵边界**：主控负责子分支立骨架、`≤ 2` 文件确定性微手术、活文档短路对账与 E2E 收口；复杂业务派发物理隔离 `--no-local` 编队，内置 `0.01s` 暂存门卫硬拦越界与 `> 2 MB` 大资产。
- **极简二态面板与按需审查**：常驻 `BBX Control` 侧车聚焦 `active / paused` 二态启停与模块总图；保留 `/bbx-plan-max` 单席手术刀审计划与人工二次确认 `Astra × Carbon` 双席盲审。

## 人工斜杠入口

| 命令 | 用途 | 入口 |
| :--- | :--- | :--- |
| **`/bbx-panel`** | 打开 `BBX Control` 面板（兼容口令「启动/打开 BBX」），切换 `pause / resume` 或触发 `scan` 巡检 | [SKILL.md](plugin/skills/bbx-panel/SKILL.md) · [bbx_ctl.py](plugin/scripts/bbx_ctl.py) |
| **`/bbx-plan-max`** | 按需唤醒只读 Astra 单席核验实施计划（`🔴 feasibility_gaps` + `🔵 horizon_tradeoffs`） | [SKILL.md](plugin/skills/bbx-plan-max/SKILL.md) · [codex-bridge.sh](plugin/runtime/codex-bridge.sh) |

## 模型继承机制

- **`bbx-squad-lead` 继承主会话模型**：规程中将隔离孙克隆的编队队长角色统称为「Carbon 队长」，但 Antigravity 自定义子智能体（`agents/*.md`）不支持在 Frontmatter 中锁定具体模型名，`invoke_subagent` 默认按 `Model: "inherit"` 继承主会话当前选中的模型（如 Carbon、Neon 等）。
- **非 Carbon 主控同样正常启动与派工**：底层编码与只读审查始终由桥接脚本固定调度后台常驻池中的 Codex Sol 与 Astra，不受主会话模型限制；差异仅在于 `bbx-squad-lead` 队长自身的派工组装与 diff 审验回合会消耗当前主会话所选模型的额度。

## 目录速查

- [ARCHITECTURE.md](ARCHITECTURE.md)：全局数据流、10 大黑盒职责边界表与 5 条全局红线
- `plugin/`：随快照发布的规则（`GEMINI.md` / `WORKFLOWS.md` / `REPO_HYGIENE.md`）、统一安全围栏（`guards/`）、运行库（`runtime/`）、脚本（`scripts/`）、协议（`schemas/`）与侧车（`sidecars/`）
- `scripts/`：全量对抗自检 [selftest-v6.sh](scripts/selftest-v6.sh)、全流程抓包合规审计 [bbx-capture-audit.py](scripts/bbx-capture-audit.py)（含透明包装器 [capture-codex-wrapper](scripts/capture-codex-wrapper)）、只读快照发布器 [publish-plugin-release.sh](scripts/publish-plugin-release.sh) 与桌面切换器安装脚本
- `tests/`：Python 单元与契约回归测试套件

## 常用验证与发布

```bash
# 1. 运行全量单元测试、隔离沙箱端到端自检与全流程抓包合规审计
python3 -B -m unittest discover -s tests -p "test_*.py"
sh ./scripts/selftest-v6.sh --plugin-root ./plugin
python3 -B ./scripts/bbx-capture-audit.py rehearse --plugin-root ./plugin

# 2. 子分支验收获批合入 main 后，导出只读快照并原子热切换全局插件
./scripts/publish-plugin-release.sh --enable-timer
```
