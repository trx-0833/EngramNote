"""`tests/prompteval/` 的本地 conftest —— **只做两件事**，不碰任何既有文件

1. 注册 `eval_record` marker（`pytest.ini` 开了 `--strict-markers`，
   未注册的 marker 会在**收集阶段**报错）；
2. 注册 `--run-record` 选项（record 用例的显式开关）。

⚠️ 本文件是**新增**的：`backend/pytest.ini` 与 `backend/tests/conftest.py` 都没有改
（D2 的文件所有权只包含新建文件）。如果哪天需要在这两处加东西 —— 停下，写进
`_agenttmp/ai-audit/IMPL-FINDINGS.md`，不要擅自扩权。

作用域说明：本 conftest 只覆盖 `tests/prompteval/` 下的用例。
`tests/test_prompteval_harness.py`（replay 门禁）**不使用** `eval_record` marker，
所以它不依赖本文件被加载 —— 单跑那条门禁命令不会因为"marker 没注册"而失败。
"""

from __future__ import annotations

import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--run-record",
        action="store_true",
        default=False,
        help="运行真调模型的 record 用例（会花钱；且必须先设 LLM_CACHE_ENABLED=false）",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "eval_record: 真调模型的 eval 录制用例（默认 skip，需 --run-record 或 ENGRAMNOTE_EVAL_RECORD=1）",
    )


@pytest.fixture(scope="session")
def run_record(request) -> bool:
    """session 级开关（`--run-record` 或环境变量）"""
    from .record_mode import record_enabled

    return bool(request.config.getoption("--run-record")) or record_enabled()
