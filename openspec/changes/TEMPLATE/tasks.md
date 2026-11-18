# Black-Box Task Packet: <change-id>

> 执行前请先阅读根目录 `AGENTS.md` 与 `openspec/shared-prelude.md`。

## 1. 文件访问边界（Scope Guard）
### Allowed Files (Write Whitelist — 仅允许修改以下黑箱实现文件)
- `<path/to/impl_file>`

### Protected Files (Read-Only — 严禁修改契约、测试与规格)
- `<path/to/contract_or_interface_file>`
- `<path/to/contract_test_file>`
- `openspec/**`

## 2. 强制复用的公共能力（Shared Prelude）
- `<列出必须直接调用的已有函数/成熟库，防止私自造轮子>`

## 3. 任务清单（Implementation Checklist）
- [ ] 阅读上述 Protected Files 中的接口签名与红灯契约测试，明确输入输出边界
- [ ] 在 Allowed Files 中替换 `TODO(codex)` 桩代码，实现最小精简逻辑（严守 `AGENTS.md` 反冗余铁律）
- [ ] 运行下方验收命令确保所有契约测试变绿（Green），且无多余死代码或调试输出

## 4. 契约验收命令（Verification Gate）
```bash
# 替换为当前项目的测试与类型检查命令
<test-command>
```
