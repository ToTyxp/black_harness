# 基于 Archify v3.3.4 的独立只读黑盒架构地图

Status: archived

归档说明：事后离线治理与架构图谱已整体剥离出本仓并由独立项目接管，现行设计见 .agents/notes/implemented/architecture/2026-12-07-strip-posthoc-and-force-ask-merge.md。

## Decision

BBX V10 新增独立事后黑盒 `boxes/arch_atlas/` 与极薄能力接缝 `contracts/atlas_contract.py`（`AtlasPort`），在总装根 `assembly/steward_cli.py` 注入到 `boxes/posthoc_steward/` 统一事后状态机，并随 `assembly/build_release.py` 打入 `bbx-steward` 只读快照，由 `scripts/checks/check_box_boundaries.py` 静态禁止主流程底座及其他黑盒导入该模块。

`boxes/arch_atlas/` 在私有目录 `boxes/arch_atlas/vendor/archify/` 托管上游 `tt-a1i/archify` v3.3.4（Apache-2.0）传递依赖最小闭环，在协议层将其语义改装为面向“黑盒暴露接口合理性与拓扑合理性”的审计地图：通过 Python AST 展开公开类/协议方法签名、识别 CLI/侧车路由入口、解析 TS/JS 导出导入及非支持语言路径哈希，产出排除内部实现与行号的结构指纹，确保黑盒内部改动 0 Token 跳过；目标仓存在 `scripts/checks/check_box_boundaries.py` 时以只读子进程委托采集自有边界违规，保持事后黑盒与目标仓门禁彻底解耦。

增量模型评审在仓外状态目录按模块指纹缓存评注（`ATLAS_REVIEWS_FILE`），仅对未评或边界变动模块调用无头 `bbx exec --sandbox readonly` 输出轻量结构化评注并由确定性构建器合并进 Archify IR，离线模式或模型失败时自动回退为 0 Token 确定性实证图并在恢复在线后由独立到期条件补评。每版产物写入版本目录后单次原子切换发布清单（`ATLAS_CURRENT_MANIFEST`），前端 `boxes/observer_ui/` 保持永久零写接口：校验注册表启用态与清单版本号，在窄侧栏展示体检摘要并经独立高缓冲原始 UTF-8 通道在无 `allow-same-origin` 的 `sandbox="allow-scripts"` 浮层中渲染完整架构图与增量对比图。

## Alternatives considered

- **深度 Fork 并魔改 Archify 渲染引擎模板与 Schema**：因上游 v3.3.4 已原生提供 `layout.mode: "auto"`、`components[].explanation`、`compare architecture` 与 `feedback_links: false`，协议层语义映射即可满足黑盒接口与拓扑审视需求，避免背负近两兆渲染引擎长期魔改税而否决。
- **将 BBX 四层边界规则抽入 `contracts/` 供静态门禁与 `arch_atlas` 共享**：因 `contracts/` 随 `bbx-runtime` 分发，将单仓静态门禁规则塞入运行时契约平面会反向耦合事后与底座，改用与 `doc_archiver.py` 一致的只读子进程委托模式以实现 0-day 通用与零双份漂移。
- **让增量模型直接重写整份 Archify JSON IR 或把生成按钮放进 `observer_ui`**：前者易在坐标与源码行号证据上产生幻觉退化，后者违背前端永久只读红线，故收敛为确定性生成骨架加按模块结构化评注补丁，前端仅提供复制 `bbx-steward atlas` 命令。
