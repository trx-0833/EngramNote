"""record 模式的开关判定（**默认关闭**）

record 会**真花钱**（每次全量 60–120 次模型调用，审计 §6.5 D2 的估算），
所以它必须显式打开，两种等价方式：

```powershell
# 1) 环境变量（CLI 与 pytest 都适用）
$env:LLM_CACHE_ENABLED = "false"      # record 必须关缓存（硬要求）
$env:ENGRAMNOTE_EVAL_RECORD = "1"
python -m pytest tests/prompteval -q

# 2) pytest 选项
python -m pytest tests/prompteval -q --run-record
```

`--run-record` 由 `tests/prompteval/conftest.py` 注册；`sys.argv` 判定是它的兜底
（两种写法判定同一件事，避免"我设了开关却没生效"这种假象）。
"""

from __future__ import annotations

import os
import sys

#: 打开 record 的环境变量
ENV_FLAG = "ENGRAMNOTE_EVAL_RECORD"

#: pytest 选项
CLI_FLAG = "--run-record"


def record_enabled() -> bool:
    """本次进程是否显式要求 record"""
    if os.environ.get(ENV_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    return CLI_FLAG in sys.argv


def skip_reason() -> str:
    return (
        "record 用例默认跳过（真调模型会花钱）。显式打开："
        f"`{ENV_FLAG}=1` 或 `--run-record`，并且必须先设 `LLM_CACHE_ENABLED=false`。"
    )
