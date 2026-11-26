"""归档包：**不被任何生产代码导入**的历史服务

判据、结论去向与复活配方见同目录的 `README.md`。

⚠️ 本包刻意**不**出现在 `pyproject.toml` 的 `[tool.setuptools] packages` 里：
归档代码不随发行包分发，但仍留在源码树中可读、可 diff、可按配方复活。

保留 `__init__.py` 的唯一理由是让 `python -c "import app.services._archive.x"`
可用 —— 复活前先证明它还能导入，比"直接 git mv 回去再看"少一次回滚。
"""
