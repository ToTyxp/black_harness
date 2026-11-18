# Black-Box Task Packet: <module-id>

## 0. 拓扑与路由元数据（Metadata）
- **Governance Mode**: `strict`  <!-- strict | explore -->
- **Approved Baseline (`B0`)**: `<40-char-sha>`
- **Contract Start (`K`)**: `<40-char-sha>`
- **Coupling Profile**: `S=0, Ce=1, I=2` -> **Worker Tier**: `sol` <!-- sol (gpt-6.2-sol xhigh ultrafast 1M) | astra (gpt-6.2-astra max 1M) -->

## 1. 文件访问边界（Scope Guard — 门禁始终从固定提交 K 读取本节）
### Allowed Files
- `<path/to/impl_file>`

### Protected Files
- `<path/to/public_contract_or_pipeline>`
- `<path/to/contract_test_file>`
- `openspec/**`
- `.agents/**`

## 2. 强制复用的灰盒公共能力（Shared Prelude）
- `<登记于 openspec/shared-prelude.md 的公共符号>`

## 3. 模块自检命令（Module Verification Gate）
```bash
<module-unit-test-command>
```

## 4. 完整候选门禁命令（Full Candidate Gate — 组装 C 后在只读源码树上运行）
```bash
<full-contract-and-integration-test-command>
```
