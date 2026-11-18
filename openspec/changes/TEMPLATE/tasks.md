# Black-Box Task Packet: <module-id>

## 0. 拓扑与路由元数据（Machine-Parsed Metadata — 缺失或未知值一律阻断）
- **Module ID**: `<module-id>`
- **Governance Mode**: `strict`
- **Approved Baseline (B0)**: `<40-char-sha>`
- **Coupling Profile**: `S=0, Ce=1, I=2`
- **Worker Tier**: `sol`
- **Review Policy**: `fast-gate`

## 1. 文件访问边界（Scope Guard — 门禁始终从固定提交 K 按模块独立读取）
### Allowed Files
- `<path/to/impl_file>`

### Protected Files
- `<path/to/public_contract_or_pipeline>`
- `<path/to/contract_test_file>`
- `openspec/**`
- `.agents/**`

## 2. 强制复用的灰盒公共能力（Shared Prelude）
- `<登记于 openspec/shared-prelude.md 的公共符号>`

## 3. 模块自检命令（Module Verification Gate — 由 verify-module.sh 从 K 提取并在隔离沙箱执行）
```bash
<module-unit-test-command>
```

## 4. 完整候选门禁命令（Full Candidate Gate — 由 prepare-candidate.sh 从 K 提取并在只读候选树执行）
```bash
<full-contract-and-integration-test-command>
```
