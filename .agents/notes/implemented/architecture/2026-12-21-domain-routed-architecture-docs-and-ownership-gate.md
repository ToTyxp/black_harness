# 按域路由架构文档、自动生成真源清单与模块唯一认领门禁

Status: implemented

## Decision

现状架构文档拆分为薄总览 [docs/architecture.md](../../../../docs/architecture.md) 与四份按域子文档（归口 `docs/architecture/` 下各职责域），均受 [doc-budgets.json](../../../../doc-budgets.json) 行数与词数双预算约束，使开发与审查按改动域按需加载上下文并避免并行切片在同一长文处发生合流冲突。

代码与公开端口清单彻底消除手抄：`make gen` 调用 [gen_architecture_index.py](../../../../scripts/gen_architecture_index.py) 以纯 AST 静态解析（零运行时导入副作用）渲染真源清单。[check_architecture_docs.py](../../../../scripts/checks/check_architecture_docs.py) 在 `make check-fast` 中锁死固定章节顺序、总览路由表与域文档严格双射、`Domain`/`Owns`/`Contracts` 真实路径，以及生产模块跨域**唯一认领**硬围栏。

## Alternatives considered

- **维持单一长篇 `docs/architecture.md` 承载全仓细节**：局部开发会被迫吞入无关域背景，并行切片同步更新文档也极易在单文件产生合流冲突。
- **人工或大模型手动维护模块与 Port 清单**：拆分或退役时高频遗漏并制造断链；纯 AST 生成器配只读 `--check` 以零推理成本保同步。
- **仅拆域文档而不设模块唯一认领静态校验**：缺少 `Owns` 唯一性围栏很快会退化为多处半套重复描述或新模块无人认领。
