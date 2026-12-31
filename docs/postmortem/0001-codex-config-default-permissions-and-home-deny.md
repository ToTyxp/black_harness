---
description: "排查 Codex 只读回合启动失败时，查阅默认权限配置缺失与拒绝规则误拦可执行文件符号链接的根因及回归测试。"
kind: "postmortem"
---
# 0001 · P0 Codex 权限配置与可执行文件路径拒绝

## Executive summary

真实环境中的 `bbx exec` 无法完成只读 Codex 回合，原因有两个。`boxes/codex_runner/home.py` 为隔离的 `CODEX_HOME` 写出命名权限配置，却漏掉顶层 `default_permissions`，codex-cli 0.172.0 加载工作区要求时返回 `failed to load workspace requirements: invalid input parameter`。`boxes/security_guard/policy.py` 与 `boxes/codex_runner/home.py` 还把整个 `~/.codex` 目录写入拒绝规则，导致沙箱内的 `execvp` 无法执行 `~/.local/bin/codex`，因为该符号链接解析到 `~/.codex/packages/standalone/current/bin/codex`。运行器测试用临时路径下的 `FAKE_CODEX` 模拟应用服务器的 RPC 应答，装配冒烟也使用测试桩，两者均未运行真实 Codex 的权限配置加载器，也未通过该安装链接启动。回归测试现在检查实际生成的 TOML、拒绝路径集合和装配后的 CLI 配置。

## Guardrails

- 运行器契约用独立安装的目录布局构造 `codex` 符号链接，解析隔离配置并断言顶层 `default_permissions` 为 `bbx_readonly`。即使传入拒绝集合包含链接或目标的祖先目录，生成的规则也会剔除这些祖先，同时保留对凭据和敏感配置的拒绝。[运行器契约测试](../../tests/suites.json#codex-runner)
- 安全守卫契约断言拒绝集合保留 Codex 凭据文件和敏感配置路径，并排除整个 `~/.codex` 目录。[安全守卫契约测试](../../tests/suites.json#security-guard)
- 发布快照冒烟经 `bbx exec --sandbox readonly` 触发热池，直接读取生成的 TOML，核验顶层权限选择、凭据路径的拒绝和 `~/.codex` 整目录规则的缺席。[发布快照装配冒烟测试](../../tests/suites.json#assembly-release-smoke)
