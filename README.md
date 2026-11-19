# BBX (`black_harness` / `codex-blackbox` V7.0) — 双模自治编队与强类型黑盒母仓

本仓库是原生 Antigravity 全局插件 **`codex-blackbox`** 的源码与对抗自检母仓，实现：

1. **双模同构（新项目默认 `agile` 敏捷 MVP 档 + `strict` 严谨契约封板档）**：
   - **三层全域编队解耦**：主对话 `Chief Carbon` 仅管全局地图与最终合流；具体编码切片交由原生子代理 **`bbx-squad-lead`（`Carbon` 队长 + `Sol` 编码手）** 在 `--no-local` 物理隔离克隆内自治闭环。
   - **极速线性原子历史 + 按错留测**：内置步进库 `0.01s` 本地钩子与宿主隔离区单 OID 解包复核，强制三行微卡片正文（`Intent / Approach / Verify`）与独立代理 Git 身份，废除单提交压扁；敏捷模式下剔除凑数废话测试，仅将提交前或审查中真实捕获过报错的最小回归用例沉淀入 `tests/`。
   - **强类型跨智能体协议（零魔法字节硬编码）**：基于 `plugin/schemas/{dispatch,receipt}.schema.json`（传仓内冻结路径指针 + 静态 `AGENTS.md` 置顶命中前缀缓存 + 原生 `codex --output-schema` 强约束实测读数）。
2. **人机命令分家 + 常驻 `BBX Control` 面板**：输入框敲 `/bbx` 仅保留 **3 个人工特勤入口**（立项、派工、验票全部沉入内部子代理与 `plugin/runtime/`）：

| 斜杠命令 | 职责定位 | 核心入口 |
| :--- | :--- | :--- |
| **`/bbx-panel`** | 打开实时控制台；支持 `agile / strict` 双向切档主干对齐、`pause / resume / scan` 与候选批准 | [SKILL.md](plugin/skills/bbx-panel/SKILL.md) · [bbx_ctl.py](plugin/scripts/bbx_ctl.py) |
| **`/bbx-plan-max`** | 显式唤醒只读 `GPT-6.2 Astra Max (1M)` 终审实施计划 P0/P1 阻断项 | [SKILL.md](plugin/skills/bbx-plan-max/SKILL.md) · [codex-bridge.sh](plugin/runtime/codex-bridge.sh) |
| **`/bbx-doctor`** | 读取本地 `0600` 异常工单原现场，在母仓修复自检并追加 `RESOLVE` 发布新快照 | [SKILL.md](plugin/skills/bbx-doctor/SKILL.md) · [resolve_ticket.py](plugin/scripts/resolve_ticket.py) |

## 验证与发布只读快照

```bash
python3 -m unittest discover -s tests -v
./scripts/selftest-v6.sh --plugin-root ./plugin
./scripts/publish-plugin-release.sh --enable-timer
```
