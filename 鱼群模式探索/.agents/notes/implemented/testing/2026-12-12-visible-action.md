# Agent Note: 用真实浏览器验证作品首个操作

Status: implemented

## Problem

模型说原型已完成，不能证明页面有内容或交互生效。

## Decision

用 playwright-core 驱动本机 Chrome，在隔离页面对 data-try 控件进行一次真实点击，检验前后可读文字与截图同时变化。页面脚本出错、跳转或无法操作不展示。

## Alternatives considered

只查 HTML 非空会放行占位稿。只看像素变化会把悬浮样式当成操作结果。

## Consequences

该条件会排除纯图形且没有状态文字的作品，因此要求软件原型把操作结果写给使用者。检查不负责判断语义、好看与否或全部流程。
