# Agent Note: 把阅读量、原件覆盖和语义保真分开测量

Status: implemented

## Problem

只用编号判断是否漏稿，可能得到一份具有全部引文但看不到关键体验的报告。只统计模型正文也会漏算用户最终需要阅读的结构。

## Decision

[三路对照](../../../../benchmarks/panorama.mjs)以同一批原件和独立同类标记为准，分别统计完整正文、每组最早件正文、真实全景 Markdown 的非空白 Unicode 码点。直接去重不能从待测报告反推同类。重要编号映射到可见方向，但内容是否保留须另做独立语义评审。

## Alternatives considered

只比较模型 token 容易受分词和提示差异影响。只标记报告有无某个词会放过因果、条件或结局被改写的错误。

## Consequences

[验收口径](../../../../docs/iterations/2026-12-12-18-panorama-protocol.md)严格区分代理与真实用户。固定测试可脱网复算，不能宣称节省了相同比例的阅读时间。工程单元 014f959，依赖 e28cf9b。
