# 导出前预览

Status: rejected

## Decision

旧导出器只暴露写文件接口，预览会产生真实文件，因此否决预览。唯一重启前提是提供无副作用的内存渲染接口。该记录不含其他约束。

## Alternatives considered

写临时文件再删除仍会触发目录监听器，因而沿用直接导出。
