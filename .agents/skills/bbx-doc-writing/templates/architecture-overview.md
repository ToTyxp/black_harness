---
description: 查阅 BBX 四层依赖、各域职责和全局红线，定位跨域改动需要核对的契约。
kind: architecture-overview
---

# ARCHITECTURE — BBX 四层黑盒协同总览

## 1. 分层拓扑

说明依赖方向、唯一总装、公开契约与发布边界。图中区分运行依赖、发布关系和只读观测。

## 2. 按域路由

| 域文档 | 认领范围 | 核心接缝 | 阅读时机 |
| --- | --- | --- | --- |
| 域文档相对链接 | 独占职责 | 跨域交接顺序 | 触发阅读的改动 |

## 3. 代码真源清单（自动生成）

<!-- BEGIN GENERATED: bbx-architecture-index -->
<!-- END GENERATED: bbx-architecture-index -->

## 4. 全局架构红线

列出跨域不可破坏的依赖、权限、并发、交付与发布约束。具体状态转换链接到负责该契约的域文档。
