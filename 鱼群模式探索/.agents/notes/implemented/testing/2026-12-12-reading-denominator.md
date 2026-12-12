# Agent Note: 离线对照与预览共用有效阅读量判定

Status: implemented

## Problem

仅有 U+0085 的原稿能通过一般字符串去空白检查。按 Unicode 非空白码点计数后分母为零，离线对照曾将负无穷的压缩率序列化为 null，预览会明确拒绝。

## Decision

[离线统计](../../../../benchmarks/panorama.mjs)逐题调用公开的 previewReading。单题没有可读码点时整批失败，标准输出保持为空。有有效分母时按总码点数计算总体压缩率。

## Alternatives considered

改成零或略过该题都会改变对照组。复制一份空白规则会再次造成口径分叉。

## Consequences

[回归用例](../../../../tests/panorama-metrics.test.mjs)覆盖单题和混合题集。十题有效输入的完整输出与已审基线 23dedfd 逐字一致。
