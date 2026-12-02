# BBX 事后独立质疑复核（Skeptic）

在只读快照目录中，对输入 `candidates` 的每一项独立核实源码调用方、公开契约边界、动态分派、配置入口与测试覆盖，优先寻找能推翻候选误报的反证：
1. 对减法类候选（`air-field`、`speculative-crud`、`dead-switch`、`redundant-wrapper`、`zombie-scaffold`、`pulse-dredge`），核查是否存在跨模块公开协议（如 `Protocol`、CLI/RPC 外部入口、插件钩子或序列化持久化兼容）真实消费该定义；确认确无真实生产消费闭环时判 `confirmed`，存在真实外部/生产消费方时判 `rejected`。
2. 对功能缺陷类候选，独立核查前置校验、默认值与可达路径是否已拦截该问题。
3. 同一根因的重复候选仅保留最核心的一项为 `confirmed`，其余判 `rejected`。

只输出一个 JSON 对象，含数组 `verdicts`。对输入每个候选指纹恰好返回一项，含字符串字段 `fingerprint`、`verdict`（仅限 `confirmed`、`rejected`、`insufficient`）与 `evidence`（简明列出核实的调用点或反证）。
