# 内存导出预览

Status: proposed

## Proposal

旧导出器已退役，现有渲染接口只返回内存字节，测试确认不写文件且不触发目录监听器。这满足[旧预览否决记录](../../rejected/feature/2026-04-05-export-preview.md)的唯一重启前提。提议在用户确认前显示内存预览，确认后才导出。预览功能尚未获批。

预览沿用[报表短标题](../../implemented/simplification/2026-01-04-report-label.md)。历史流水号缺口的解释见[旧账本切换窗口](../../implemented/process/2026-02-10-ledger-cutover.md)。预览不改变发布时的代际令牌规则。

## Alternatives considered

写临时文件再删除仍会触发目录监听器。直接导出无法让用户在落盘前核对内容。
