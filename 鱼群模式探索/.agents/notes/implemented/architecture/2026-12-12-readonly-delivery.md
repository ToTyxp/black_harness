# Agent Note: 宿主查稿和等稿只读交付回执

Status: implemented

## Problem

独立验收在普通沙箱执行 wait 时，对 control.sock 的连接收到 EPERM。只看新作品也要走控制命令，打断了使用。

## Decision

会话按状态变化原子替换本地 delivery.json，status 和 wait 不连接套接字，不重置进程空闲计时。wait 仅在命令存活期间通过文件状态获取变化，返回一份完整回执。

## Alternatives considered

fs.watch 在同一环境报 EMFILE，放开后成功。选择单一路径 watchFile，按统一策略间隔检查。写入命令继续走原有平台权限和进程接口。

## Consequences

普通读取在受限环境中通过，控制权限没有变化。位置序号仅用于同一挂载。旧进程未生成这种回执，重新挂载后可用。
