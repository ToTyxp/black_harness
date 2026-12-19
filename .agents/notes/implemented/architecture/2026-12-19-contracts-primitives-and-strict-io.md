# 单向原语底座、严格 JSON 与原子落盘门禁

Status: implemented

## Decision

在维持四层单向拓扑且不新增顶层目录的前提下，`contracts/primitives/` 作为单向原语底座，与外层领域契约和策略定义物理隔离。准入遵循三条规则：仅收纳至少两个跨盒或跨层调用方共用的确定性原语；仅允许导入标准库、`vocab/` 与子包自身，由 `scripts/checks/check_box_boundaries.py` 禁止反向导入外层契约或上层模块；底座接管的能力由 `scripts/checks/check_primitives_ssot.py` 强制单一所有权。

`contracts/primitives/json_strict.py` 是全仓生产代码唯一允许导入标准库 JSON 的模块，统一拒绝重复键、非有限浮点数、溢出数值与非法 UTF-8 字节，并锁定编码禁止输出 `NaN` 与 `Infinity`。`contracts/primitives/atomic_io.py` 统一同目录临时文件写入、文件与父目录 `fsync`、原子替换及恒定 inode 旁路文件锁，消除原地截断覆写与缺少刷盘的临时写实现。`contracts/primitives/schema.py` 收口跨策略共用的键集与非空无空字节字符串校验。

`assembly/bbx_mcp.py` 对常规成功回执执行 `loads_strict` 对象校验，对超过 `1 MiB` 的内存映射回执执行常数内存整包严格语法、每层重复键、有限数与零尾随字节扫描，任何违例均降级为 `ok=False` 与 `evidence_incomplete=True`，同时保留票据紧凑身份与完整 `request_id`。`assembly/build_release.py` 对含 `agy_relay` 的六个运行态黑盒、发布三件套及目标快照自带的三份策略契约执行统一校验，拒绝缺少现行组件或策略不合规的旧快照发布与回滚。

## Alternatives considered

- 新增第五个顶层工具目录会破坏四层单向拓扑与打包布局边界，且容易失去契约层准入约束而退化为杂物桶。
- 在各黑盒与总装模块分别维护 JSON 钩子或手写临时文件替换，无法防止漏加重复键校验、漏掉 `allow_nan=False` 或遗漏目录 `fsync`。
- 对超过 `1 MiB` 的 MCP 回执仅按标点跳读顶层字段，会让未选字段中的非有限数、深层重复键或尾随垃圾绕过协议边界。
