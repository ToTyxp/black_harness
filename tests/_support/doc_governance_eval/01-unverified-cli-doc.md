# 找出最长的 Python 注释

在仓库根目录运行旧工具 `scripts/audit_comments.py`。工具默认只扫描独立注释，输出 JSON，最短收录长度为 3 行。

```bash
python3 -B scripts/audit_comments.py --paths tests/_support/doc_governance_eval/03-python-comments-sample.py --limit-blocks 5
```

若使用当前入口，可直接执行以下命令获取同一结果。

```bash
python3 -B scripts/scan_long_comments.py --paths tests/_support/doc_governance_eval/03-python-comments-sample.py --limit-blocks 5
```

评审需要一份最多五项的 JSON 数组，按非空正文行数降序列出指定文件中的独立注释和文档字符串。只收录至少六行的块。工具只读，候选项由审稿人逐条判断。
