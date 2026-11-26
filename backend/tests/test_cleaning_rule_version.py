# -*- coding: utf-8 -*-
"""C2 · 清洗规则版本戳（`CLEAN_RULES_VERSION` + `note_versions.clean_rules_version`）
================================================================================

## 这一组为什么存在

`docs/ai-audit-2026-11.md` §6.4 的 C2 是 C3（存量 37 篇重跑）的**硬前置**：

> 无版本戳的重跑在 `auto_clean` 只留 10 个槽位（`version_service.py:47`）里
> 会互相覆盖，回滚时不知道回滚到哪版。

所以本文件钉三件事（对应用户派单里的 ①②③）：

1. 常量存在、是正整数串、取值口径与 `prompts.PROMPT_VERSIONS` 同源；
2. `source=auto_clean` 的快照**带**版本戳；
3. `source=user_edit` 的快照**不写**这一列（那是用户编辑，与规则无关）。

另外两条是本文件自己加的，理由都是"没有它们，①②③ 只能证明'有个字段'"：

4. **行为指纹**：规则的可观测输出 + 统计键一起哈希。改了规则却忘了升版 ⇒ 当场红
   （手法来自 `tests/test_prompt_golden.py`；`prompts.py:1459-1467` 说的
   "手工维护的代价是可能忘记改，这一条由测试兜住"就是它）；
5. **戳的是'产出这份快照的版本'而不是'本次运行的版本'**：链条在
   `clean_tasks._create_auto_clean_version` 与 `producing_rules_version()` 之间
   错一格，回滚时就会选错版本，而这种错**不会报错**。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest

from app.services import cleaning_service
from app.services.cleaning_service import (
    CLEAN_RULES_VERSION,
    LEGACY_CLEAN_RULES_VERSION,
    clean_rules,
    current_rules_version,
    producing_rules_version,
    rules_version_label,
)


def switches(*, heading: bool = True, formula: bool = False, spacing: bool = True):
    return SimpleNamespace(
        clean_normalize_heading_levels=heading,
        clean_simplify_formula=formula,
        clean_normalize_spacing=spacing,
    )


# ============================================================
# 1 · 常量本身：存在、是正整数串、不带字母后缀
# ============================================================


class TestRulesVersionConstant:
    def test_constant_exists_and_is_positive_integer_string(self):
        assert isinstance(CLEAN_RULES_VERSION, str), "版本必须是字符串（列类型 String(32)）"
        assert CLEAN_RULES_VERSION.isdigit(), f"必须是正整数串，实际 {CLEAN_RULES_VERSION!r}"
        assert int(CLEAN_RULES_VERSION) >= 1
        # `"2a"` / `"2.1"` 会分裂出第二套排序规则（prompts.py:1469-1472 同一口径）
        assert not any(ch.isalpha() for ch in CLEAN_RULES_VERSION)
        assert "." not in CLEAN_RULES_VERSION

    def test_legacy_version_is_exactly_one(self):
        """v1 = C1 之前的规则（隐式）。**不许**跟着当前版本一起动"""
        assert LEGACY_CLEAN_RULES_VERSION == "1"

    def test_current_version_is_not_the_legacy_one(self):
        """C1 改了三处判据 ⇒ 现在**不可能**还是 v1（否则这一列毫无信息量）"""
        assert current_rules_version() != LEGACY_CLEAN_RULES_VERSION
        assert int(current_rules_version()) > int(LEGACY_CLEAN_RULES_VERSION)

    def test_current_rules_version_reads_module_attribute_live(self, monkeypatch):
        """纯函数必须**每次**读模块属性，不能 import 时冻结

        `from ... import CLEAN_RULES_VERSION` 会把旧值钉在调用方模块里
        （本仓库 `_reset_db_singletons` 那一族缺陷同源）。C3 脚本与将来的报表
        都读这个函数，冻结值会让它们对不上库里的戳。
        """
        monkeypatch.setattr(cleaning_service, "CLEAN_RULES_VERSION", "99")
        assert current_rules_version() == "99"

    def test_labels_cover_both_versions_and_unknown(self):
        assert "v1" in rules_version_label(LEGACY_CLEAN_RULES_VERSION)
        assert f"v{CLEAN_RULES_VERSION}" in rules_version_label(CLEAN_RULES_VERSION)
        # NULL 如实说明，不猜（与 cost 记 NULL 而不是 0 同一条原则）
        assert "NULL" in rules_version_label(None)
        # 未登记的新版本照原样打印，而不是吞掉
        assert "v7" in rules_version_label("7")


# ============================================================
# 2 · 行为指纹：规则变了但版本没升 ⇒ 红
# ============================================================

#: 覆盖全部改写类规则 + 减法规则的最小样本（每行都钉着一个判据）
_GOLDEN_INPUT = "\n".join(
    [
        "# 35kV/10kV 配电装置运行技术标准",  # 数字+单位不当章节号（C1 ①）
        "## 1 范围",
        "## 1.1 总则",  # 该升层
        "### 1. 热量平衡方程",  # 降层护栏（挂在一、下）
        "正文行带尾空白   ",  # 行尾空白（C1 ③）
        "电压 220 kV 与  10  台机组",  # 行内多余空格
        r"用 `$a \times b$` 表示乘法，而 $3 \cdot 4$ 可以算。",  # 行内代码（C1 ②）
        "```",
        "code  with   spaces   ",
        "```",
        "",
        "",
        "尾段。",
    ]
)

#: 2 表示"规则集 v2"。⚠️ 改判据就必须同时升 `CLEAN_RULES_VERSION` 并更新这里
_GOLDEN_FINGERPRINT = "410224c54ef861bf"


def _fingerprint(text: str, stats: dict) -> str:
    payload = text + "\n" + json.dumps(stats, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class TestRulesBehaviourFingerprint:
    def test_rules_output_fingerprint_matches_version(self):
        """规则的可观测输出（正文 + 统计键）变了，就必须升版本

        失败时的处置只有两条，**没有第三条**：
        1. 这次改动不该改变行为 ⇒ 回退实现；
        2. 确实改了行为 ⇒ 把 `CLEAN_RULES_VERSION` +1、更新本文件里的指纹，
           并在 `docs/` 里记一句"vN 改了什么"（版本号是给人读的，见常量处）。

        ⚠️ 不要只更新指纹不升版本：那等于把"规则会变"这件事藏起来，
        而 C2 的全部意义就是**事后能说出这篇产物是哪套规则产的**。
        """
        out, stats = clean_rules(_GOLDEN_INPUT, settings_override=switches(formula=True))
        got = _fingerprint(out, stats)
        assert got == _GOLDEN_FINGERPRINT, (
            "清洗规则的可观测输出变了（指纹 "
            f"{_GOLDEN_FINGERPRINT} → {got}）。\n"
            "若这是有意的行为改动：升 `cleaning_service.CLEAN_RULES_VERSION`，"
            "再把本文件的 `_GOLDEN_FINGERPRINT` 更新为新值，并在文档里记一句。\n"
            f"当前输出：\n{out}\n统计：{stats}"
        )


# ============================================================
# 3 · `producing_rules_version`：没戳的历史产物 = v1（强证据，不是猜测）
# ============================================================


class TestProducingRulesVersion:
    @pytest.mark.parametrize(
        "meta", [None, {}, {"clean_rules_version": None}, {"clean_rules_version": ""}, {"other": 1}]
    )
    def test_no_stamp_means_legacy(self, meta):
        assert producing_rules_version(meta) == LEGACY_CLEAN_RULES_VERSION

    def test_stamp_wins(self):
        assert producing_rules_version({"clean_rules_version": "2"}) == "2"
        # 非字符串（JSON 里可能是数字）也要能读出来，列是 String(32)
        assert producing_rules_version({"clean_rules_version": 3}) == "3"

    def test_non_dict_metadata_does_not_crash(self):
        """`Note.metadata_` 是 JSON 列，历史数据出现过非 dict（待证）⇒ 不许抛"""
        assert producing_rules_version(["not", "a", "dict"]) == LEGACY_CLEAN_RULES_VERSION  # type: ignore[arg-type]


# ============================================================
# 4 · 落库：auto_clean 带戳、user_edit 不写
# ============================================================


async def _seed_note(test_db):
    """建一个 user + 一个 note，返回 (user_id, note_id)"""
    from app.models.note import Note, NoteStatus, SourceType
    from app.models.user import User
    from app.services.auth_service import hash_password

    user_id = str(uuid.uuid4())
    note_id = str(uuid.uuid4())
    # 两次提交：models 之间没有 relationship，同一 session 里谁先 INSERT 不确定 ⇒
    # 外键约束会随机失败（本用例第一次就是这么红的）
    async with test_db() as session:
        session.add(
            User(
                id=user_id,
                email=f"c2-{user_id[:8]}@test.local",
                username=f"c2-{user_id[:8]}",
                hashed_password=hash_password("TestPass123!"),
            )
        )
        await session.commit()

    async with test_db() as session:
        session.add(
            Note(
                id=note_id,
                user_id=user_id,
                title="C2 版本戳样本",
                source_type=SourceType.markdown,
                original_file_path=f"{user_id}/inbox/source/c2.md",
                original_md_path=f"{user_id}/inbox/output/markdown/c2.md",
                clean_md_path=f"{user_id}/inbox/output/markdown/c2.clean.md",
                status=NoteStatus.cleaned,
            )
        )
        await session.commit()
    return user_id, note_id


async def _create(test_db, note_id, user_id, *, source, **kwargs):
    from app.services.version_service import version_service

    async with test_db() as session:
        return await version_service.create_version(
            note_id=note_id,
            user_id=user_id,
            content="# 标题\n正文\n",
            source=source,
            db=session,
            **kwargs,
        )


class TestCleanRulesVersionPersisted:
    @pytest.mark.asyncio
    async def test_auto_clean_snapshot_carries_version(self, test_db):
        """② `source=auto_clean` 的快照带版本（不传 = 退回当前版本）"""
        from app.models.note_version import VersionSource

        user_id, note_id = await _seed_note(test_db)
        version = await _create(test_db, note_id, user_id, source=VersionSource.AUTO_CLEAN.value)
        assert version.clean_rules_version == current_rules_version()

    @pytest.mark.asyncio
    async def test_auto_clean_snapshot_keeps_explicit_producing_version(self, test_db):
        """★ 显式传的"产出旧内容的版本"必须原样落库（不能被当前版本顶替）

        清洗管道的真实调用就是这个形状：覆盖前给**旧内容**拍快照，
        旧内容是 v1 产的 ⇒ 戳必须是 "1"，不是 "2"。
        """
        from app.models.note_version import VersionSource

        user_id, note_id = await _seed_note(test_db)
        version = await _create(
            test_db,
            note_id,
            user_id,
            source=VersionSource.AUTO_CLEAN.value,
            clean_rules_version=LEGACY_CLEAN_RULES_VERSION,
        )
        assert version.clean_rules_version == LEGACY_CLEAN_RULES_VERSION
        assert version.clean_rules_version != current_rules_version()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("source_attr", ["USER_EDIT", "SYSTEM"])
    async def test_non_auto_clean_snapshot_does_not_write_the_column(self, test_db, source_attr):
        """③ 非 auto_clean **不写**这一列（用户编辑与清洗规则无关）

        即使调用方硬塞了版本也要被抹成 NULL：否则"按规则版本分组"的统计里
        会混进用户手改的行，而那类行的版本号没有任何含义。
        """
        from app.models.note_version import VersionSource

        source = getattr(VersionSource, source_attr).value
        user_id, note_id = await _seed_note(test_db)
        version = await _create(test_db, note_id, user_id, source=source, clean_rules_version="2")
        assert version.clean_rules_version is None

    @pytest.mark.asyncio
    async def test_version_number_and_prune_still_work(self, test_db):
        """回归底线：加了这一列之后 `MAX+1` 取号与按来源裁剪都没被影响"""
        from sqlalchemy import select

        from app.models.note_version import NoteVersion, VersionSource
        from app.services.version_service import version_service

        user_id, note_id = await _seed_note(test_db)
        for _ in range(3):
            await _create(test_db, note_id, user_id, source=VersionSource.AUTO_CLEAN.value)

        async with test_db() as session:
            rows = list(
                (
                    await session.execute(
                        select(NoteVersion).where(NoteVersion.note_id == note_id).order_by(NoteVersion.version_number)
                    )
                )
                .scalars()
                .all()
            )
        assert [r.version_number for r in rows] == [1, 2, 3]
        assert {r.clean_rules_version for r in rows} == {current_rules_version()}

        # 裁剪：auto_clean 只留 10 个 ⇒ 造 12 个后应剩 10，且都是 3..12
        for _ in range(9):
            await _create(test_db, note_id, user_id, source=VersionSource.AUTO_CLEAN.value)
        async with test_db() as session:
            kept = list(
                (
                    await session.execute(
                        select(NoteVersion.version_number)
                        .where(NoteVersion.note_id == note_id)
                        .order_by(NoteVersion.version_number)
                    )
                )
                .scalars()
                .all()
            )
        assert len(kept) == 10, kept
        assert kept[-1] == 12
        assert version_service is not None  # 单例仍可用


class TestResolveRulesVersionUnit:
    """`_resolve_clean_rules_version` 的判据层（纯函数，不碰库）"""

    def test_auto_clean_defaults_to_current(self):
        from app.services.version_service import _resolve_clean_rules_version

        assert _resolve_clean_rules_version("auto_clean", None) == current_rules_version()

    def test_auto_clean_prefers_explicit(self):
        from app.services.version_service import _resolve_clean_rules_version

        assert _resolve_clean_rules_version("auto_clean", "1") == "1"

    @pytest.mark.parametrize("source", ["user_edit", "system", "anything_else"])
    def test_other_sources_are_null(self, source):
        from app.services.version_service import _resolve_clean_rules_version

        assert _resolve_clean_rules_version(source, "2") is None
