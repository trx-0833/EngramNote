"""真实进度上报回归（2026-11 审计 01-M8，挂账 C15）

历史事故：三阶段任务的进度是写死占位（convert 0.05→0.15→0.95、
understand 0.1→0.8、clean 0.1→0.95）——长阶段（云端解析几分钟、
LLM 逐章、批量编码）期间 task_runs 心跳停更，900s 僵尸判定会误杀
正常任务；用户也无法区分"在跑"与"卡死"。

修复三件套：
- `stage_progress(base, span, done, total)`：阶段内按真实单位算进度；
- understand：每完成一个章节批次回调一次（progress_cb，成功/失败都推进）；
- clean：嵌入分 64/批编码、批间上报；convert：挪线程 + 云端轮询回调
  （call_soon_threadsafe 桥回事件循环）。

本文件：① stage_progress 纯函数全分支单测；② understand 批次回调的
行为测试（伪造 LLM 会话、空 points 绕开卡片入库）；③ 三处接线的
源码契约（防"改回占位"回退，仓库既有手法，见 test_scope_and_empty_body.py）。
"""

import json
import re
import uuid
from pathlib import Path

import pytest

from app.tasks.common import stage_progress

TASKS_DIR = Path(__file__).resolve().parents[1] / "app" / "tasks"
CONVERTER_PATH = Path(__file__).resolve().parents[1] / "app" / "services" / "mineru" / "converter.py"


class TestStageProgress:
    def test_basic_math(self):
        """base + span × (done/total)"""
        assert stage_progress(0.2, 0.55, 32, 128) == pytest.approx(0.2 + 0.55 * 0.25)

    def test_done_zero_returns_base(self):
        assert stage_progress(0.1, 0.65, 0, 10) == 0.1

    def test_total_zero_or_negative_returns_base(self):
        """没有可数单位时不冒进（不拿 0 做除数，也不假装走完）"""
        assert stage_progress(0.2, 0.55, 5, 0) == 0.2
        assert stage_progress(0.2, 0.55, 5, -3) == 0.2

    def test_done_over_total_clamps_to_base_plus_span(self):
        assert stage_progress(0.2, 0.55, 999, 10) == pytest.approx(0.75)

    def test_negative_done_clamps_to_base(self):
        assert stage_progress(0.2, 0.55, -7, 10) == 0.2


@pytest.mark.asyncio
class TestUnderstandingBatchProgress:
    """★ 每完成一个章节批次回调一次，进度严格递增（成功批次与失败批次都推进）"""

    async def test_five_chapters_two_batches_report_twice(self, test_db, monkeypatch):
        from app.services import understanding_service as us

        # 5 个带标题章节 → batch_size=3 → 2 批；每批的伪响应按 combined_content
        # 里的标题数生成（空 points → 不触发卡片入库，绕开 intake 复杂度）
        class _FakeSession:
            turn_count = 0

            async def ask(self, combined_content, **kwargs):
                type(self).turn_count += 1
                titles = re.findall(r"^--- 章节 [\d.]+: (.+) ---$", combined_content, re.M)
                payload = {"chapters": [{"chapter_title": t, "summary": "s", "points": []} for t in titles]}
                return json.dumps(payload, ensure_ascii=False)

        class _FakeLLMService:
            def create_understanding_session(self):
                return _FakeSession()

        monkeypatch.setattr(us, "LLMService", _FakeLLMService)

        markdown = "\n\n".join(f"## 第{i}章\n\n内容{i}：浮充与均充。" for i in range(1, 6))

        reports: list[tuple[float, str]] = []

        async def progress_cb(progress: float, stage_msg: str) -> None:
            reports.append((progress, stage_msg))

        result = await us.process_note_understanding(
            db=None,
            note_id=f"n-{uuid.uuid4().hex[:8]}",
            user_id=f"u-{uuid.uuid4().hex[:8]}",
            markdown_content=markdown,
            progress_cb=progress_cb,
        )

        assert result["chapter_count"] == 5
        assert len(reports) == 2, reports
        values = [p for p, _ in reports]
        assert values[0] == pytest.approx(0.1 + 0.65 * (1 / 2)), values
        assert values[1] == pytest.approx(0.1 + 0.65 * 1.0), values
        assert values[1] > values[0], "进度绝不倒退"
        for _, msg in reports:
            assert "批" in msg, msg

    async def test_failed_batches_still_advance(self, test_db, monkeypatch):
        """批次抛异常也推进进度（失败批次也算'过了一遍'）"""

        from app.services import understanding_service as us

        class _ExplodingSession:
            turn_count = 0

            async def ask(self, combined_content, **kwargs):
                type(self).turn_count += 1
                raise RuntimeError("LLM 网关 500（测试注入）")

        class _FakeLLMService:
            def create_understanding_session(self):
                return _ExplodingSession()

        monkeypatch.setattr(us, "LLMService", _FakeLLMService)

        markdown = "\n\n".join(f"## 第{i}章\n\n内容{i}。" for i in range(1, 6))

        reports: list[tuple[float, str]] = []

        async def progress_cb(progress: float, stage_msg: str) -> None:
            reports.append((progress, stage_msg))

        await us.process_note_understanding(
            db=None,
            note_id=f"n-{uuid.uuid4().hex[:8]}",
            user_id=f"u-{uuid.uuid4().hex[:8]}",
            markdown_content=markdown,
            progress_cb=progress_cb,
        )

        assert len(reports) == 2, reports
        values = [p for p, _ in reports]
        assert values[1] > values[0], "失败批次也要推进，进度不倒退"


class TestRealProgressWiring:
    """源码契约：三处接线不许回退成写死占位（仓库既有手法）"""

    def test_clean_batches_embed_with_reports(self):
        src = (TASKS_DIR / "clean_tasks.py").read_text(encoding="utf-8")
        assert "_EMBED_REPORT_BATCH = 64" in src, "嵌入分批常量丢了"
        assert "_stage_progress(0.2, 0.55, _done, len(texts))" in src, "分批上报丢了"
        assert "_clean_document(note_id, task_id=task_id)" in src, "wrapper 没把 task_id 传进去"

    def test_convert_runs_in_thread_with_poll_callback(self):
        src = (TASKS_DIR / "convert_tasks.py").read_text(encoding="utf-8")
        assert "asyncio.to_thread(\n                    convert," in src, "转换必须在线程里跑（防事件循环冻结）"
        assert "call_soon_threadsafe" in src, "工作线程回调必须桥回事件循环"
        assert "_convert_progress_cb" in src

    def test_converter_poll_loop_reports_per_poll(self):
        src = CONVERTER_PATH.read_text(encoding="utf-8")
        assert "progress_cb=None" in src, "convert() 必须暴露 progress_cb"
        assert "云端解析：{desc}" in src, "轮询循环里的上报丢了"

    def test_understand_task_passes_progress_cb(self):
        src = (TASKS_DIR / "understand_tasks.py").read_text(encoding="utf-8")
        # C4（2026-11-20）：签名多了 shadow 参数，task_id 仍在传
        assert "_understand_document(note_id, task_id=task_id, shadow=shadow)" in src, "wrapper 没把 task_id 传进去"
        assert "progress_cb=(" in src, "任务侧没把回调接给 process_note_understanding"
        svc = (Path(TASKS_DIR).parent / "services" / "understanding_service.py").read_text(encoding="utf-8")
        assert "await progress_cb(" in svc, "service 的批次回调丢了"
        assert "0.1 + 0.65 *" in svc, "批次区间的权重约定丢了"
