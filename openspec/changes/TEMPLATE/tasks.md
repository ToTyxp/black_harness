# Black-Box Task Packet: <module-id>

## 0. 拓扑与路由元数据（Schema v3 — 敏捷与严谨同构）
- **Schema-Version**: `3`
- **Mode**: `agile`
- **Module-ID**: `<module-id>`
- **Required-Modules**: `<module-id>`
- **Baseline-SHA**: `<40-char-sha>`
- **Coupling**: `S=0, Ce=1, I=2`
- **Squad**: `carbon+sol`
- **Review-Policy**: `squad-review`

## 1. 外紧内松路径边界（Protected Contracts 享有最高否决权）
### Allowed Scope
- `src/features/<module-id>/**`
- `tests/<module-id>/**`

### Protected Contracts
- `src/features/<module-id>/contract.*`
- `openspec/**`
- `.agents/**`

## 2. 强制复用的灰盒公共能力（Shared Prelude）
- `<登记于 openspec/shared-prelude.md 的公共符号>`

## 3. 模块自检命令（Module Verification Gate — 宿主在只读 Seatbelt 快照执行）
```bash
<module-smoke-or-contract-test-command>
```

## 4. 完整候选门禁命令（Full Candidate Gate — 严谨档 C_SHA 全量验收执行）
```bash
<full-contract-and-integration-test-command>
```
