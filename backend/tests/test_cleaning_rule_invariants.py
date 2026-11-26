# -*- coding: utf-8 -*-
"""清洗「规则跑坏」探测器 H1–H4 + `F-30` 结构化内容钉子（C1 回归）
=================================================================

## 这一组为什么存在

`docs/ai-audit-2026-11.md` 的 P1-2 / P1-3 / P1-5 三处 bug 全都是**规则在造缺陷**：
标题规则把 `# 35kV…` 降成 `##`（＝用户抱怨的"大标题小标题都是 `##`"的成因）、
公式规则改行内代码、行尾空白规则恒不生效。而 `backend/tests/` 里此前**零用例**
断言这三件事，也没人钉住 `docs/decisions.md#F-30` 那两条（围栏/数学块内的纯数字行
不许被页码规则误删）。

判据来源：`_agenttmp/ai-audit/06b-rebuttal.md` §C 的 A3 判据。它把"改完是不是更好"
拆成四段，**顺序不能换**：

1. 先做"规则全关"基线 —— 关着就有 `$…$` 的归 MinerU/转换层，不记清洗账；
2. **"规则跑坏"探测器**（本文件）：任一条 > 0 即判红 ——

   - **H1 降层**：任一标题在新产物里的层级 < 原层级 ⇒ 违规
     （`# 35kV…` → `##` 就是这一条抓到的那 1 类）；
   - **H2 首位标题**：原文首标题是 `#`、新产物首标题变 `##`+ ⇒ 违规；
   - **H3 行内代码零改动**：`` `…` `` 内容逐字节不变
     （原实现把 `` `$a \\times b$` `` 改成 `` `a*b` ``）；
   - **H4 围栏代码零改动**：``` 块内逐字节不变；

3. 诉求达成（"`$…$` 计数下降且下降全部来自普通文本行"）—— 见
   `test_cleaning_rewrite_rules.py` 里的正向用例；
4. 三分结论：`未达成` / `达成` / `达成但引入新缺陷`。

本文件只落第 2 段。探测器是**纯规则可判、确定性、零模型**的：同一份输入永远得到
同一份判定，因此它既能当回归闸门，也能在改规则前先量一遍"现状违规数"。

## 为什么探测器自己实现，不复用被测函数的正则

如果探测器直接 import `cleaning_service._INLINE_CODE_RE` / `_ATX_HEADING_RE`，
那么"实现改了、探测器和实现一起错"就永远不会报红。判据必须独立成立。
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.cleaning_service import (
    clean_rules,
    infer_heading_level,
    normalize_spacing,
)

# ============================================================
# 探测器（独立实现，不 import 被测正则）
# ============================================================

_ATX_RE = re.compile(r"^(#{1,6})(\s+)(.*)$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


def headings(text: str) -> list[tuple[int, str]]:
    """`[(层级, 标题文字)]`；围栏内的 `# 注释` 不算标题，空标题不算"""
    out: list[tuple[int, str]] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _ATX_RE.match(line)
        if m and m.group(3).strip():
            out.append((len(m.group(1)), m.group(3).strip()))
    return out


def inline_codes(text: str) -> list[str]:
    """按出现顺序取出所有行内代码字面量（含反引号；围栏内的不算行内代码）"""
    out: list[str] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        out.extend(_INLINE_CODE_RE.findall(line))
    return out


def fenced_blocks(text: str) -> list[str]:
    """每个围栏块的**内容**（不含 fence 行本身），按出现顺序"""
    out: list[str] = []
    in_fence = False
    cur: list[str] = []
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            if in_fence:
                out.append("\n".join(cur))
                cur = []
            in_fence = not in_fence
            continue
        if in_fence:
            cur.append(line)
    if in_fence:  # 未闭合的围栏也算一个块
        out.append("\n".join(cur))
    return out


def detect_h1(before: list[tuple[int, str]], after: list[tuple[int, str]]) -> list[str]:
    """H1 降层：任一标题层级变小 ⇒ 违规（06b §C 第 2 段第 1 条）"""
    bad: list[str] = []
    if len(before) != len(after):
        return [f"标题数量变化 {len(before)} → {len(after)}（顺序配对不成立）"]
    for (bl, bt), (al, _at) in zip(before, after, strict=True):
        if al < bl:
            bad.append(f"h{bl} → h{al}：{bt}")
    return bad


def detect_h2(before: list[tuple[int, str]], after: list[tuple[int, str]]) -> list[str]:
    """H2 首位标题：原文首标题 h1、新产物首标题变 h2+ ⇒ 违规"""
    if not before or not after:
        return []
    if before[0][0] == 1 and after[0][0] >= 2:
        return [f"首标题 h1 → h{after[0][0]}：{before[0][1]}"]
    return []


def detect_h3(before: list[str], after: list[str]) -> list[str]:
    """H3 行内代码零改动：`` `…` `` 内容逐字节不变"""
    if len(before) != len(after):
        return [f"行内代码数量变化 {len(before)} → {len(after)}"]
    return [f"{a!r} → {b!r}" for a, b in zip(before, after, strict=True) if a != b]


def detect_h4(before: list[str], after: list[str]) -> list[str]:
    """H4 围栏代码零改动：``` 块内逐字节不变"""
    if len(before) != len(after):
        return [f"围栏块数量变化 {len(before)} → {len(after)}"]
    return [
        f"块 {i} 内容被改：{a[:40]!r} → {b[:40]!r}"
        for i, (a, b) in enumerate(zip(before, after, strict=True))
        if a != b
    ]


# ============================================================
# 样本（合成，取自真库 34 篇里被 bug 命中的那两种形态 + 三处 bug 的最小复现）
# ============================================================

#: 形态 1：文档标题以**工程标识**开头（P1-2 的原始案例，真库 3 篇）
UNIT_PREFIX_DOC = "\n".join(
    [
        "# 35kV/10kV 配电装置运行技术标准",
        "## 1 范围",
        "### 1.1 总则",
        "## 2 规范性引用文件",
        "### 2.1 引用标准",
    ]
)

#: 形态 2：编号子标题挂在中文序号章节下（真库 13 处降层的那一篇的缩写）
NUMBERED_SUBHEADING_DOC = "\n".join(
    [
        "# 导体发热与载流量计算 — 学习笔记",
        "## 一、基本传热方式",
        "### 1. 热量平衡方程（单位长度）",
        "### 2. 温升随时间的变化（指数规律）",
        "### 3. 稳定温升的物理意义",
        "## 三、导体载流量计算",
        "### 1. 基本计算公式（无日照，屋内）",
        "### 2. 提高载流量的工程措施",
    ]
)

#: 形态 3：编号层级比原层级**浅** ⇒ 该升层（规则的正常职责，正向对照）
SHALLOW_NUMBERING_DOC = "\n".join(
    [
        "# 报告",
        "## 1 概况",
        "## 1.1 尺寸",
        "## 1.1.1 备注",
    ]
)

#: 行内代码里含公式（P1-3 的最小复现）
INLINE_CODE_DOC = "\n".join(
    [
        "# 编辑指南",
        r"用 `$a \times b$` 表示乘法，而 $3 \cdot 4$ 可以直接算。",
        '`$6.34m \\times 61.95m$` 是用户点名的写法；`print("a  b")` 是代码。',
    ]
)

#: 围栏里的"厨余"：尾空白 / `#` / 行内公式 / 多个空格 / 纯数字行
FENCE_DOC = "\n".join(
    [
        "# 示例",
        "```python",
        "code  with   spaces   ",
        "# 1 注释不是标题  ",
        "$x \\times y$  ",
        "42",
        "```",
    ]
)

#: `$$` 块内的纯数字行（F-30）
MATH_BLOCK_DOC = "\n".join(
    [
        "# 公式",
        "$$",
        "123",
        "$$",
    ]
)

#: 正文的独立数字行 / 页码（现状行为：要删，钉住它）
BODY_PAGE_NUMBER_DOC = "\n".join(
    [
        "# 正文",
        "12",
        "Page 3",
        "第 2 页",
        "<!-- page=4 -->",
        "正文段落。",
    ]
)

#: 尾空白 + 行内单空格 + 缩进（P1-5）
WHITESPACE_DOC = "\n".join(
    [
        "# 空白",
        "正文行带尾空白   ",
        "电压 220 kV 是标准写法",
        "  缩进行  ",
    ]
)

ALL_FIXTURES = {
    "unit_prefix_doc": UNIT_PREFIX_DOC,
    "numbered_subheading_doc": NUMBERED_SUBHEADING_DOC,
    "shallow_numbering_doc": SHALLOW_NUMBERING_DOC,
    "inline_code_doc": INLINE_CODE_DOC,
    "fence_doc": FENCE_DOC,
    "math_block_doc": MATH_BLOCK_DOC,
    "body_page_number_doc": BODY_PAGE_NUMBER_DOC,
    "whitespace_doc": WHITESPACE_DOC,
}


def switches(*, heading: bool = True, formula: bool = False, spacing: bool = True):
    return SimpleNamespace(
        clean_normalize_heading_levels=heading,
        clean_simplify_formula=formula,
        clean_normalize_spacing=spacing,
    )


def real_samples() -> list[Path]:
    """真库清洗产物（只读）。不存在时相关用例跳过 —— CI/干净克隆里没有这份数据。"""
    root = Path(__file__).resolve().parents[1] / "data" / "storage"
    return sorted(root.glob("*/inbox/output/markdown/*.clean.md"))


# ============================================================
# H1 · 降层 = 0
# ============================================================


class TestH1NoDemotion:
    def test_unit_prefixed_title_keeps_its_level(self):
        """★ P1-2 原始案例：`# 35kV/10kV …` 不许被降成 `##`

        用户的抱怨是"大标题是 `##`，小标题也是 `##`，层级没法区分"。
        把文档标题降成 `##` 就是**规则在制造**这个形态。
        """
        out, _ = clean_rules(UNIT_PREFIX_DOC, settings_override=switches())
        assert out.split("\n")[0] == "# 35kV/10kV 配电装置运行技术标准", out
        assert detect_h1(headings(UNIT_PREFIX_DOC), headings(out)) == []

    def test_numbered_subheading_under_chinese_section_is_not_collapsed(self):
        """★ 挂在 `## 一、…` 下的 `### 1. …` 不许被降成 `##`

        `1` 按点数是 2 级，但它在原文里是 `###`、父章节是 `##`。降成 `##`
        就和父章节同层 —— 与上面那条抱怨同一个形态（真库 13 处）。
        """
        out, _ = clean_rules(NUMBERED_SUBHEADING_DOC, settings_override=switches())
        assert "### 1. 热量平衡方程（单位长度）" in out, out
        assert "### 2. 提高载流量的工程措施" in out, out
        assert detect_h1(headings(NUMBERED_SUBHEADING_DOC), headings(out)) == []

    @pytest.mark.parametrize("name", sorted(ALL_FIXTURES))
    @pytest.mark.parametrize("formula_on", [False, True])
    def test_no_demotion_on_any_fixture(self, name, formula_on):
        """★ 反向断言（泛化）：任何样本、任何开关组合下 H1 都必须是 0"""
        src = ALL_FIXTURES[name]
        out, _ = clean_rules(src, settings_override=switches(formula=formula_on))
        assert detect_h1(headings(src), headings(out)) == []

    def test_promotions_still_happen(self):
        """正向对照：规则没被"只升不降"改傻 —— 比原文浅的编号仍会被升层

        否则上面那些"无降层"用例可以靠"什么都不做"通过，等于没测。
        """
        out, stats = clean_rules(SHALLOW_NUMBERING_DOC, settings_override=switches())
        assert "### 1.1 尺寸" in out, out
        assert "#### 1.1.1 备注" in out, out
        assert stats["heading_levels_fixed"] == 2

    def test_infer_heading_level_treats_engineering_ids_as_not_chapter_numbers(self):
        """P1-2 的判据层：`数字+单位/工程标识` 前缀 ⇒ `None`（不是章节号）"""
        for title in (
            "35kV/10kV 配电装置运行技术标准",
            "110kV 线路保护装置操作",
            "500kV 变电站运维规程",
            "2026 年工作计划",
            "3 号机组启动检查",
            "100mm × 8mm 矩形铝导体",
            "35 kV 配电装置",  # 数字与单位之间有空格
            "2 台机组并列运行",
        ):
            assert infer_heading_level(title) is None, title

    def test_infer_heading_level_keeps_real_chapter_numbers(self):
        """反向断言：真章节号照旧推得出来（判据不许把规则弄废）"""
        assert infer_heading_level("1 概述") == 2
        assert infer_heading_level("1.2 细节") == 3
        assert infer_heading_level("1.2.3 更深") == 4
        assert infer_heading_level("第一章 总则") == 2
        assert infer_heading_level("（1）小点") == 3
        # `3 meters` 不是"数字+单位"（单字母单位后面不许接字母）⇒ 仍当章节号
        assert infer_heading_level("3 meters 与 4 feet") == 2
        # `3 阶段` 里的"阶段"不是单位
        assert infer_heading_level("3 阶段 概述") == 2


# ============================================================
# H2 · 首位标题
# ============================================================


class TestH2FirstHeading:
    def test_document_title_stays_top_level(self):
        """文档首标题（1 级）不许被推成 `##`+"""
        out, _ = clean_rules(UNIT_PREFIX_DOC, settings_override=switches())
        assert headings(out)[0][0] == 1, out

    def test_numbered_first_heading_is_left_alone(self):
        """`# 1 范围` 这种"首标题就是第一章"的写法：单看一行判不出来 ⇒ 不动

        （`cleaning_service.normalize_heading_levels` 护栏 2；已知取舍见其 docstring）
        """
        src = "# 1 范围\n## 1.1 总则\n"
        out, _ = clean_rules(src, settings_override=switches())
        assert headings(out)[0][0] == 1, out
        assert detect_h2(headings(src), headings(out)) == []

    @pytest.mark.parametrize("name", sorted(ALL_FIXTURES))
    def test_no_first_heading_violation_on_any_fixture(self, name):
        src = ALL_FIXTURES[name]
        out, _ = clean_rules(src, settings_override=switches(formula=True))
        assert detect_h2(headings(src), headings(out)) == []


# ============================================================
# H3 · 行内代码零改动
# ============================================================


class TestH3InlineCodeUntouched:
    def test_inline_code_with_dollar_is_byte_identical(self):
        """★ P1-3：`` `$a \\times b$` `` 是**代码**，不是公式 —— 逐字节不动

        原实现把它改成 `` `a*b` ``，违反 `cleaning_service.py` 文件头自己写的
        "行内代码 / 行内公式内部不碰"，也把用户文档里讲公式的示例改坏。
        """
        out, stats = clean_rules(INLINE_CODE_DOC, settings_override=switches(formula=True))
        assert "`$a \\times b$`" in out, out
        assert "`$6.34m \\times 61.95m$`" in out, out
        assert '`print("a  b")`' in out, out
        assert detect_h3(inline_codes(INLINE_CODE_DOC), inline_codes(out)) == []
        # 只有普通文本行里的那条被简化 ⇒ 计数是 1，不是 3
        assert stats["formula_simplified"] == 1, out

    def test_plain_formula_outside_inline_code_is_still_simplified(self):
        """正向对照：真心要简化的那条仍然被简化（开关真的接线了）"""
        out, _ = clean_rules(INLINE_CODE_DOC, settings_override=switches(formula=True))
        assert "可以直接算" in out
        assert "$3 \\cdot 4$" not in out, out
        assert "3*4" in out, out

    @pytest.mark.parametrize("name", sorted(ALL_FIXTURES))
    def test_no_inline_code_change_on_any_fixture(self, name):
        src = ALL_FIXTURES[name]
        out, _ = clean_rules(src, settings_override=switches(formula=True))
        assert detect_h3(inline_codes(src), inline_codes(out)) == []


# ============================================================
# H4 · 围栏代码零改动
# ============================================================


class TestH4FenceUntouched:
    def test_fence_block_is_byte_identical_with_all_switches_on(self):
        """★ 全开关打开时围栏内容**一个字节都不变**（尾空白也不许 trim）

        修 P1-5 时若不补"围栏内不做行尾 trim"，H4 会立刻从 0 变成 1 ——
        这条用例就是为了钉住那次改动的边界。
        """
        out, stats = clean_rules(FENCE_DOC, settings_override=switches(formula=True))
        assert detect_h4(fenced_blocks(FENCE_DOC), fenced_blocks(out)) == [], out
        assert "code  with   spaces   " in out, "围栏内的空格/尾空白被改"
        assert "# 1 注释不是标题  " in out, "围栏里的 # 被当成标题"
        assert "$x \\times y$  " in out, "围栏里的行内公式被简化"
        assert "42" in out.split("\n"), "围栏内的纯数字行被当页码删了"
        assert stats["whitespace_trimmed"] == 0, "围栏内不该被算进行尾空白"

    @pytest.mark.parametrize("name", sorted(ALL_FIXTURES))
    def test_no_fence_change_on_any_fixture(self, name):
        src = ALL_FIXTURES[name]
        out, _ = clean_rules(src, settings_override=switches(formula=True))
        assert detect_h4(fenced_blocks(src), fenced_blocks(out)) == []


# ============================================================
# `docs/decisions.md#F-30`：结构化内容不许被内容清理规则碰
# ============================================================


class TestF30StructuredContentPreserved:
    def test_digit_lines_inside_math_block_are_kept(self):
        """`$$` 块内的纯数字行是公式的一部分，不许当页码删"""
        out, stats = clean_rules(MATH_BLOCK_DOC, settings_override=switches())
        assert "123" in out.split("\n"), out
        assert stats["headers_footers_removed"] == 0

    def test_digit_lines_inside_fence_are_kept(self):
        """围栏内的纯数字行（编号示例）不许当页码删"""
        out, stats = clean_rules(FENCE_DOC, settings_override=switches())
        assert "42" in out.split("\n"), out
        assert stats["headers_footers_removed"] == 0

    def test_tilde_fence_content_is_also_preserved(self):
        """`~~~` 是 CommonMark 的另一种围栏写法：块内纯数字行同样不许被当页码删

        原实现第 1 步只认 ``` ⇒ `~~~` 块里的 `42` 会被页码规则删掉（F-30 的漏洞），
        而第 5 / 7 步都认 `~~~` ⇒ 同一个函数里三套块判据不一致。
        真样本里 `~~~` 出现 **0 次**，所以这条修正对存量产物零影响。
        """
        src = "# 示例\n~~~\n42\n# 注释\n~~~\n正文\n"
        out, stats = clean_rules(src, settings_override=switches())
        assert "42" in out.split("\n"), out
        assert "# 注释" in out, out
        assert stats["headers_footers_removed"] == 0
        assert detect_h4(fenced_blocks(src), fenced_blocks(out)) == []

    def test_standalone_digit_lines_in_body_are_still_removed(self):
        """★ 反向断言（钉住现状）：正文里的独立数字行/页码**仍然**按页码处理

        这条不是在说"删得对"，而是把现行为钉死 —— 任何"顺手放宽页码规则"的改动
        都必须在这里先改断言，避免悄悄改变清洗产物的语义。
        """
        out, stats = clean_rules(BODY_PAGE_NUMBER_DOC, settings_override=switches())
        lines = out.split("\n")
        for gone in ("12", "Page 3", "第 2 页", "<!-- page=4 -->"):
            assert gone not in lines, f"{gone!r} 没被当页码删掉：{lines}"
        assert stats["headers_footers_removed"] == 4
        assert "正文段落。" in out

    def test_page_marker_comment_is_removed_here_but_kept_by_conversion(self):
        """`<!-- page=N -->` 的分工：转换阶段保留、清洗阶段删

        `tests/test_week1_2_fixes.py:289` 断言的是**转换阶段**保留该标签，
        与清洗相反 —— 两个断言都必须同时成立，否则会有人"修好"其中一个。
        """
        out, _ = clean_rules("<!-- page=7 -->\n正文\n", settings_override=switches())
        assert "<!-- page=7 -->" not in out, out


# ============================================================
# P1-5 · 行尾空白规则（此前 `whitespace_trimmed` 恒 0）
# ============================================================


class TestTrailingWhitespaceRule:
    def test_trailing_whitespace_is_trimmed_and_counted(self):
        """★ 只有行尾空白的行必须被清掉并计数（旧条件对它恒真 ⇒ 恒 0）"""
        out, stats = clean_rules(WHITESPACE_DOC, settings_override=switches())
        assert "正文行带尾空白" in out.split("\n"), f"行尾空白没清：{out!r}"
        assert "  缩进行" in out.split("\n"), f"缩进没保留 / 尾空白没清：{out!r}"
        # 两行带尾空白（正文行、缩进行）
        assert stats["whitespace_trimmed"] == 2, stats

    def test_single_inline_space_is_preserved(self):
        """★ 既有语义不动：`220 kV` 里的那一个空格是**正确排版**"""
        out, _ = clean_rules(WHITESPACE_DOC, settings_override=switches())
        assert "电压 220 kV 是标准写法" in out, out

    def test_two_trailing_spaces_also_go(self):
        """尾 2 个空格（Markdown 的硬换行写法）同样被清

        OCR 产物里的尾 2 空格是版面残留（真库 265 行全部如此：`…jpg)  `、
        表头 `交流电源开关  `），不是作者手写的 `<br>`。
        """
        out, stats = clean_rules("行  \n下一行\n", settings_override=switches())
        assert out.split("\n")[0] == "行", out
        assert stats["whitespace_trimmed"] == 1

    def test_blank_line_stays_blank(self):
        out, _ = clean_rules("a\n\nb\n", settings_override=switches())
        assert out.split("\n")[:3] == ["a", "", "b"], out

    def test_normalize_spacing_alone_does_not_trim_trailing(self):
        """边界注记：per-line 的 `normalize_spacing` 只压行内空格，

        行尾空白由 `clean_rules` 第 5 步负责（两步职责不同，别混）。
        """
        got, n = normalize_spacing("行  ")
        assert got == "行 ", (got, n)


# ============================================================
# 水印规则：能命中，但真库里 0 次（死规则 —— 按数据钉住，不是按代码）
# ============================================================


class TestWatermarkRule:
    def test_watermark_line_is_removed_when_present(self):
        """规则**活着**：关键词短行会被删（否则下面那条"真库 0 次"就是空转）"""
        out, stats = clean_rules("仅供内部使用\n正文\n", settings_override=switches())
        assert out.split("\n")[0] == "正文", out
        assert stats["watermarks_removed"] == 1

    def test_long_line_with_keyword_is_kept(self):
        """`len(stripped) < 30` 的护栏：长正文里出现关键词不算水印"""
        long_line = "内部资料" + "的说明" * 20
        out, stats = clean_rules(long_line + "\n", settings_override=switches())
        assert long_line in out
        assert stats["watermarks_removed"] == 0


# ============================================================
# 真库样本上的 H1–H4（只读；数据不存在时跳过）
# ============================================================


class TestRealCorpusInvariants:
    """对 `backend/data/storage/*/inbox/output/markdown/*.clean.md` 跑 H1–H4

    只读：文件读进内存，产出一个字符串就地比对，不写盘、不写库。
    """

    def test_real_samples_exist_or_skip(self):
        if not real_samples():
            pytest.skip("没有真库清洗产物（CI / 干净克隆），跳过真样本回归")

    @pytest.mark.parametrize("formula_on", [False, True])
    def test_h1_to_h4_are_zero_on_real_samples(self, formula_on):
        samples = real_samples()
        if not samples:
            pytest.skip("没有真库清洗产物（CI / 干净克隆），跳过真样本回归")
        opt = switches(formula=formula_on)
        violations: list[str] = []
        checked = 0
        for path in samples:
            src = path.read_text(encoding="utf-8", errors="replace")
            out, _ = clean_rules(src, settings_override=opt)
            before_h, after_h = headings(src), headings(out)
            if len(before_h) != len(after_h):
                # 减法规则删掉了某个标题行 ⇒ 顺序配对不成立，本篇不参与 H1/H2 判定
                continue
            checked += 1
            for got in (
                detect_h1(before_h, after_h)
                + detect_h2(before_h, after_h)
                + detect_h3(inline_codes(src), inline_codes(out))
                + detect_h4(fenced_blocks(src), fenced_blocks(out))
            ):
                violations.append(f"{path.name}: {got}")
        assert checked, "真样本一篇都没参与判定"
        assert violations == [], "\n".join(violations[:10])

    def test_watermark_rule_never_fires_on_real_samples(self):
        """水印规则在真库 34 篇里命中 **0 次** ⇒ 它是死规则（按数据钉住）

        意义：任何"水印规则是不是在为用户做事"的讨论都得先看这条。
        规则本身没坏（上面 `TestWatermarkRule` 证明它能删），是数据里没有水印。
        """
        samples = real_samples()
        if not samples:
            pytest.skip("没有真库清洗产物（CI / 干净克隆），跳过真样本回归")
        hits = 0
        for path in samples:
            src = path.read_text(encoding="utf-8", errors="replace")
            _, stats = clean_rules(src, settings_override=switches())
            hits += stats["watermarks_removed"]
        assert hits == 0, f"水印规则命中 {hits} 次 —— 与审计记录（0 次）不符，需复核"
