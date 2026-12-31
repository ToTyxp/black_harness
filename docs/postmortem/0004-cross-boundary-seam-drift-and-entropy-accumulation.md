---
description: "排查盒内循环依赖、回执证据丢失或跨语言字段遗漏时，查阅重复维护规则导致契约漂移的原因与边界检查。"
kind: "postmortem"
---
# 0004 · 跨边界契约漂移与重复规则累积

## Executive summary

单测全绿时，`worktree_occ` 内仍有 12 个模块形成循环依赖，MCP 在序列化后按字节裁剪回执，压缩 `submit` 票据时丢失控制证据，Observer 手抄的 JavaScript 投影漏掉 Python 端的 3 个字段，空 `catch` 又吞掉查询错误。共同根因是各调用方独立维护同一规则，函数内延迟导入掩盖依赖环，散落的硬编码阈值和策略默认值掩盖配置缺项。单测分别验证模块能加载、普通大小的回执能解析、页面能渲染，跨盒导入检查也无法发现盒内依赖环、字节上限处的证据丢失和读写两端的字段差异。长期防线是扫描盒内依赖图和规则副本，由生产端在序列化前保证证据完整，用恰界、越界测试核对回执，再将真实落盘格式交给跨语言消费端验证。

## Guardrails

- [导入边界检查](../../scripts/checks/check_box_boundaries.py)用 Tarjan 算法识别盒内循环依赖，单独拒绝函数内延迟导入。[围栏回归测试](../../tests/suites.json#repo-fences)植入循环与延迟导入，核对报错模块和行号。
- [原语归属检查](../../scripts/checks/check_primitives_ssot.py)约束严格 JSON、原子写、路径和宿主环境的实现归属。[交接契约检查](../../scripts/checks/check_handoff_contracts.py)核对总装调用与端口签名，拒绝把强类型回执当字典重新校验。
- [回执契约测试](../../tests/suites.json#cli-and-protocol)把转义和末尾换行计入字节预算，验证票据去重保留额外字段。[MCP 入口测试](../../tests/suites.json#assembly-mcp-and-hooks)验证控制证据不完整时，即使子进程退出码为零也不能报告成功。
- 顶层 `bbx-observer/` 独立于两件套快照。[读取器测试](../../tests/suites.json#observer-node)检查数据归属与异常输入。`make check` 通过[跨语言总装测试](../../tests/suites.json#assembly-mcp-and-hooks)核对 Python 落盘事实与 Node.js 读取结果，防止两端各自通过单测却遗漏字段。[硬编码检查](../../scripts/checks/check_hardcoding_ssot.py)拒绝空 `catch` 和未经脱敏的诊断，折叠常量表达式以识别重复协议值，并拦截为必填策略项私设默认值的读取。
