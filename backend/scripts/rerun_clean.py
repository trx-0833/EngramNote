# -*- coding: utf-8 -*-
"""存量清洗产物重跑脚本（C3，2026-11-22）—— **默认 dry-run，只读**

    python scripts/rerun_clean.py                  # 演练：只打印"会改什么"，不写盘/不写库
    python scripts/rerun_clean.py --apply          # 真写（需交互确认；--yes 跳过）
    python scripts/rerun_clean.py --apply --yes    # 真写（无人值守；只给 lead 审阅后用）

## 这是什么

存量 37 篇清洗产物（`notes.clean_md_path`，其中 34 篇在 `inbox/`、3 篇已进
回收站）是**由 C1 之前的规则（v1）** 跑出来的。本脚本用**现行规则（v2）** 把它们
再跑一遍，产出可审计的差异报告；`--apply` 时才逐篇"先快照、后覆盖"。

## 为什么必须默认 dry-run

`version_service` 的 `auto_clean` 快照**只保留最近 10 个**
（`version_service.py:_MAX_VERSIONS`）。一旦重跑覆盖，旧产物只剩快照里那几份，
而"回滚到哪一版"完全取决于 `note_versions.clean_rules_version` 是否可信 ——
所以 C2（版本戳）是 C3 的**硬前置**，脚本里也把"每篇先建快照再覆盖"写成硬约束：
**快照建不出来就不覆盖那一篇**，绝不产生不可追溯的覆盖。

## 三条硬守卫（不满足就退出，不做"尽力而为"）

1. **只碰 `output/markdown/*.clean.md`**：目标对象名必须匹配
   `{user}/inbox/output/markdown/{base}.clean.md`（或回收站的
   `{user}/trash/{note_id}/...` 同形状，且必须显式 `--include-trashed`）；
   `original.md` / 原始转换产物 `{base}.md` **一个字都不碰** ——
   那是 `README.md:53` 的承诺「原文不可篡改」，也是本脚本存在的理由
   （清洗只产出**旁挂副本**）；
2. **每篇先建 `note_versions` 快照（带 `clean_rules_version`），再覆盖 clean.md**；
3. **改前给真库做一份快照**：走 `backup_service.create_snapshot`（`VACUUM INTO`），
   落 `_backup/<时间戳>-clean-rerun/engramnote.db`，并校验 `integrity_check`。

   为什么不是 `copy` 主库文件：SQLite 开着 WAL，库内容分散在
   `engramnote.db` + `-wal` + `-shm` 里，直接复制会得到**缺了最近事务**的快照
   （`backup_service.py` 文件头已记过这个坑）。`VACUUM INTO` 由 SQLite 自己
   保证一致，且产出单个自包含文件。

## 幂等

规则本身是幂等的（`heading_levels_fixed` 只升不降、空格只压 ≥2 个、行尾只 trim
一次），所以"对已经重跑过的产物再跑一次"应当**无可改**。脚本把这条当作**门禁**：
dry-run 里对每篇的新产物再跑一次规则，`stats` 必须全 0；任何一篇不幂等就直接
失败退出（exit 2），而不是先写下去再说。

## 演练副本

要在一份**副本**上真跑（不碰真库/真 Vault）：

    set DATABASE_URL=sqlite+aiosqlite:///D:/tmp/copy.db
    set VAULT_DIR=D:/tmp/storage
    python scripts/rerun_clean.py            # 仍然默认 dry-run
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Iterable, List, Optional, Tuple

# backend/scripts/rerun_clean.py -> backend/
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


# ============================================================
# 常量与守卫
# ============================================================

#: 允许改写的对象名形状（用户段 / 状态段 / 生成区）
#:
#: `inbox` = 正常笔记；`trash/{note_id}` = 回收站（必须显式 `--include-trashed`）。
#: 两段都**必须**落到 `output/markdown/*.clean.md` 上 —— 这是"只碰清洗副本"的实现。
_TARGET_RE = re.compile(r"^(?P<user>[^/]+)/(?:(?:inbox)|(?:trash/[^/]+))/output/markdown/(?P<base>[^/]+)\.clean\.md$")

#: 原文对象名的形状（只用来**反证**"绝不碰"，不用于写）
_ORIGINAL_RE = re.compile(r"^(?P<user>[^/]+)/(?:(?:inbox)|(?:trash/[^/]+))/output/markdown/(?P<base>[^/]+)\.md$")

#: 五条验收指标的表头（顺序即报表顺序）
_METRIC_ROWS = (
    ("heading_levels_fixed", "标题可重排（行）"),
    ("spacing_normalized", "行内多余空格（处）"),
    ("whitespace_trimmed", "行尾空白（行）"),
    ("formula_simplified", "公式可简化（行，白名单）"),
)

#: exit code：门禁失败（H1/H2 非 0、非幂等、原文被改、快照失败）
EXIT_GATE_FAILED = 2


class GuardError(RuntimeError):
    """硬守卫不通过（不写任何东西，直接退出）"""


def guard_target_path(rel_path: str, *, allow_trash: bool = False) -> None:
    """硬守卫：目标必须是 `output/markdown/*.clean.md`

    Args:
        rel_path: 对象名（POSIX 或 Windows 分隔符都行）
        allow_trash: 是否允许回收站形状（`{user}/trash/{note_id}/...`）

    Raises:
        GuardError: 形状不对 / 含 `..` / 指向原文 / 回收站但未显式允许
    """
    path = (rel_path or "").replace("\\", "/").strip()
    if not path:
        raise GuardError("空对象名")
    if path.startswith("/") or any(seg in ("..", ".") for seg in path.split("/")):
        raise GuardError(f"对象名含绝对路径或 . / .. 段，拒绝处理: {path}")
    if path.rsplit("/", 1)[-1].lower() == "original.md":
        raise GuardError(f"目标是原文（original.md），绝不改写: {path}")

    match = _TARGET_RE.match(path)
    if match:
        if "/trash/" in path and not allow_trash:
            raise GuardError(f"目标在回收站（需 --include-trashed 显式允许）: {path}")
        return

    if _ORIGINAL_RE.match(path):
        # 原文转换产物也属于 README.md:53 的"原文不可篡改"（只有清洗副本可改）
        raise GuardError(f"目标是原始转换产物（{{base}}.md），不可改写: {path}")
    raise GuardError(f"目标不是 output/markdown/*.clean.md: {path}")


def guard_local_path(local_path: Path, storage_root: Path) -> None:
    """硬守卫第二段：解析后的真实路径必须仍在 Vault 根之内（防符号链接/穿越）"""
    root = storage_root.resolve()
    resolved = local_path.resolve()
    if resolved != root and root not in resolved.parents:
        raise GuardError(f"解析后的路径跑出了 Vault 根: {resolved} (root={root})")


# ============================================================
# 数据结构
# ============================================================


@dataclass
class NoteRow:
    """从真库读出来的一行（只读）"""

    note_id: str
    user_id: str
    clean_md_path: str
    original_md_path: Optional[str]
    trashed: bool
    metadata: Optional[dict]
    #: 上传时的原件对象名（`{user}/inbox/source/{base}{ext}`）——
    #: 收尾断言会连它一起比 mtime（`README.md:53` 的"原文不可篡改"包括原件）
    original_file_path: Optional[str] = None

    @property
    def has_trash_path(self) -> bool:
        return "/trash/" in self.clean_md_path


@dataclass
class NotePlan:
    """一篇的演练结果（dry-run 与 apply 共用）"""

    row: NoteRow
    producing_version: str
    exists: bool = True
    skippable_reason: str = ""
    before_text: str = ""
    after_text: str = ""
    stats_before: Dict[str, int] = field(default_factory=dict)
    stats_after: Dict[str, int] = field(default_factory=dict)
    stats_formula_on: Dict[str, int] = field(default_factory=dict)
    changes: List[Tuple[str, str, str]] = field(default_factory=list)  # (类别, 旧行, 新行)
    h1: List[str] = field(default_factory=list)
    h2: List[str] = field(default_factory=list)
    idempotent: bool = True
    #: 这篇产物被用户手改过（存在 `user_edit` 版本）⇒ 快照按 v1 打戳只是近似
    hand_edited: bool = False

    @property
    def changed(self) -> bool:
        return bool(self.changes)


# ============================================================
# 只读：读库 / 读产物
# ============================================================


def resolve_db_file(settings) -> Path:
    """从 app 配置解析出 SQLite 文件路径（脚本只支持 SQLite 文件快照）"""
    url = settings.get_database_url()
    if not url.startswith("sqlite"):
        raise GuardError(f"本脚本只支持 SQLite（需要用 VACUUM INTO 做快照，且改动是文件级的），实际: {url}")
    raw = url.split("///", 1)[-1]
    return Path(raw).expanduser().resolve()


def read_note_rows(db_file: Path, *, include_trashed: bool) -> List[NoteRow]:
    """**只读**打开真库，列出有清洗产物的笔记

    `mode=ro`：SQLite 层面禁止写入。这条不是"约定"，是执法 —— 演练阶段
    任何误写都会立刻 `OperationalError`，而不是悄悄改掉生产数据。
    """
    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        cur = con.execute(
            "SELECT id, user_id, clean_md_path, original_md_path, trashed_at, metadata, original_file_path "
            "FROM notes WHERE clean_md_path IS NOT NULL AND clean_md_path <> '' "
            "ORDER BY clean_md_path"
        )
        rows: List[NoteRow] = []
        for (
            note_id,
            user_id,
            clean_md_path,
            original_md_path,
            trashed_at,
            metadata,
            original_file_path,
        ) in cur.fetchall():
            trashed = trashed_at is not None
            if trashed and not include_trashed:
                continue
            meta = None
            if metadata:
                try:
                    meta = json.loads(metadata)
                except (TypeError, ValueError):
                    meta = None
            rows.append(
                NoteRow(
                    note_id=note_id,
                    user_id=user_id,
                    clean_md_path=clean_md_path,
                    original_md_path=original_md_path,
                    trashed=trashed,
                    metadata=meta if isinstance(meta, dict) else None,
                    original_file_path=original_file_path,
                )
            )
        return rows
    finally:
        con.close()


def count_rows(db_file: Path) -> Tuple[int, int]:
    """(有清洗产物的笔记总数, 其中回收站里的) —— 只读，用来如实交代 37 篇这个数"""
    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        total = con.execute(
            "SELECT COUNT(*) FROM notes WHERE clean_md_path IS NOT NULL AND clean_md_path <> ''"
        ).fetchone()[0]
        trashed = con.execute(
            "SELECT COUNT(*) FROM notes WHERE clean_md_path IS NOT NULL AND clean_md_path <> '' "
            "AND trashed_at IS NOT NULL"
        ).fetchone()[0]
        return int(total), int(trashed)
    finally:
        con.close()


def clean_options_for(settings, user_row: Optional[dict]) -> SimpleNamespace:
    """一篇的清洗开关（用户行 → 部署默认，与 `clean_rules` 的入参形状一致）

    只取三条**改写类**开关：减法规则（空行/页眉页脚/水印/行尾空白）没有开关，
    永远是开的（`clean_rules` 就是这么写的），所以它们不在这个 namespace 里。

    ⚠️ `clean_simplify_formula` 保持它在本篇上的真实取值。**不要**为了让报表好看
    而在脚本里打开它：C4 的决定是"保持默认关、只改文案"，
    `config.py:283-287` 已写明"默认关 = 现有用户产物逐字节不变"。
    """
    defaults = {
        "clean_simplify_formula": bool(settings.clean_simplify_formula),
        "clean_normalize_spacing": bool(settings.clean_normalize_spacing),
        "clean_normalize_heading_levels": bool(settings.clean_normalize_heading_levels),
    }
    if user_row:
        for key in list(defaults):
            if user_row.get(key) is not None:
                defaults[key] = bool(user_row[key])
    return SimpleNamespace(**defaults)


def read_user_switch_rows(db_file: Path) -> Dict[str, dict]:
    """**只读**读 user_settings 的清洗开关（缺行 = 用部署默认）"""
    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        cur = con.execute(
            "SELECT user_id, clean_simplify_formula, clean_normalize_spacing, "
            "clean_normalize_heading_levels FROM user_settings"
        )
        out: Dict[str, dict] = {}
        for user_id, formula, spacing, heading in cur.fetchall():
            out[user_id] = {
                "clean_simplify_formula": formula,
                "clean_normalize_spacing": spacing,
                "clean_normalize_heading_levels": heading,
            }
        return out
    finally:
        con.close()


def read_hand_edited_note_ids(db_file: Path) -> set[str]:
    """**只读**：哪些笔记的产物被用户手改过（存在 `user_edit` 版本）

    ## 为什么要单独标出来

    本次给所有存量快照都按 **v1** 打戳（"没戳 ⇒ v1"，见
    `cleaning_service.producing_rules_version`）。但 `clean.md` 是**工作副本**：
    用户可以在界面上直接编辑它（`note_service.save_note_content` → `user_edit`
    版本）。这类笔记的当前内容因此是"v1 规则产物 + 人的改动"，
    按 v1 打戳**只是近似** —— 精确到"这段字符是谁写的"需要 per-content 的戳，
    现在没有这层信息（标 `待证`）。

    所以脚本不隐瞒：凡有 `user_edit` 版本历史且本次会被改的笔记，都在报告里
    标 `⚠手改过` 并计入"执行注意"。
    """
    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        try:
            cur = con.execute("SELECT DISTINCT note_id FROM note_versions WHERE source = 'user_edit'")
        except sqlite3.OperationalError:
            # 演练用的精简库可能没有 note_versions：那时"没有手改历史"就是事实
            return set()
        return {row[0] for row in cur.fetchall()}
    finally:
        con.close()


def read_product_text(object_name: str, settings) -> str:
    """按**生产同一套**读取路径读产物（本地 Vault / MinIO 都由 storage_service 决定）"""
    from app.services.storage_service import get_object_bytes

    data = get_object_bytes(settings.minio_bucket_markdown, object_name)
    return data.decode("utf-8")


# ============================================================
# 差异分类（报表用；判据独立实现，不复用 cleaning_service 的正则）
# ============================================================

_ATX_RE = re.compile(r"^(#{1,6})(\s+)(.*)$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def headings(text: str) -> List[Tuple[int, str]]:
    """`[(层级, 标题文字)]`；围栏内的 `# 注释` 不算标题"""
    out: List[Tuple[int, str]] = []
    in_fence = False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _ATX_RE.match(line)
        if match and match.group(3).strip():
            out.append((len(match.group(1)), match.group(3).strip()))
    return out


def detect_h1_demotion(before: List[Tuple[int, str]], after: List[Tuple[int, str]]) -> List[str]:
    """H1 降层：任一标题层级变小 ⇒ 违规（审计 §6.7 的验收判据）"""
    if len(before) != len(after):
        return [f"标题数量变化 {len(before)} → {len(after)}（顺序配对不成立）"]
    return [f"h{bl} → h{al}：{bt}" for (bl, bt), (al, _at) in zip(before, after, strict=True) if al < bl]


def detect_h2_first_heading(before: List[Tuple[int, str]], after: List[Tuple[int, str]]) -> List[str]:
    """H2 首标题：原文首标题 `#`、新产物首标题变 `##`+ ⇒ 违规"""
    if not before or not after:
        return []
    if before[0][0] == 1 and after[0][0] >= 2:
        return [f"首标题 h1 → h{after[0][0]}：{before[0][1]}"]
    return []


def classify_change(old: str, new: str) -> str:
    """给一处行改动打类别（报表"前 3 处"里显示它）

    判据顺序即优先级：一行可能同时满足多条（比如标题行尾还有空白），
    按"改动意图最明确"的那条归类。
    """
    old_head, new_head = _ATX_RE.match(old), _ATX_RE.match(new)
    if old_head and new_head and old_head.group(3) == new_head.group(3):
        # 标题文字一字不差、只有 `#` 数量变了 ⇒ 就是"标题重排"本身
        return "标题重排"
    if old.rstrip() == new and old != new:
        return "行尾空白"
    if re.sub(r" {2,}", " ", old) == new:
        return "行内空格"
    if old.count("$") > new.count("$"):
        # `$…$` 被拍平成纯文本：`$` 的个数一定减少（判据不必复刻公式规则本身）
        return "公式简化"
    return "其它"


def diff_changes(before_text: str, after_text: str) -> List[Tuple[str, str, str]]:
    """逐行找出"改了哪些行"，返回 `[(类别, 旧行, 新行)]`

    ## 为什么先按"去掉行尾空白"对齐、再回头比对原文

    同一篇里常常**同时**发生两件事：减法规则删掉几行（页码/页眉）＋ 行尾空白被
    trim。若直接对原始行做 `SequenceMatcher`，删除会把后面的行错位配对，
    一次 `正文  ` → `正文` 的 trim 就被淹成"其它"（本脚本第一版正是这样，
    报表里 269 行行尾空白只剩几十行可读）。

    所以：先在 `rstrip()` 之后的文本上对齐（trim 被"抹平"，对齐不受干扰），
    再在相等段里回头比对**原始行** → trim 单独成条；不相等段才报删除/新增。
    """
    before_lines = before_text.split("\n")
    after_lines = after_text.split("\n")
    norm_before = [line.rstrip() for line in before_lines]
    norm_after = [line.rstrip() for line in after_lines]

    changes: List[Tuple[str, str, str]] = []
    matcher = difflib.SequenceMatcher(None, norm_before, norm_after, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                old, new = before_lines[i1 + k], after_lines[j1 + k]
                if old != new:
                    changes.append((classify_change(old, new), old, new))
            continue
        old_block, new_block = before_lines[i1:i2], after_lines[j1:j2]
        paired = min(len(old_block), len(new_block))
        for k in range(paired):
            changes.append((classify_change(old_block[k], new_block[k]), old_block[k], new_block[k]))
        for old in old_block[paired:]:
            changes.append(("删除行（减法规则）", old, ""))
        for new in new_block[paired:]:
            changes.append(("新增行", "", new))
    return changes


# ============================================================
# 演练：算出一篇会变成什么
# ============================================================


def plan_note(row: NoteRow, options: SimpleNamespace, settings) -> NotePlan:
    """读产物 → 跑现行规则 → 算差异 / 门禁（**不写任何东西**）"""
    from app.services.cleaning_service import (
        clean_rules,
        producing_rules_version,
        simplify_inline_math,
    )

    plan = NotePlan(row=row, producing_version=producing_rules_version(row.metadata))
    guard_target_path(row.clean_md_path, allow_trash=row.has_trash_path)

    try:
        before = read_product_text(row.clean_md_path, settings)
    except Exception as exc:  # noqa: BLE001 - 读不到就跳过并说明原因，不中断其余笔记
        plan.exists = False
        plan.skippable_reason = f"读不到产物: {type(exc).__name__}: {exc}"
        return plan

    after, stats = clean_rules(before, settings_override=options)
    # 幂等门禁：对**新产物**再跑一次，必须一个字都不改
    after2, stats2 = clean_rules(after, settings_override=options)

    plan.before_text = before
    plan.after_text = after
    plan.stats_before = stats
    plan.stats_after = stats2
    plan.changes = diff_changes(before, after)
    plan.idempotent = after2 == after and not any(stats2.get(k, 0) for k in stats2)

    before_head, after_head = headings(before), headings(after)
    plan.h1 = detect_h1_demotion(before_head, after_head)
    plan.h2 = detect_h2_first_heading(before_head, after_head)

    # 信息项：公式规则**若**打开会改多少行（默认关，永不在这里打开）
    plan.stats_formula_on = {"formula_simplified": count_formula_lines(before, simplify_inline_math)}
    return plan


def count_formula_lines(text: str, simplify_inline_math) -> int:
    """只数"行内公式可被简化"的**行**数（用规则自己的判据，不另写一套）

    围栏块 / `$$` 块整块跳过 —— 与 `clean_rules` 第 7 步同一套块判据。
    """
    count = 0
    in_code = in_math = False
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code = not in_code
            continue
        if stripped.startswith("$$"):
            if not (stripped.endswith("$$") and len(stripped) > 2):
                in_math = not in_math
            continue
        if in_code or in_math:
            continue
        _new, n = simplify_inline_math(line)
        if n:
            count += 1
    return count


def build_plans(rows: Iterable[NoteRow], db_file: Path, settings) -> List[NotePlan]:
    switch_rows = read_user_switch_rows(db_file)
    hand_edited = read_hand_edited_note_ids(db_file)
    plans: List[NotePlan] = []
    for row in rows:
        options = clean_options_for(settings, switch_rows.get(row.user_id))
        plan = plan_note(row, options, settings)
        plan.hand_edited = row.note_id in hand_edited
        plans.append(plan)
    return plans


# ============================================================
# 报表
# ============================================================


def _sum_stats(plans: Iterable[NotePlan], attr: str) -> Dict[str, int]:
    total: Dict[str, int] = {}
    for plan in plans:
        for key, value in getattr(plan, attr).items():
            total[key] = total.get(key, 0) + int(value or 0)
    return total


def print_plan(plans: List[NotePlan], *, verbose: bool = False) -> None:
    """逐篇打印"会被改多少行 + 前 3 处 diff 摘要" """
    changed = [p for p in plans if p.changed]
    skipped = [p for p in plans if not p.exists]
    print("")
    print("=" * 78)
    print(f"逐篇演练（{len(plans)} 篇参与，{len(changed)} 篇会被改，{len(skipped)} 篇读不到）")
    print("=" * 78)
    for plan in plans:
        name = plan.row.clean_md_path
        tag = "[回收站]" if plan.row.trashed else ""
        if plan.hand_edited:
            tag += "[手改过]"
        if not plan.exists:
            print(f"  SKIP {tag}{name}\n       {plan.skippable_reason}")
            continue
        if not plan.changed:
            print(f"  --   {tag}{name}  无改动（已是现行规则的产物）")
            continue
        breakdown: Dict[str, int] = {}
        for kind, _old, _new in plan.changes:
            breakdown[kind] = breakdown.get(kind, 0) + 1
        detail = "、".join(f"{k} {v} 行" for k, v in sorted(breakdown.items(), key=lambda kv: -kv[1]))
        print(f"  CHG  {tag}{name}")
        print(
            f"       会改 {len(plan.changes)} 行（{detail}）｜"
            f"统计: 标题 {plan.stats_before.get('heading_levels_fixed', 0)} / "
            f"空格 {plan.stats_before.get('spacing_normalized', 0)} / "
            f"尾空白 {plan.stats_before.get('whitespace_trimmed', 0)}｜"
            f"当前产物规则版本: v{plan.producing_version}"
        )
        limit = len(plan.changes) if verbose else 3
        for kind, old, new in plan.changes[:limit]:
            print(f"        · [{kind}] -{old!r}")
            print(f"                   +{new!r}")


def _display_width(text: str) -> int:
    """终端显示宽度（中文按 2 列算；否则报表会歪）"""
    import unicodedata

    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _display_width(text))


def _rpad(text: str, width: int) -> str:
    return " " * max(0, width - _display_width(text)) + text


def print_metric_table(plans: List[NotePlan], *, settings) -> None:
    """五条验收指标的前后对照表（审计 §6.4 / §6.7 口径）"""
    before = _sum_stats(plans, "stats_before")
    after = _sum_stats(plans, "stats_after")
    formula_on = _sum_stats(plans, "stats_formula_on")
    h1_before = sum(len(p.h1) for p in plans)
    h2_before = sum(len(p.h2) for p in plans)

    print("")
    print("=" * 78)
    print("前后对照（5 条指标）｜“重跑后”= 对本次产物再跑一次规则的读数，必须是 0")
    print("=" * 78)
    print(f"  {_pad('指标', 30)}{_rpad('当前', 8)}{_rpad('重跑后', 10)}")
    print(f"  {'-' * 46}")
    for key, label in _METRIC_ROWS:
        left = before.get(key, 0)
        right = after.get(key, 0)
        extra = ""
        if key == "formula_simplified":
            extra = f"   ⓘ 开关默认关；若打开可简化 {formula_on.get('formula_simplified', 0)} 行"
        print(f"  {_pad(label, 30)}{_rpad(str(left), 8)}{_rpad(str(right), 10)}{extra}")
    print(f"  {_pad('H1 降层（处）', 30)}{_rpad(str(h1_before), 8)}{_rpad('0', 10)}")
    print(f"  {_pad('H2 首标题（处）', 30)}{_rpad(str(h2_before), 8)}{_rpad('0', 10)}")
    print("")


def gate_failures(plans: List[NotePlan]) -> List[str]:
    """门禁判据（不通过就**不写**）：H1/H2 = 0、幂等、没有 0 改动的"结构变化" """
    problems: List[str] = []
    for plan in plans:
        name = plan.row.clean_md_path
        if plan.h1:
            problems.append(f"{name}: H1 降层 {plan.h1[:3]}")
        if plan.h2:
            problems.append(f"{name}: H2 首标题 {plan.h2[:3]}")
        if not plan.idempotent:
            problems.append(f"{name}: 规则**不幂等**（再跑一次仍有改动）")
    return problems


def assert_originals_untouched(before: Dict[str, Tuple[int, float]], storage_root: Path) -> List[str]:
    """断言原文的 mtime/size 一个都没变（`README.md:53` 的承诺）"""
    problems: List[str] = []
    for object_name, (size, mtime) in before.items():
        from app.services.storage_service import resolve_local_path

        try:
            path = resolve_local_path("markdown", object_name)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{object_name}: 解析本地路径失败 {exc}")
            continue
        if not path.exists():
            problems.append(f"{object_name}: 原文不见了")
            continue
        stat = path.stat()
        if stat.st_size != size or abs(stat.st_mtime - mtime) > 1e-6:
            problems.append(f"{object_name}: 原文被改（size {size}→{stat.st_size} / mtime 变了）")
    return problems


def original_stats(plans: List[NotePlan]) -> Dict[str, Tuple[int, float]]:
    """记录参与笔记的**原文对象**的 (size, mtime)，收尾时比对

    两个都收：`original_md_path`（转换产物 `{base}.md`，清洗的输入）与
    `original_file_path`（上传的原件，如 `source/x.pdf`）。
    `README.md:53` 的承诺是"原始文件**与其转换结果**永远保留"。
    """
    from app.services.storage_service import resolve_local_path

    out: Dict[str, Tuple[int, float]] = {}
    for plan in plans:
        for object_name in (plan.row.original_md_path, plan.row.original_file_path):
            if not object_name or object_name in out:
                continue
            try:
                path = resolve_local_path("markdown", object_name)
            except Exception:  # noqa: BLE001 - 解析失败留给收尾断言报告
                continue
            if path.exists():
                stat = path.stat()
                out[object_name] = (stat.st_size, stat.st_mtime)
    return out


# ============================================================
# 真写：快照 → 逐篇覆盖
# ============================================================


def create_db_snapshot(db_file: Path) -> Path:
    """给真库做一份 `VACUUM INTO` 快照到 `_backup/<时间戳>-clean-rerun/` 并校验"""
    from app.services.backup_service import create_snapshot, verify_snapshot

    target = create_snapshot(db_file, "clean-rerun")
    info = verify_snapshot(target)
    print(f"  数据库快照: {target}")
    print(f"  integrity_check = {info['integrity']}  行数 = {info['counts']}")
    if info["integrity"] != "ok":
        raise GuardError(f"数据库快照完整性校验失败: {info['integrity']}")
    return target


def rollback_instructions(changed_count: int) -> str:
    """`--apply` 收尾打印的回滚说明（**三步**，缺一步都不算回滚）

    ## 为什么必须写成三步，而不是「或把整库回退到刚才的备份目录」（审计乙 P1-4）

    `clean.md` 是 **vault 里的文件**（`upload_bytes(settings.minio_bucket_markdown, ...)`），
    而 `_backup/<时间戳>-clean-rerun/` 里那份是 **DB 的 `VACUUM INTO` 快照**，
    只含 `note_versions` 的**行**。所以：

    - 只恢复库 ⇒ `changed_count` 篇文件**一个都不会变回旧内容**（人以为回滚了，
      实际笔记还是新的），而且库里本次那 `changed_count` 行快照指针会被覆盖回
      旧状态 ⇒ vault 里那 `changed_count` 份 `v{N}.md` 变成**孤儿文件**；
    - 只恢复文本（逐篇 `restore_version`）⇒ 正确，且它自己会在恢复前先拍一份
      当前内容的新快照，所以**再做一次也不丢东西**。

    于是：DB 快照的用途被收窄成"快照指针本身坏了"这一种场景（行丢了、路径错了）。
    把它写成「一步就能整库回退」会让下一个人在真出问题时走错那一步 —— 而这一步的代价
    正好是"看起来回滚了、其实没回滚"。

    ## 第三步（2026-11-23 复审 D-04/D-05）：回滚文本**之后**必须重建 chunks

    这是本轮最典型的"一条不变量修好一处、漏掉另一处"：R3 学会了"改了文本要重建索引"，
    R4 学会了"怎么把文本改回去"，**没有一处**说"改回去之后也要重建索引"。chunk 的
    `char_start:char_end` 是按**当时的** `clean.md` 算的，把 `changed_count` 篇正文
    换回旧版而不重建，偏移立刻又对不上内容 —— 正是 2026-11-22 那次
    662/740（24 篇口径）/ 693/897（全库）个 chunk 不变量被破坏的形态。

    另外判据必须是字符串 `'1'`：库里存的是 `'1'`（真库实测 24 行），写成 `v1`
    查出来是 0 行 —— 照做的人会得出"没有可回滚的快照"这个反结论。

    Args:
        changed_count: 本次真正被覆盖的篇数（= 有快照可回滚的篇数）
    """
    return f"""全部完成。回滚是**三步**，顺序不能省：
  ① 文本（**只有这一步**真的把笔记换回旧内容）：逐篇 `restore_version` 回到本次快照。
     目标行这样查（`clean_rules_version` 存的是**字符串 '1'**，不是 `v1` ——
     写成 `='v1'` 会查出 0 行，看起来像"没有快照"）：
         SELECT note_id, user_id, version_number FROM note_versions
          WHERE source='auto_clean' AND clean_rules_version='1';
     本次共 {changed_count} 篇。`restore_version(note_id, version_number, user_id, db)`
     要的是**整数版本号**（上一条 SQL 的 `version_number`，不是 version id），
     内容文件在 vault 的 `history/versions/{{note_id}}/v{{N}}.md`。
     `restore_version` 会在覆盖前先把**当前**内容再拍一份快照，所以重复做不丢东西。
  ② 库（**只**在「快照指针本身损坏」时才用）：`_backup/<时间戳>-clean-rerun/` 里那份
     `VACUUM INTO` 快照可以整体回退库 —— 但用途仅限修指针（行丢了 / 路径写错）。
  ③ 重建 chunks + 自检（**回滚文本之后必须做**）：chunk 的 `char_start:char_end` 是按
     当时的 `clean.md` 算的，正文换回旧版而不重建，偏移立刻又对不上内容
     （2026-11-22 那次就是 662/740 个 chunk 不变量被破坏的形态）：
         python scripts/index_chunks.py --note <①查到的 note_id 逗号分隔>
         python scripts/index_chunks.py --verify        # 期望：不变量违规 0 条
     （等价写法：`python scripts/index_chunks.py --only-stale`，按整篇指纹跳过没变的篇。）
  ⚠️ **DB 快照不含 `clean.md` 本身**（它是 vault 里的文件，不在库里）：只恢复库
     不会把任何一篇文件换回旧内容，反而会把本次 {changed_count} 行快照指针覆盖回旧状态，
     留下 {changed_count} 份孤儿快照文件。
  ⚠️ 备份必须用 `VACUUM INTO`：真库是 WAL 模式，直接复制主库文件会**静默丢掉**
     只在 `-wal` 里的行（实测 53 行变 33 行）。"""


async def _ensure_schema() -> None:
    """确保 `note_versions.clean_rules_version` 列存在（`create_all` 不会 ALTER 已有表）

    与 app 启动路径**同一套**迁移（`database._migrate_sqlite`），所以这里调
    `init_db()`：幂等、只补缺失的列、绝不删改已有数据。

    ⚠️ 但"只加一列"这件事**没有脚本化的回退**（要撤得 `ALTER TABLE ... DROP COLUMN`，
    而删列是破坏性动作，本脚本不做；旧代码也读不到这一列，没有回退的必要）。
    真正的回退点是 `note_versions` 的**行** —— 那在 DB 快照里，不在 schema 里。
    """
    from app import database as db_mod

    await db_mod.init_db()


def ensure_rules_version_column(db_file: Path) -> None:
    """检查列是否已存在（`init_db` 之后再查一次，缺则中止）"""
    con = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(note_versions)")}
    finally:
        con.close()
    if "clean_rules_version" not in cols:
        raise GuardError(
            "note_versions.clean_rules_version 列不存在 —— 先跑 app 的 init_db() 再重试；"
            "否则快照无法打戳，本脚本拒绝覆盖"
        )


async def _snapshot_version(row: NoteRow, content: str, producing_version: str, rules_version: str) -> None:
    """覆盖前先落一份 `auto_clean` 版本快照（**带 `clean_rules_version`**）"""
    from app.database import get_session_factory
    from app.models.note_version import VersionSource
    from app.services.version_service import version_service

    async with get_session_factory()() as db:
        await version_service.create_version(
            note_id=row.note_id,
            user_id=row.user_id,
            content=content,
            source=VersionSource.AUTO_CLEAN.value,
            db=db,
            clean_rules_version=producing_version,
            change_summary=f"rerun clean rules v{producing_version} -> v{rules_version}",
        )


async def _stamp_metadata(row: NoteRow, rules_version: str) -> None:
    """把"这篇产物由哪套规则产出"写进 `note.metadata_`（并写穿 Vault meta 镜像）

    不动 `status` / `updated_at` 之外的东西：清洗产物本身变了，状态仍是 cleaned。
    """
    from app.database import get_session_factory
    from app.models.note import Note
    from app.services.vault_meta import write_note_meta

    async with get_session_factory()() as db:
        note = await db.get(Note, row.note_id)
        if note is None:
            return
        merged = dict(note.metadata_ or {})
        merged["clean_rules_version"] = rules_version
        # 必须整体赋值：JSON 列检测不到"原地 dict 被改"
        note.metadata_ = merged
        await db.commit()
        await db.refresh(note)
        write_note_meta(note)


async def _apply_one(plan: NotePlan, settings, rules_version: str) -> Optional[str]:
    """对一篇执行"先快照 → 再覆盖 → 再打戳"，返回失败说明（None = 成功）

    ⚠️ 顺序是硬的：**快照失败就不覆盖**。这是 C2→C3 那条约束的落点
    （没有 `clean_rules_version` 的覆盖 = 不可追溯的覆盖）。
    """
    from app.services.storage_service import upload_bytes

    row = plan.row
    try:
        await _snapshot_version(row, plan.before_text, plan.producing_version, rules_version)
    except Exception as exc:  # noqa: BLE001 - 快照失败必须单独报出来
        return f"{row.clean_md_path}: 版本快照创建失败，**未覆盖**（{type(exc).__name__}: {exc}）"

    try:
        # 只有 `output/markdown/*.clean.md` 能走到这里（见 `guard_target_path`）
        upload_bytes(
            settings.minio_bucket_markdown,
            row.clean_md_path,
            plan.after_text.encode("utf-8"),
            content_type="text/markdown; charset=utf-8",
        )
    except Exception as exc:  # noqa: BLE001
        return f"{row.clean_md_path}: 写入失败（快照已留，可回滚）{type(exc).__name__}: {exc}"

    try:
        # 打戳：下次清洗据此给 auto_clean 快照写正确的 clean_rules_version
        await _stamp_metadata(row, rules_version)
    except Exception as exc:  # noqa: BLE001
        return f"{row.clean_md_path}: 产物已覆盖但笔记戳未写入（{type(exc).__name__}: {exc}）"
    return None


async def _apply_all(plans: List[NotePlan], db_file: Path, settings, rules_version: str) -> List[str]:
    """**同一个事件循环**里跑完整个 apply 阶段

    ⚠️ 不能一篇一个 `asyncio.run`：`app.database` 的 engine / session factory 是
    `lru_cache` 单例，连接池里的连接绑定在**创建它的那个 loop** 上，
    第二个 `asyncio.run` 再用同一个引擎会报 "attached to a different loop"。
    （这类问题在单测里出现不了 —— 它只在"脚本里连续多次 `asyncio.run`"时炸。）
    """
    await _ensure_schema()
    ensure_rules_version_column(db_file)

    failures: List[str] = []
    done = 0
    for plan in plans:
        if not plan.changed:
            continue
        failure = await _apply_one(plan, settings, rules_version)
        if failure:
            failures.append(failure)
            continue
        done += 1
        print(f"  OK   {plan.row.clean_md_path}", flush=True)
    print(f"\n已覆盖 {done} 篇，失败 {len(failures)} 篇")
    return failures


def apply_plans(plans: List[NotePlan], db_file: Path, settings) -> List[str]:
    """逐篇：先快照 → 再覆盖 → 再打戳。返回失败清单（空 = 全部成功）"""
    import asyncio

    from app.services.cleaning_service import current_rules_version

    return asyncio.run(_apply_all(plans, db_file, settings, current_rules_version()))


# ============================================================
# 入口
# ============================================================


def _confirm(prompt: str, *, skip: bool) -> bool:
    if skip:
        print(f"{prompt} [--yes] 自动确认")
        return True
    if not sys.stdin.isatty():
        print("非交互环境且未给 --yes ⇒ 不写任何东西（这是有意的）", file=sys.stderr)
        return False
    answer = input(f"{prompt} 输入 yes 继续: ").strip().lower()
    return answer == "yes"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="存量清洗产物重跑（C3）：默认 dry-run，只读；--apply 才真写",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--apply", action="store_true", help="真写（先备份库、逐篇先快照再覆盖）")
    parser.add_argument("--yes", action="store_true", help="跳过交互确认（只给 lead 审阅后用）")
    parser.add_argument(
        "--include-trashed",
        action="store_true",
        help="连回收站里的 3 篇一起处理（默认跳过；实测它们本来就无可改）",
    )
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 篇（演练用，0=全部）")
    parser.add_argument("--notes", default="", help="只处理指定 note_id（逗号分隔）")
    parser.add_argument("--verbose", action="store_true", help="每篇打印全部行改动（不只是前 3 处）")
    args = parser.parse_args(argv)

    from app.config import get_settings

    settings = get_settings()

    try:
        db_file = resolve_db_file(settings)
    except GuardError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    if not db_file.exists():
        print(f"错误: 数据库不存在: {db_file}", file=sys.stderr)
        return 1
    storage_root = settings.get_vault_dir()

    total_rows, trashed_rows = count_rows(db_file)
    print(f"数据库: {db_file}")
    print(f"Vault : {storage_root}（backend={settings.storage_backend}）")
    print(f"清洗规则集版本: v{_current_version()}（上一版 v1 = C1 之前，隐式）")
    print(
        f"有清洗产物的笔记: {total_rows} 篇"
        f"（其中回收站 {trashed_rows} 篇{'，本次参与' if args.include_trashed else '，默认跳过'}）"
    )

    try:
        rows = read_note_rows(db_file, include_trashed=args.include_trashed)
    except sqlite3.OperationalError as exc:
        print(f"错误: 读库失败（{exc}）。若库正被独占，请先停服务再演练。", file=sys.stderr)
        return 1

    wanted = {x.strip() for x in args.notes.split(",") if x.strip()}
    if wanted:
        rows = [r for r in rows if r.note_id in wanted]
    if args.limit and args.limit > 0:
        rows = rows[: args.limit]
    if not rows:
        print("没有参与本次演练的笔记（检查 --notes / --include-trashed）")
        return 0

    try:
        plans = build_plans(rows, db_file, settings)
    except GuardError as exc:
        print(f"硬守卫不通过，未写任何东西（也不建议改规则绕过）: {exc}", file=sys.stderr)
        return 1
    print_plan(plans, verbose=args.verbose)
    print_metric_table(plans, settings=settings)

    changed = [p for p in plans if p.changed]
    problems = gate_failures(plans)
    if problems:
        print("门禁未通过 ⇒ 不写任何东西：", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return EXIT_GATE_FAILED

    if not changed:
        print("结果: **无可改** —— 存量产物已经是现行规则的产出（幂等 ⇒ 再跑 --apply 也是 no-op）。")
        return 0

    print(f"结论: 共 {len(changed)} 篇会被改；H1 降层 0、H2 首标题 0、规则幂等已自证。")

    # ---- 执行注意（不是门禁，是"人要拍板的事"）----
    notes: List[str] = []
    edited = [p for p in changed if p.hand_edited]
    if edited:
        notes.append(
            f"{len(edited)} 篇产物有 `user_edit` 版本历史（可能被手改过）—— 本次快照"
            "仍按 v1 打戳，属**近似**：精确到'这段字符是谁写的'需要 per-content 戳，现在没有"
        )
    mis_stamped = [p for p in changed if p.producing_version == _current_version()]
    if mis_stamped:
        notes.append(
            f"{len(mis_stamped)} 篇的戳已是当前版本但内容仍会被改 —— 戳与内容不符，"
            "**执行前请人工看这几篇**（多半是 v2 之后手改过 clean.md）"
        )
    if notes:
        print("")
        print("执行注意：")
        for line in notes:
            print(f"  ⚠ {line}")

    if not args.apply:
        print("")
        print("这是 **dry-run**：没有写任何文件、也没有写库。")
        print("要真写：`python scripts/rerun_clean.py --apply`（会先备份库，再逐篇先快照后覆盖）")
        return 0

    # ---- 真写 ----
    print("")
    print(f"即将覆盖 {len(changed)} 篇 clean.md（只碰 output/markdown/*.clean.md，原文不动）")
    if not _confirm(f"确认对 {len(changed)} 篇执行覆盖？", skip=args.yes):
        print("已取消，未写任何东西。")
        return 0

    originals_before = original_stats(plans)
    try:
        create_db_snapshot(db_file)
    except Exception as exc:  # noqa: BLE001 - 备份失败必须中止（不能裸奔）
        print(f"错误: 数据库快照失败，中止（未改任何文件）: {exc}", file=sys.stderr)
        return 1

    failures = apply_plans(plans, db_file, settings)

    # 收尾断言：① 原文 mtime 未变 ② 再跑一次是 no-op
    untouched_problems = assert_originals_untouched(originals_before, storage_root)
    print("")
    print("收尾断言：")
    if untouched_problems:
        print("  ✗ 原文被改动（README.md:53 的承诺被破坏）:", file=sys.stderr)
        for problem in untouched_problems:
            print(f"    - {problem}", file=sys.stderr)
        return EXIT_GATE_FAILED
    print(f"  ✓ 原文未改动（{len(originals_before)} 个原文对象的 size/mtime 一致）")

    after_plans = build_plans(rows, db_file, settings)
    remaining = [p for p in after_plans if p.changed]
    print_metric_table(after_plans, settings=settings)
    if remaining:
        print(f"  ✗ 覆盖后仍有 {len(remaining)} 篇有改动（非幂等）:", file=sys.stderr)
        for plan in remaining[:5]:
            print(f"    - {plan.row.clean_md_path}: {len(plan.changes)} 行", file=sys.stderr)
        return EXIT_GATE_FAILED
    print("  ✓ 幂等：再跑一次 --apply 是 no-op（本次产物已无可改）")

    if failures:
        print("", file=sys.stderr)
        print(f"部分笔记失败（{len(failures)} 篇）:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return EXIT_GATE_FAILED
    print("")
    print(rollback_instructions(len(changed)))
    return 0


def _current_version() -> str:
    from app.services.cleaning_service import current_rules_version

    return current_rules_version()


if __name__ == "__main__":
    raise SystemExit(main())
