---
name: bbx-patrol
description: >-
  当用户输入 /bbx-patrol 或明确要求运行 BBX 巡检、查看巡检草稿或管理仓库定时巡检时使用。
---

# BBX 仓库巡检

使用全局插件入口 `~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py`。将 `<repo>` 换成目标 Git 仓库路径。CLI 返回 JSON。

```text
python3 -B ~/.gemini/config/plugins/codex-blackbox/runtime/bbx.py patrol <repo> run
```

- 运行巡检可传 `--focus <范围>`、`--effort <档位>` 与 `--model <模型>`。巡检在固定提交上运行，每个提交有一轮预算。若没有有效测试或所选脚本全部出错且预算仍有余量，可在同一会话补交一次。
- `list` 列出草稿与处理状态。可用 `--status VERIFIED_DRAFT` 查看待处理草稿。
- `show --issue <ID>` 查看问题正文、定位与当前状态。
- `dismiss --issue <ID> --reason <理由> [--note <说明>] [--ttl-days <天数>]` 关闭草稿并抑制同一规则和文件内容的重复发现。默认抑制 30 天。
- `handoff --issue <ID> [--note <目标>]` 导出可交给 `bbx.py batch-init --slices-file` 的修复切片。切片的验收命令指向需新增的离线回归测试。
- `publish --issue <ID> --github-repo <owner/repo>` 发布一条草稿。先用 `show` 展示草稿内容与目的仓库，由人工确认执行。Autopilot 开启时仍需人工确认。
- `schedule --status` 查看仓库配置的定时巡检。
- `schedule --enable --calendar '{"Hour":4,"Minute":30}'` 在当前用户的 launchd 中启用巡检，按本地时间运行。可传多个日历条件的 JSON 数组。
- `schedule --disable` 停用该仓库的巡检。

定时巡检遇到仓库暂停、代理离线、冷却期或草稿篮满时会跳过。仅连续两次出现相同断言差异或同阶段目标进程异常，并经固定提交上的只读复核确认，才会收录问题草稿。
