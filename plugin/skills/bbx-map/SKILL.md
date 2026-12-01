---
name: bbx-map
description: >-
  当用户输入 /bbx-map，或口头要求诊断、刷新或升级旧仓黑盒地图时使用此技能。
---

# BBX 黑盒地图（`/bbx-map`）

1. 将 `<workspace>` 替换为当前工作区根目录，先诊断真实代码拓扑、公开接口表和文档漂移。

   ```bash
   python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py atlas "<workspace>" --diagnose
   ```

   兼容旧版诊断输出，按工作区实际路径核对 `docs/architecture.md`、根 `ARCHITECTURE.md` 和 `openspec/atlas.md` 的存在情况。旧版仅识别根文件时，用诊断给出的真实拓扑和公开接口对照 `docs/architecture.md` 判断漂移。

2. 若缺少 `docs/architecture.md`、存在上述旧文件、发现 `unmapped` 模块或失效条目，先说明拟同步的模块职责、接口和迁移清理范围，以不挂 `(Recommended)` 的提问等待用户明确确认。获准后直接在当前工作区原地同步精简的 `docs/architecture.md`（不建子工作区、不自动 `git commit`），迁入仍有效的职责边界，用实际公开入口校准接口表并清理失效登记。更新仓内引用后删除已迁移的旧根 `ARCHITECTURE.md` 和旧版 `openspec/atlas.md`，保持唯一现状架构宿主。地图无漂移时直接刷新。
3. 对 `<workspace>` 强刷标签并渲染地图。

   ```bash
   python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py atlas "<workspace>" --refresh
   python3 -B ~/.gemini/config/plugins/codex-blackbox/scripts/bbx_ctl.py render-ui \
     --workspace "<workspace>" \
     --inline-out "<Artifact Directory Path>/scratch/bbx_map_summary.html" \
     --pane-out "<Artifact Directory Path>/scratch/bbx_map.html"
   ```

4. 用 `read_file` 读取 `--pane-out` 生成的地图快照，再用 `write_file` 将其注册为 `<Artifact Directory Path>/bbx_map.html`（`ArtifactMetadata: {UserFacing: true, RequestFeedback: false}`）。在回复中用 `<agent-embed src="file:///<Artifact Directory Path>/bbx_map.html"></agent-embed>` 内嵌互动地图。
