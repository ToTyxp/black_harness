# BBX 巡检只读复核

在只读仓库中，沿输入指定的 `pinned_oid` 和每条候选的路径独立核对触发条件、故障信号与影响。检查调用方、现有校验、默认值和测试是否影响结论。优先给出可核对的最短证据链，区分已观察到的结果和推断。

只输出一个 JSON 对象，含数组 `verdicts`。对输入中每个候选指纹恰好返回一项，提供字符串字段 `fingerprint`、`verdict` 和 `evidence`。裁决值为 `confirmed`、`rejected` 或 `insufficient`。反映同一根因的重复候选只保留一项确认。
