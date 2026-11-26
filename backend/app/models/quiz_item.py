"""
题库模型模块

本模块定义了题库数据表模型，存储根据知识卡片生成的练习题。

主要职责：
- 定义题目类型枚举 QuestionType（选择题、填空题、简答题）
- 定义难度等级枚举 DifficultyLevel（简单、中等、困难）
- 定义题库表结构，关联用户、知识卡片和笔记
- 定义 SM-2 间隔重复调度参数（间隔、重复次数、舒适度因子等）

设计决策：
- 使用枚举类型约束 question_type 和 difficulty，避免无效值
- options 字段存储 JSON 字符串（选择题的选项列表）
- explanation 存储题目解析，辅助学习理解
- SM-2 参数（interval, repetition, easiness_factor, next_review_at）存储在题目表上，
  避免额外的 JOIN 查询
- next_review_at 默认为题目创建时间，即新题目立即可复习
- metadata_ 字段使用 JSON 类型，映射到数据库列名为 metadata
"""

import enum
from datetime import datetime
from typing import Any, Dict, Optional

from sqlalchemy import Enum, String, Text, JSON, Integer, Float, ForeignKey, Boolean, text
from sqlalchemy.orm import Mapped, mapped_column

from .base import BaseModel, TZDateTime


class QuestionType(str, enum.Enum):
    """
    题目类型枚举

    标识题目的形式，决定答题和判分方式：
    - choice: 选择题，4个选项1个正确答案
    - fill_blank: 填空题，关键概念留空
    - short_answer: 简答题，要求简明扼要回答
    """

    choice = "choice"
    fill_blank = "fill_blank"
    short_answer = "short_answer"


class DifficultyLevel(str, enum.Enum):
    """
    难度等级枚举

    标识题目的难度，用于间隔重复算法调整复习频率：
    - easy: 简单，基础概念回忆
    - medium: 中等，需要理解和应用
    - hard: 困难，需要综合分析和推理
    """

    easy = "easy"
    medium = "medium"
    hard = "hard"


class QuizItem(BaseModel):
    """
    题库模型

    对应数据库中的 quiz_items 表。
    每条记录代表根据知识卡片生成的一道练习题。

    Attributes:
        id: UUID 主键（继承自 BaseModel）
        user_id: 所属用户 ID，外键关联 users 表
        card_id: 关联知识卡片 ID，外键关联 knowledge_cards 表
        note_id: 来源笔记 ID，外键关联 notes 表
        question_type: 题目类型（选择题/填空题/简答题）
        difficulty: 难度等级（简单/中等/困难）
        question: 题目内容
        answer: 正确答案
        options: 选择题选项（JSON 字符串），仅选择题有值
        explanation: 题目解析
        metadata_: 扩展元数据（JSON 格式）
        created_at: 创建时间（继承自 BaseModel）
        updated_at: 更新时间（继承自 BaseModel）
    """

    __tablename__ = "quiz_items"

    user_id: Mapped[str] = mapped_column(String, ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    # 来源卡片 ID。
    #
    # ⚠️ **可空是 2026-10-22 改的**（此前 `nullable=False`），原因是一个真实缺陷：
    #    重跑理解时 `understanding.py` 按 `note_id` 删题目，但**题目可以引用别的
    #    笔记的卡片**（`card_id` 指向的卡不属于本题的 `note_id`）。那类跨笔记题目
    #    按 `note_id` 删不到，于是紧接着 `DELETE FROM knowledge_cards` 撞外键，
    #    接口直接 500（实测全库 8 条跨笔记题目、影响 3 篇笔记）。
    #
    #    改成可空之后，重跑时把**别的笔记**引用本篇卡片的题目 `card_id` 置空
    #    （保留题目本身，只断掉指向即将被删的卡片的链）——
    #    与 `review_log.card_id`（`app/models/review_log.py:79-81`）同一手法，
    #    那里的注释已经写过这个道理：卡片会被重建，**题目/复习记录不该跟着消失**。
    #
    #    置空的语义是"这道题的原卡片已被重建，链接失效"，而不是"这道题没来源"。
    card_id: Mapped[Optional[str]] = mapped_column(String, ForeignKey("knowledge_cards.id"), index=True, nullable=True)
    # 来源笔记 ID；物理删除笔记时置 NULL（题目随卡片存亡，提升卡片时悬挂保留）
    note_id: Mapped[Optional[str]] = mapped_column(
        String, ForeignKey("notes.id", ondelete="SET NULL"), index=True, nullable=True
    )
    question_type: Mapped[QuestionType] = mapped_column(Enum(QuestionType), nullable=False)
    difficulty: Mapped[DifficultyLevel] = mapped_column(
        Enum(DifficultyLevel), default=DifficultyLevel.medium, nullable=False
    )
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    options: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    explanation: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    metadata_: Mapped[Optional[Dict[str, Any]]] = mapped_column("metadata", JSON, nullable=True)

    #: 产出这道题的**提示词版本**（阶段 4.6：溯源）
    #:
    #: 与 `knowledge_cards.prompt_version` 同一套取值（见 prompts.PROMPT_VERSIONS）。
    #: 允许 NULL：本列引入前的历史行与卡片同理，**不做回填** —— 填一个版本号
    #: 会让"未知"伪装成"第一版"，而按版本比较题目质量正是这一列的用途。
    prompt_version: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    # ---- 影子生成（2026-11 AI 审计 B1）----
    #
    # 卡片侧重跑早有影子保护（`services/shadow_promotion`：新卡先生成成影子，
    # 成功后单事务转正），**题目侧没有** —— 而"重新生成题目"会无条件删
    # `QuizItem` + `ReviewLog`（真库 243 条复习历史一次性丢光）。
    # 这两列就是把卡片侧那套搬到题目侧所需的全部字段。

    #: 是否为影子（生成中、尚未转正的题目）
    #:
    #: 影子题**不参与**复习队列与统计：`review_service` 的到期查询必须带
    #: `is_shadow == False`，否则用户会看到一批"还没确认"的新题插进复习流。
    #: NOT NULL DEFAULT 0 ⇒ 历史行全是"非影子"（语义明确，不用回填）。
    #:
    #: ## ⚠️ `server_default` 不是装饰（2026-11 审计乙 P1-6）
    #:
    #: 老库的这一列是由 `_migrate_sqlite` 的
    #: `ALTER TABLE quiz_items ADD COLUMN is_shadow BOOLEAN NOT NULL DEFAULT 0`
    #: 加上去的 ⇒ **库里有默认值**。而全新库由 `create_all` 建表，如果这里只写
    #: Python 侧的 `default=False`，建出来的列就**没有列默认**。两条路径不等价，
    #: 后果可复现（审计实测）：
    #:
    #:     老库: INSERT INTO quiz_items(... 不写 is_shadow ...) → 成功，0
    #:     新库: 同一条 INSERT                                   → IntegrityError
    #:
    #: ORM 正常路径会把 `default=False` 显式带上去，所以应用不炸；炸的是裸 SQL /
    #: `INSERT … SELECT` / 行拷贝 / 任何"按老库行为写"的脚本 —— 也就是
    #: **开发库（全新）炸、生产库（老库）不炸**，最难查的一类偏差。
    #: `text("0")` 而不是 `"0"`：渲染成 `DEFAULT 0`（与迁移语句逐字一致），
    #: 若写成字符串会渲染成 `DEFAULT '0'`，`PRAGMA table_info` 的 `dflt_value`
    #: 就对不上了。
    is_shadow: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("0"))

    #: 内容指纹（**题干 + 答案 + 题型** 的 sha256 前 32 位，**不含选项**）
    #:
    #: 算法见 `services/shadow_promotion.py::quiz_content_hash`（NFKC + 空白归一化，
    #: 所以模型只改空白/全角半角不算"内容变了"）。不含选项是刻意的：选项是呈现
    #: 方式，算进指纹会让"同题必删"，而它在复用时会被就地更新。
    #:
    #: 转正时用它判断"这题还是不是同一题"：同内容 ⇒ 保留该题的复习记录
    #: （间隔、重复次数、舒适度），否则删旧题并**同事务**删
    #: `ReviewState(item_type="quiz")`，否则会留下永不清除的孤儿状态
    #: （`note_service.purge_note` 已经这么做了，重跑这条路漏了）。
    #:
    #: 可空：本列引入前的历史行没有指纹（真库 3632 道**全部**如此，实测）。
    #: ⚠️ 与卡片侧不同，历史行**不**按"无法判定 ⇒ 保留"处理：题干/答案/题型都在
    #: 行上，"无法判定"在这里不成立，转正时会**现算**指纹再判定。照抄卡片侧
    #: 那条会让第一次重跑"旧题全留 + 新题全转正" ⇒ 题目翻倍。
    content_hash: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    # ---- SM-2 间隔重复调度参数 ----
    # 复习间隔（天），首次为1天
    interval: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    # 连续正确回忆次数，回忆失败时重置为0
    repetition: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 舒适度因子（最小1.3），反映题目对用户的难易程度
    easiness_factor: Mapped[float] = mapped_column(Float, default=2.5, nullable=False)
    # 下次复习时间，默认为创建时间（新题目立即可复习）
    next_review_at: Mapped[Optional[datetime]] = mapped_column(
        TZDateTime(timezone=True), nullable=True, default=None, index=True
    )
    # 上次复习时间
    last_reviewed_at: Mapped[Optional[datetime]] = mapped_column(TZDateTime(timezone=True), nullable=True, default=None)
    # 累计复习次数
    review_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
