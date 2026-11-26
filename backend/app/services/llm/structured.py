"""LLM 结构化输出校验（阶段 4.1 原文的一条，阶段 4 收尾时补上）

## 为什么需要它

`parse_json_tolerant` 保证的是"能从响应里抢救出一段 JSON"，**不保证字段符合约定**。
在此之前，字段层面的违规有两种处理方式，都不可取：

| 处理方式 | 例子 | 为什么不可取 |
|---|---|---|
| **静默强制转换** | `card_type` 不认识 → 当 `concept`；`question_type` 不认识 → 当 `choice` | "模型正在乱返回"这件事永远不可见。用户看到的是一堆概念卡，而没人知道其中一部分本该是别的类型 |
| **靠下游兜底** | 缺 `title` 的卡片由 4.9 入库门拦下 | 只覆盖卡片：题目、拓展、联合分析、关系**当时都没有**对应的门（本模块把四条路径全部接上） |

## 本模块的原则：逐条校验 + 报告，**不整批拒绝**

一次响应里有个别坏条目是常态（模型在长批次里偶尔漏字段）。
整批拒绝会把 29 条好的和 1 条坏的一起丢掉 —— 而"重试一次就全好了"是错觉，
代价是**再付一次全额费用**。因此这里的产物永远是
`valid`（可用的条目）+ `issues`（每条的问题与处置），由调用方决定怎么上报。

## 三种处置，必须区分

- `rejected`：**字段级硬伤**（缺标题/缺内容/选项形状不对），这条不能用；
- `coerced`：**枚举值不认识**（`card_type="formula_extra"`）——
  条目仍然可用，按默认值处理，但**必须被报告**；
- `flagged`：**违反可判规则**（B2/B4，2026-11-22）——条目仍然可用，
  但它违反了"能用代码判真假"的那几条约束（`title ⊆ content`、
  `source_text` 不是原文子串、`hard` 但卡片信息量不足…）。

把前两者混成一个"失败数"，就看不出"模型开始在枚举上胡说"这个信号 ——
而那正是提示词需要调整的前兆（与 4.6 的 `prompt_version` 配合使用：
按版本看 coerced 的比例，就能量化"这一版提示词的输出规范度"）。

`flagged` 与 `rejected` **必须分开**，理由是本轮审计最硬的一条结论：
**门决定"扔不扔"，不决定"生不生得出好的"**（`_agenttmp/ai-audit/04b-rebuttal.md` §C）。
把新规则直接做成拒收会触发影子转正的级联删除 —— 实测 40 字门槛
「等效删 1855 道题 + 751 行复习状态」。所以本轮所有新规则一律
**先 flag、不拒**，由调用方决定"重问一次"（`understanding_service` /
`understand_tasks` 的修复轮），而不是把卡片/题目丢掉。
"""

import logging
import re
from typing import Any, Callable, ClassVar, Dict, List, Optional, Sequence, Tuple, Type

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

logger = logging.getLogger("engramnote.llm")

#: 卡片类型白名单（与 `models.knowledge_card.CardType` 一致）
CARD_TYPES: Tuple[str, ...] = ("concept", "formula", "qa", "definition")
#: 题目类型白名单
QUESTION_TYPES: Tuple[str, ...] = ("choice", "fill_blank", "short_answer")
#: 难度白名单
DIFFICULTIES: Tuple[str, ...] = ("easy", "medium", "hard")
#: 判分结论白名单
VERDICTS: Tuple[str, ...] = ("correct", "partial", "incorrect")
#: 卡片关系类型白名单
RELATION_TYPES: Tuple[str, ...] = ("prerequisite", "subsequent", "contrast")

# ---------------------------------------------------------------------------
# B2/B4（2026-11-22）：可判规则的阈值与字段清单
# ---------------------------------------------------------------------------
#
# 这一节里的每个常量都对应一条**用代码能判真假**的约束。它们与提示词里的
# 散文是一一对应的两半：提示词负责"让模型知道"，这里的常量负责"知道它做没做到"。
#
# 阈值 120 的来历（不是拍脑袋）：真库 3632 道题按卡片 content 长度分组后的
# hard 产出率 —— <30 字 **0/1130**、30–59 **0.25%**、60–119 **0.95%**、
# ≥120 字 **4.2%**（17 倍）。转折点 ≈120 字 = 当前 content 均值（49.6 字）的 2.4 倍。
# 也就是说：**卡片信息量是 hard 的供给上限**，短卡上配 hard 只会造出"假难度"，
# 而假难度一旦进 FSRS 的调度就是不可纠正的噪声（D 是后验量，不是自报标签）。

#: `hard` 要求的最小卡片正文字数
HARD_MIN_CONTENT_CHARS = 120
#: `hard` 要求的最小信息跨度（要从卡片里取几处信息才能拼出答案）
HARD_MIN_HOPS = 3

# ---------------------------------------------------------------------------
# S3（2026-11-24）：卡片"厚度"的上下界（提示词 T1/T4 的判据那一半）
# ---------------------------------------------------------------------------
#
# 这几个数不是新定的口味，每一个都能指回一个已存在的量或一条实测：
#
# | 常量 | 值 | 来历 |
# |---|---|---|
# | `CARD_MIN_CONTENT_CHARS` | 120 | **就是** `HARD_MIN_CONTENT_CHARS`。低于它的卡在物理上出不了 hard（审计 §3：`<30 字` hard 0/1130、`≥120` 4.2%） |
# | `CARD_MAX_CONTENT_CHARS` | 180 | 与 `CARD_MAX_CHAPTER_RATIO` 联立：`300 字` 的章节（= 一个知识点名额的预算）里，180 字正好是 60% —— 再多就是"把整段抄成一张卡" |
# | `CARD_MIN_SOURCE_CHARS` | 100 | 一条"判据 + 处置"的完整规定，中文里通常 100 字以上；v2 实测出处 p50 只有 **71 字**（正文÷出处 1.07 ⇒ 71×1.07≈76，正好是 81 字天花板的来源） |
# | `CARD_MAX_SOURCE_CHARS` | 220 | 与 1.8 倍注水线联立：`180 / 100 = 1.8`，所以"正文 180 + 出处 100"是合法角落；上界给到 220 是**实测修正**（模型写出 204/207 字时不该被判违规） |
# | `CARD_MAX_SOURCE_RATIO` | 1.8 | v2 实测 正文÷出处 p50=1.07、p75=1.5、p90=2.1 ⇒ 1.8 落在 p75–p90 之间：不误伤改写的正常膨胀，能抓住"出处 40 字、正文 150 字" |
# | `CARD_MAX_CHAPTER_RATIO` | 0.6 | **章节级**读数（不是卡片级）：v2 实测 卡长÷章节长 p50=0.2、p75=0.4 ⇒ 0.6 在 p90 以上；它是"整章的卡合起来有没有把原文抄一遍"的界 |
#
# ⚠️ **这些规则全部只 `flagged`，不进入库门**（理由见 `card_rule_issues` 的说明：
# 门拒 ⇒ 影子转正把同名旧卡连同题目与复习记录一起级联删除）。

#: 卡片正文的下界（= hard 的最小卡长；两者必须相等，`test_card_length_gate` 钉住）
CARD_MIN_CONTENT_CHARS: int = HARD_MIN_CONTENT_CHARS
#: 卡片正文的上界（超过就是抄段落，见上表）
CARD_MAX_CONTENT_CHARS: int = 180
#: `source_text` 的下界（一条完整规定至少要这么长）
CARD_MIN_SOURCE_CHARS: int = 100
#: `source_text` 的上界（逐字比对要便宜到能手算）
#:
#: ⚠️ 220 而不是提示词里写的 200：**实测修正**。2026-11-25 的有界真跑里
#: （`_agenttmp/_s3_diag/run1.log`），模型写出的出处长度是 **204 / 207 字** ——
#: 恰好越过 200 这个整数界 2%–3.5%，于是 4 张卡被 flag、白付一轮定向重问，
#: 而重问改的是"2 个字"，不是判据想拦的东西（判据拦的是"把整页引过来"）。
#: 差 10%（20 字）以内不判：界的作用是拦数量级错误，不是逼模型对齐整数。
CARD_MAX_SOURCE_CHARS: int = 220
#: 正文 / 出处的最大倍数（反注水 W1）
CARD_MAX_SOURCE_RATIO: float = 1.8
#: 章节内所有卡的总字数 / 章节正文字数 的上界（反"把整段抄成一张卡"）
#:
#: ⚠️ 这一条**不是**卡片级规则，而是章节级读数（`report_card_lengths.py` 的
#: `coverage` 一栏 + `test_card_length_gate` 的判定）。实测理由：2026-11-25 的
#: 有界真跑里，卡片级的 W2 在"228 字的章节里写一张 152 字的卡（67%）"上误报 ——
#: 那一章只装得下一个知识点名额（`ceil(228/300) = 1`），把整段写成一张卡是
#: **唯一**写法，报它只会白付一轮重问且改不对。而放到章节级看，这个比值恰好
#: 就是"这一章的卡有没有把原文抄了一遍"的意思，且不与 T1 的上界重叠。
CARD_MAX_CHAPTER_RATIO: float = 0.6
#: 反注水 W2（章节内卡总字数 ≤ 章节正文 × 0.6）**开始生效**的最小章节正文字数
#:
#: 推导而不是拍脑袋：W2 的界是 `0.6 × 章节`，**只有界本身装得下一整张卡**时它才有意义
#: （否则"60% 的章节"比一张卡还短，规则恒真/恒假）。于是
#: `0.6 × 章节 >= CARD_MIN_CONTENT_CHARS = 120 ⇒ 章节 >= 200`。
#:
#: ⚠️ 每张卡的上界（`CARD_MAX_CONTENT_CHARS = 180`）已经拦住了"单卡抄整段"的
#: 极端形态，所以 W2 的价值只在章节级：**这一章的卡合起来**是不是把原文抄了一遍。
CARD_WATER_RATIO_MIN_CHAPTER_CHARS: int = 200
#: T3 两问"同一个问题换了说法"的相似度上界（**严格大于**才算命中）
#:
#: ## 2026-11-26 方向性修正（旧判据压在提示词自己要求的形态上）
#:
#: 旧口径 = 字二元组 Jaccard，`>= 0.6`，标点与疑问词都不去。实测
#: （`_agenttmp/x3/card_probe.py`，逐对打表）：
#:
#: | 配对 | 旧读数 | 旧结论 | 应该是 |
#: |---|---|---|---|
#: | 「浮充怎么判」/「浮充怎么办」= 提示词 T3 **要求的**那一对 | J = **0.6000** | 判重复 | 合规 |
#: | 同一对，各加一个「？」 | J = 0.4286 | 放过 | 合规（结论随一个标点翻转 ⇒ 判据不稳） |
#: | 真同义改写「浮充的运行方式怎么判断」/「怎样判断浮充这种运行方式」 | J = 0.3125 | **漏判** | 该判重复 |
#: | 垃圾问句 `["？","。"]` | bigram 空 | **静默通过** | 判不了（要说话） |
#: | 同一问句写两遍 | J = 1.0 | 判重复 | 判重复（唯一判对的一格） |
#:
#: 也就是说旧判据把合规判成违规、把违规判成合规 —— 方向是反的。
#: 根因不是阈值大小，而是**度量选错了**：提示词要求的两问本来就共用主语与前缀，
#: 只在"问的是哪个信息要素"上分叉（怎么判 / 怎么办）。任何面相似度都会把这种
#: 共用前缀判成重复，而"怎么判 / 怎么办"只差一个字 ⇒ 无论如何调阈值都躲不开。
#:
#: ## 新口径（三处一起改，缺一不可）
#:
#: 1. **主判据换成"问的是哪个信息要素"**（`CARD_QUESTION_ASK_PATTERNS`）。提示词逐字
#:    规定了一条问「是什么/怎么判」、一条问「为什么/怎么办/什么条件下不成立」——
#:    所以"要素"不是启发式猜测，而是提示词自己定义的分类。两条落在**不同要素**上
#:    ⇒ 直接判"不是同一个问题"（这正是合规形态），不再走到面相似度那一步。
#: 2. **面相似度只在同一要素内部用**（抓"换说法"）：先归一化（去标点 + 去问句
#:    骨架词，见 `CARD_QUESTION_STOPWORDS`），再取 `max(Jaccard, 短句覆盖率)`。
#:    覆盖率（`|A∩B| / min(|A|,|B|)`）是必需的：同义改写的两条长短往往差一截，
#:    Jaccard 被长的那条稀释到 0.31（漏判），而"短句的 bigram 几乎全被长句包含"
#:    恰恰是改写的样子。
#: 3. **判不了要说话**：任一侧去标点后不足 `CARD_QUESTION_MIN_BIGRAMS` 个 bigram
#:    ⇒ 返回 `None`（`card_rule_issues` 报一条「T3 判不了」），不再返回 `False`
#:    假装"不同"。
#:
#: 比较改成**严格大于**：0.6 这个数原本正好压在合规配对的取值上（0.6000），
#: `>=` 于是把"照提示词写"判成违规。现在等于阈值不算命中（边界用例见
#: `tests/test_understanding_service_card_rules.py::TestT3SimilarityDirection`）。
#:
#: ## 为什么改这个判据**不动任何存量数据**
#:
#: T3 与 T1/T4/W1 一样**只 flag、不进库门**（见 `card_rule_issues` 的说明）：
#: 违规卡照样入库，只在 `metadata.rule_flags` 里留痕、并触发一轮定向重问。
#: 所以调判据的代价上限是"一轮重问"，不是"删数据"。读数（score / Jaccard /
#: 覆盖率 / 各自问的要素）写进 flag 的 reason，报表侧可以先只读一段时间再决定
#: 要不要把它变成更强的判据。
CARD_QUESTION_MAX_SIMILARITY: float = 0.6

#: 判得了所需的最小 bigram 数（去标点后，少于这个数 ⇒ 「判不了」而不是「不同」）
#:
#: 3 的来历：两个字的问句（"浮充"）只有 1 个 bigram，任何相似度都无从谈起。
#: ⚠️ 这个门槛量的是**去标点后**的字数（不是去骨架词之后）—— 因为提示词要求的
#: 短配对「浮充怎么判」去骨架词后只剩 2 个 bigram，用后者当门槛会把合规配对
#: 判成"判不了"，等于换一种方式继续误伤。
CARD_QUESTION_MIN_BIGRAMS: int = 3

#: T3 归一化时去掉的"问句骨架词"（疑问词 + 请求套话）
#:
#: 它们出现在几乎每一个问句里，共用它们**不携带**"问的是不是同一件事"的信息 ——
#: 去掉之后剩下的才是内容。顺序无关（`_question_stopword_re` 会按长度降序拼装，
#: 所以「为什么」先于「什么」、「怎么样」先于「怎么」被吃掉）。
CARD_QUESTION_STOPWORDS: Tuple[str, ...] = (
    "为什么",
    "怎么样",
    "是什么",
    "请问",
    "简述",
    "说说",
    "谈谈",
    "试述",
    "介绍",
    "怎么",
    "怎样",
    "如何",
    "什么",
    "为何",
    "哪些",
    "哪个",
    "多少",
    "是否",
    "请",
    "一下",
)

#: T3 的主判据：这条问题在问**哪个信息要素**（与提示词 T3 的措辞逐条对应）
#:
#: 键是要素名（只在日志/报表里出现），值是识别它的词表。命中多个要素时取**集合**：
#: 两问的要素集合**不相交** ⇒ 判"不是同一个问题"（提示词要求的就是这种配对）。
#:
#: 词表刻意宽（宁可判"不同"）：漏判的代价是"同一张卡的两问其实是一个问题"（轻微，
#: 下游出题时会自己发现），误判的代价是一轮白重问 **+ 把合规卡往离题方向改**
#: （审计实测的现行故障），后者更贵。
CARD_QUESTION_ASK_PATTERNS: Dict[str, str] = {
    "判据": r"(怎么判|如何判|判据|判定|判断|标准|阈值|条件|依据|是什么|定义|指的是|识别|多少算|如何确定)",
    "成因": r"(为什么|为何|原因|成因|起因|机理|怎么会|导致|根源|原理)",
    "处置": r"(怎么办|怎么处理|如何处置|处置|步骤|先做什么|做什么|怎么做|操作顺序|顺序|流程|措施)",
    "边界": r"(不成立|不适用|例外|反例|边界|什么时候不|除外|限制|前提)",
}

#: 厚度判据（T1 下界 / T4 下界）生效所需的最小章节正文长度
#:
#: 判不了就别判（与 C4 同一条原则）：一段 80 字的章节物理上撑不起一张 120 字的卡，
#: 在那里判"过薄"只会逼模型编造。`300` = 数量上限公式的**一个名额预算**
#: （`min(15, ceil(正文字数 / 300))`），即"这一章至少能装下一整个知识点"。
#: （W2 的生效门槛不是这个数，见 `CARD_WATER_RATIO_MIN_CHAPTER_CHARS` 的推导。）
CARD_THICKNESS_MIN_CHAPTER_CHARS: int = 300

#: T2「合链」的信号组（`card_signal_groups` 用）
#:
#: 为什么用词表而不是"读懂语义"：这一条的用途是**在重问之前筛出可疑条目**，
#: 判错一个的代价是一轮定向重问（模型会重新看那段原文），不是数据损坏。
#: 词表故意宽（宁可漏判），因为实测发现"长卡"里这些信号**并不比短卡多**
#: （`_agenttmp/_s3_diag/diag81b.py` Q3：80–100 字卡命中 ≥3 组 3.1%、120–160 字卡 5.4%），
#: 所以它只能当"明显一句话卡"的探测器，不能当厚度本身。
CARD_SIGNAL_PATTERNS: Dict[str, str] = {
    "数字或单位": r"\d+(?:\.\d+)?\s*(?:%|％|℃|MPa|kPa|kV|V|mA|A|Hz|mm|cm|km|m|s|min|h|次|台|倍|字|路|极|相|圈|号)",
    "条件词": r"(若|如果|当|一旦|超过|低于|高于|小于|大于|不得|必须|仅在|除非|以外|前提|条件|适用)",
    "顺序词": r"(先|再|然后|最后|顺序|步骤|首先|其次|接着|之后|依次)",
    "因果词": r"(因为|由于|导致|造成|原因|以致|从而|所以|因此|源于|机理)",
    "边界词": r"(否则|反例|不适用|例外|不成立|反之|然而|严禁|禁止)",
}
#: 卡片信息量不足时写进 `shortfall.reason` 的**固定措辞**
#:
#: 单独定义成常量而不是散在内联字符串里：B2 的验收判据之一是
#: 「`shortfall` 里"信息量不足" vs "模型没做到"的比例」——两份统计要能对上，
#: 就必须是同一串字。`test_quiz_quota.py` 断言这两处用的是同一个常量。
HARD_SHORTAGE_REASON = "卡片信息量不足以支撑 hard"
#: `hops` 特征不成立时的说明（同样是给统计用的固定措辞）
HOPS_SHORTAGE_REASON = "难度特征不成立（hops < 3）"

#: 卡片级"自检布尔"的字段名（B4 草案 3 的 `self_check`）
#:
#: ⚠️ 这些布尔**不是用来相信的，是用来统计的**：能与代码对判的两条
#: （`title_not_in_content` / `source_verbatim`）做"自称 true 实为 false"的
#: 比例对账，那就是这一版提示词的**幻觉率指标**（`07-prompt-drafts.md` Q1）。
#: 对账超过 20% 就该把这个字段从"给下游用"降级成"只记日志"——降级路径预先写在这里。
CARD_SELF_CHECK_FIELDS: Tuple[str, ...] = (
    "no_anaphora",
    "title_not_in_content",
    #: ⚠️ 语义是反的：**true = 存在可删的句子**（=有废话），false = 每句都必要。
    #: 照抄草案 3 的定义（`07-prompt-drafts.md` §3.1 的 C2），不要"顺手修正"——
    #: 改了之后提示词与对账脚本会各说一套，而这个字段没有消费方来暴露漂移。
    "deletable_sentence",
    "answerable",
    "source_verbatim",
)

#: 题目级"自检布尔"（B2 的 v4 提示词，5 条）
QUESTION_SELF_CHECK_FIELDS: Tuple[str, ...] = (
    "single_point",
    "no_absolute_words",
    "options_parallel",
    "no_all_none_of_above",
    "distractors_same_category",
)

#: 干扰项的**错误类型**白名单（`option_error_types` 的取值）
#:
#: 用中文而不是代码标识符：模型是照着提示词里的字面值填的，转成英文标识符
#: 需要一张映射表，而那张表一旦与提示词漂移就是静默错标。这里直接让
#: 提示词、校验、统计三处用同一串字。
OPTION_ERROR_TYPES: Tuple[str, ...] = (
    "correct",
    "概念混淆",
    "条件错配",
    "单位或量级错",
    "因果或顺序颠倒",
)

#: 绝对化措辞（`self_check.no_absolute_words` 的机器判据）
ABSOLUTE_WORDS: Tuple[str, ...] = ("都", "一定", "从不", "全部", "唯一", "必然", "绝对")


class _CoercionAware(BaseModel):
    """带"强制转换记录"的基类

    枚举值不认识时**不报错**（条目仍可用），但把这件事记进
    `coercion_notes`，由 `validate_items` 提取成 issues。
    用 pydantic 的 `exclude=True` 保证它不会混进 `model_dump()` 的结果。
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    #: 形如 `"card_type='формула' 不是合法取值，已按 concept 处理"`
    coercion_notes: List[str] = Field(default_factory=list, exclude=True, repr=False)

    #: 子类声明：字段名 → (合法取值, 缺省值)
    #:
    #: ⚠️ 必须是 `ClassVar`：pydantic 会把"带注解的普通类属性"当成**模型字段**，
    #: 而子类再用无注解的同名属性覆盖就会直接报
    #: `Field 'ENUM_FIELDS' defined on a base class was overridden by a
    #: non-annotated attribute`（本轮实测踩到）。
    ENUM_FIELDS: ClassVar[Dict[str, Tuple[Sequence[str], str]]] = {}
    #: 子类声明：需要"缺失即拒绝"的字段（空白字符串等同于缺失）
    REQUIRED_TEXT_FIELDS: ClassVar[Tuple[str, ...]] = ()
    #: 子类声明：形状不对时**置空而不拒条**的字典字段（B2/B4 的 `self_check` 等）
    #:
    #: 为什么宽容：这些字段是"给统计用的自评"，形状坏了只该少一个统计维度，
    #: 不该让一条**内容完全可用**的卡片/题目陪葬（与 `GradeResult` 里
    #: `missing_points` 的处理同一条原则）。
    LENIENT_DICT_FIELDS: ClassVar[Tuple[str, ...]] = ()
    #: 同上，列表字段（`option_error_types`）
    LENIENT_LIST_FIELDS: ClassVar[Tuple[str, ...]] = ()
    #: 上述字典字段里"值必须是布尔"的键 → 只有填了这些键才做布尔归一
    BOOL_VALUE_KEYS: ClassVar[Tuple[str, ...]] = ()

    @model_validator(mode="before")
    @classmethod
    def _coerce_and_note(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = dict(data)
        notes: List[str] = []

        for field, (allowed, default) in cls.ENUM_FIELDS.items():
            raw = data.get(field)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                data[field] = default
                continue
            value = str(raw).strip().lower()
            if value in allowed:
                data[field] = value
            else:
                notes.append(f"{field}={raw!r} 不是合法取值，已按 {default!r} 处理")
                data[field] = default

        for field in cls.REQUIRED_TEXT_FIELDS:
            raw = data.get(field)
            # 非字符串（数字/列表）一律当作缺失：它们无法安全地转成文本
            if raw is None or not isinstance(raw, str) or not raw.strip():
                data.pop(field, None)

        for field in cls.LENIENT_DICT_FIELDS:
            if field not in cls.model_fields:
                continue
            raw = data.get(field)
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                data[field] = {}
                continue
            if not isinstance(raw, dict):
                notes.append(f"{field} 不是对象（{type(raw).__name__}），已置空")
                data[field] = {}
                continue
            data[field] = {
                str(k): _coerce_self_check_value(v) if str(k) in cls.BOOL_VALUE_KEYS else v for k, v in raw.items()
            }

        for field in cls.LENIENT_LIST_FIELDS:
            if field not in cls.model_fields:
                continue
            raw = data.get(field)
            if raw is None:
                data[field] = []
            elif isinstance(raw, str):
                data[field] = [raw.strip()] if raw.strip() else []
            elif isinstance(raw, (list, tuple)):
                data[field] = [str(v).strip() for v in raw if str(v).strip()]
            else:
                notes.append(f"{field} 不是数组（{type(raw).__name__}），已置空")
                data[field] = []

        # 选项：字符串形态（含 JSON 字符串）统一成列表，形状不对则留空并记一笔
        if "options" in cls.model_fields:
            data["options"] = _normalize_options(data.get("options"), notes)

        if notes:
            data["coercion_notes"] = list(data.get("coercion_notes") or []) + notes
        return data

    @model_validator(mode="after")
    def _require_text(self) -> "_CoercionAware":
        missing = [f for f in self.REQUIRED_TEXT_FIELDS if not getattr(self, f, None)]
        if missing:
            raise ValueError("缺少必填文本字段: " + ", ".join(missing))
        return self


def _normalize_options(raw: Any, notes: List[str]) -> Optional[List[str]]:
    """把 `options` 规范成 `List[str] | None`（选择题选项）"""
    if raw is None or raw == "":
        return None
    if isinstance(raw, list):
        cleaned = [str(v).strip() for v in raw if str(v).strip()]
        return cleaned or None
    if isinstance(raw, str):
        import json

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            notes.append(f"options 是字符串且不是合法 JSON（{raw[:40]!r}），已置空")
            return None
        if isinstance(parsed, list):
            return _normalize_options(parsed, notes)
        notes.append(f"options 解析后是 {type(parsed).__name__}，不是数组，已置空")
        return None
    notes.append(f"options 类型为 {type(raw).__name__}，已置空")
    return None


def _coerce_self_check_value(raw: Any) -> bool:
    """把 `self_check` 里的值归一成布尔

    模型时常把布尔写成 `"true"` / `"是"` / `1` / `"False"`。这些都不该让
    一条可用的卡片作废（见 `LENIENT_DICT_FIELDS` 的说明），但**必须归一**：
    下游要拿它做"自称 true 实为 false"的比例对账，字符串 `"false"` 在
    `if value is True` 下会被算成"没填"，对账比例当场失真。
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    text = str(raw or "").strip().lower()
    return text in {"true", "yes", "是", "y", "1", "对", "1.0"}


def _truthy(value: Any) -> bool:
    """宽松真值（用于提示词/模型给出的布尔字段）"""
    return _coerce_self_check_value(value)


class CardPoint(_CoercionAware):
    """知识点卡片（理解管道 / 联合分析 / 拓展生成的输出条目）"""

    ENUM_FIELDS = {"card_type": (CARD_TYPES, "concept")}
    REQUIRED_TEXT_FIELDS = ("title", "content")
    LENIENT_DICT_FIELDS = ("self_check",)
    LENIENT_LIST_FIELDS = ("standalone_questions",)
    BOOL_VALUE_KEYS = CARD_SELF_CHECK_FIELDS

    card_type: str = "concept"
    title: str = ""
    content: str = ""
    source_text: str = ""
    is_key_point: bool = False
    is_difficulty: bool = False

    #: B4（2026-11-22）：C3"可独立成题"——拿 `title` 提问的那一句
    #:
    #: 这个字段的价值不在答案对不对，而在于它把一句无法判真假的祈使句
    #:（"每个知识点应独立完整"）变成**可见的判断**：读者只读 title + content
    #: 答不出来时，`answerable` 就该是 false。
    standalone_question: str = ""
    #: S3（2026-11-24）：T3"两问"—— 同一张卡必须能回答的**两个不同的问题**
    #:
    #: 为什么从一条变成两条：`v2` 实测只写一条问题时，卡长 p50 停在 **81 字**
    #: （正文÷出处 = 1.07，即"一段原文的紧邻改写"）。而一张卡能回答两个不同问题
    #: ⇔ 它至少含两条可串联的陈述 ⇔ 下游 `hops ≥ 3` 的 hard 题才有原料。
    #: 它是**代码可判**的：条数 ≥ 2，且两条问的**信息要素不同**（判据 / 成因 /
    #: 处置 / 边界，见 `CARD_QUESTION_ASK_PATTERNS`）；同一要素内部再按
    #: `max(Jaccard, 短句覆盖率) > CARD_QUESTION_MAX_SIMILARITY` 抓"换说法"。
    #: ⚠️ 2026-11-26 修正：旧口径（字二元组 Jaccard ≥ 0.6）把提示词**要求**的
    #: 配对「X怎么判」/「X怎么办」（恰好 0.6000）判成违规，详见
    #: `CARD_QUESTION_MAX_SIMILARITY` 的说明。
    #:
    #: `standalone_question`（单数）保留：历史卡片与重问合并路径仍会用到它，
    #: 删掉会让"v2 落库的 metadata"失去含义。
    standalone_questions: List[str] = Field(default_factory=list)
    #: 5 个自检布尔（`CARD_SELF_CHECK_FIELDS`），原样落 `knowledge_cards.metadata`
    self_check: Dict[str, bool] = Field(default_factory=dict)


class QuizQuestion(_CoercionAware):
    """练习题（出题管道的输出条目）

    B2（2026-11-22）新增四个字段，都指向同一件事：**让"难度/干扰项/考点"
    从形容词变成可统计的量**。它们全部只 flag 不拒（见模块说明的 `flagged`）。

    | 字段 | 解决的是什么 |
    |---|---|
    | `tested_point` | v3 的质量规则 E「同一知识点的多题不得考同一个点」此前**无法执行**：JSON 里根本没有记录"考的是哪个点"的字段 |
    | `difficulty_features` | 难度由 `answer_in_source` / `hops` / `needs_outside_knowledge` 三个特征按映射表算出，**不让模型自评**（FSRS 的 D 是后验量，自报标签进调度 = 把噪声当输入） |
    | `option_error_types` | 干扰项从"合理"变成"同范畴 + 可统计的错误类型" |
    | `self_check` | 5 个自检布尔，用途与卡片侧相同：**只用于对账，不用于相信** |
    """

    ENUM_FIELDS = {
        "question_type": (QUESTION_TYPES, "choice"),
        "difficulty": (DIFFICULTIES, "medium"),
    }
    REQUIRED_TEXT_FIELDS = ("question", "answer")
    LENIENT_DICT_FIELDS = ("difficulty_features", "self_check")
    LENIENT_LIST_FIELDS = ("option_error_types",)
    BOOL_VALUE_KEYS = QUESTION_SELF_CHECK_FIELDS

    card_index: int = 1
    question_type: str = "choice"
    difficulty: str = "medium"
    question: str = ""
    answer: str = ""
    options: Optional[List[str]] = None
    explanation: str = ""
    #: 这一题只考的那一个断言（应能在卡片正文里找到出处）
    tested_point: str = ""
    #: `{answer_in_source: bool, hops: int|str, needs_outside_knowledge: bool}`
    difficulty_features: Dict[str, Any] = Field(default_factory=dict)
    #: 每个选项的错误类型（正确答案写 `correct`）
    option_error_types: List[str] = Field(default_factory=list)
    #: 5 个自检布尔（`QUESTION_SELF_CHECK_FIELDS`）
    self_check: Dict[str, bool] = Field(default_factory=dict)


class ExtensionPoint(_CoercionAware):
    """进阶拓展知识点（`generate_extension_knowledge` 的输出条目）"""

    ENUM_FIELDS = {"card_type": (CARD_TYPES, "concept")}
    REQUIRED_TEXT_FIELDS = ("title", "content")

    card_type: str = "concept"
    title: str = ""
    content: str = ""
    source_text: str = ""


class CardRelationPoint(_CoercionAware):
    """卡片关系（`infer_card_relations` 的输出条目）

    ⚠️ `relation_type` **不**走"修正"路径：把它改成 `contrast` 会凭空造出一条
    错误的有向/无向边，而图谱里的错误边会被用户当成事实。
    因此这里把三个取值都放进白名单、但**不设默认值**的思路行不通 ——
    pydantic 的必填字段在缺失时会直接拒绝，这正是想要的：
    认不出来的关系**宁可丢弃**（与 `GradeResult.verdict` 同类）。
    """

    ENUM_FIELDS: ClassVar[Dict[str, Tuple[Sequence[str], str]]] = {}
    REQUIRED_TEXT_FIELDS: ClassVar[Tuple[str, ...]] = ("card_id_a", "card_id_b")

    card_id_a: str = ""
    card_id_b: str = ""
    relation_type: str = ""
    reason: str = ""

    @model_validator(mode="after")
    def _check_relation_type(self) -> "CardRelationPoint":
        if self.relation_type not in RELATION_TYPES:
            raise ValueError(f"relation_type={self.relation_type!r} 不是 {'/'.join(RELATION_TYPES)} 之一")
        return self


class GradeResult(BaseModel):
    """简答判分结果（`grade_short_answer` 的输出）

    ⚠️ 这个模型**不**沿用 `_CoercionAware`：判分的 `verdict` 认不出来时
    **必须拒绝整条结果**，不能"按 correct 处理" —— 猜一个判分结论会直接
    改变复习间隔，而间隔一旦写进调度就**无法事后纠正**
    （见 `grade_short_answer` 的说明）。这是本模块唯一一处"宁可丢弃"。
    """

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    verdict: str
    missing_points: List[str] = Field(default_factory=list)
    misconceptions: List[str] = Field(default_factory=list)
    confidence: float = 0.0
    reason: str = ""

    @model_validator(mode="before")
    @classmethod
    def _normalize_lists(cls, data: Any) -> Any:
        """`missing_points` / `misconceptions` 形状不对时**置空**，不牵连整条判分

        这两个字段是展示用的补充信息；因为它们写成字符串就丢掉一条可用的判分，
        代价是用户回去做自评（多一步操作），而收益为零。
        """
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for field in ("missing_points", "misconceptions"):
            value = data.get(field)
            if value is None:
                data[field] = []
            elif isinstance(value, str):
                data[field] = [value.strip()] if value.strip() else []
            elif isinstance(value, list):
                data[field] = [str(v).strip() for v in value if str(v).strip()]
            else:
                data[field] = []
        return data

    @model_validator(mode="after")
    def _check(self) -> "GradeResult":
        if self.verdict not in VERDICTS:
            raise ValueError(f"verdict={self.verdict!r} 不是约定取值之一")
        self.confidence = max(0.0, min(1.0, float(self.confidence or 0.0)))
        return self


class Issue(BaseModel):
    """一条校验发现"""

    model_config = ConfigDict(frozen=True)

    index: int
    field: str
    reason: str
    #: `rejected`（条目不可用）/ `coerced`（条目可用但被修正过）/
    #: `flagged`（条目可用但违反可判规则，见模块说明）
    action: str

    def __str__(self) -> str:  # pragma: no cover - 仅用于日志
        return f"[{self.action}] #{self.index} {self.field}: {self.reason}"


#: 规则检查函数签名：`(index, item) -> [Issue]`（只返回 `action="flagged"` 的发现）
RuleCheck = Callable[[int, Any], List[Issue]]


class ValidationOutcome(BaseModel):
    """校验结果：可用条目 + 全部发现"""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    valid: List[Any] = Field(default_factory=list)
    issues: List[Issue] = Field(default_factory=list)
    total: int = 0
    #: `valid` 里每个条目在**原始列表**里的下标（`valid_indexes[i]` 是 `valid[i]` 的出处）
    #:
    #: 为什么需要它：`issues[*].index` 用的是原始下标，而 `valid` 会因为
    #: `rejected` 而"错位"。没有这张表时，调用方只能拿标题去猜"这条告警属于哪条"，
    #: 而标题可能重复 —— 猜错的后果是把 A 卡的违规记到 B 卡头上（且不报错）。
    valid_indexes: List[int] = Field(default_factory=list)

    @property
    def rejected_count(self) -> int:
        return sum(1 for i in self.issues if i.action == "rejected")

    @property
    def coerced_count(self) -> int:
        return sum(1 for i in self.issues if i.action == "coerced")

    @property
    def flagged(self) -> List[Issue]:
        """违反可判规则的发现（条目仍然可用）——修复轮的依据"""
        return [i for i in self.issues if i.action == "flagged"]

    @property
    def flagged_count(self) -> int:
        return len(self.flagged)

    @property
    def flagged_indexes(self) -> List[int]:
        """被 flag 的条目下标（去重、保序）——调用方据此决定"只重问这几条" """
        seen: List[int] = []
        for issue in self.flagged:
            if issue.index not in seen:
                seen.append(issue.index)
        return seen

    def summary(self) -> str:
        if not self.issues:
            return f"{len(self.valid)}/{self.total} 条通过校验，无异常"
        return (
            f"{len(self.valid)}/{self.total} 条可用"
            f"（拒绝 {self.rejected_count}，修正 {self.coerced_count}，"
            f"规则告警 {self.flagged_count}）: "
            + "; ".join(str(i) for i in self.issues[:5])
            + (" …" if len(self.issues) > 5 else "")
        )


# ---------------------------------------------------------------------------
# 可判规则（B2/B4）：能用代码判真假的那几条
# ---------------------------------------------------------------------------
#
# 为什么这些规则必须独立成函数、而不是写进提示词：
# 提示词只能表达"应该"，而"应该"没法判真假 —— 这正是 P0-3 的根因
# （"每个知识点应独立完整"没有任何可判定义，`validate_items` 也不检查）。
# 下面每个函数都只做一件事：给定一条模型产物，回答"它违规了没有、违反了哪一条"。

_WS_RE_RULE = re.compile(r"\s+")


def normalize_for_rule(text: Optional[str]) -> str:
    """规则比对用的归一化：**只压空白**

    刻意不做同义改写、不做模糊匹配、不去标点 —— 那样"`source_text` 是原文子串"
    这条断言就失去意义（D2 的 `source_text_substring_of_chapter` 用的是同一口径）。
    """
    if not text:
        return ""
    return _WS_RE_RULE.sub("", str(text))


#: 问句比对（T3）专用的标点表 —— **只给 T3 用**，不碰 `normalize_for_rule`
#:
#: 两个口径必须分开：`normalize_for_rule` 的"只压空白"是 C4（`source_text` 逐字）
#: 的前提，去标点会让"逐字比对"变成"大致比对"。而 T3 比的是**两个问句**，
#: 问号/句号/逗号在那里只是排版（实测：同一对问句有没有「？」，Jaccard 从
#: 0.6000 变成 0.4286 —— 一个标点就能翻转结论，那说明标点不该进这个度量）。
_QUESTION_PUNCT_RE = re.compile(r"[\s，。、；：？！,.;:?!\"'“”‘’（）()《》〈〉【】\[\]{}〔〕—–－…·~～\\/|*#@$%^&+=<>]+")

_QUESTION_STOPWORD_RE_CACHE: Dict[str, "re.Pattern[str]"] = {}


def _question_stopword_re() -> "re.Pattern[str]":
    """骨架词正则（按长度降序，保证「为什么」先于「什么」被吃掉）"""
    key = "|".join(CARD_QUESTION_STOPWORDS)
    pattern = _QUESTION_STOPWORD_RE_CACHE.get(key)
    if pattern is None:
        ordered = sorted(CARD_QUESTION_STOPWORDS, key=len, reverse=True)
        pattern = re.compile("|".join(re.escape(word) for word in ordered))
        _QUESTION_STOPWORD_RE_CACHE[key] = pattern
    return pattern


def card_rule_issues(point: CardPoint, *, chapter_text: str, index: int = 0) -> List[Issue]:
    """卡片的**纯规则**（B4 的 C1 / C4；2026-11-23 补 C4 的"缺失"一半；S3 补 T1/T3/T4/W1/W2）

    | 规则 | 判据 | 判不了的后果 |
    |---|---|---|
    | C1 无指代 | `title ⊆ content`（正文复述了标题 ⇒ 读者拿到的是"标签 + 标签的展开"） | 无 |
    | C4 出处**缺失** | `source_text` 为空 / 全空白 | **不跳过**：空值是"看得见的事实"，与章节原文有没有内容无关 |
    | C4 出处逐字 | `source_text ⊆ 章节原文`（压空白后子串） | 章节原文为空时**跳过**（判不了就别判） |
    | **T1 厚度** | `CARD_MIN_CONTENT_CHARS ≤ len(content) ≤ CARD_MAX_CONTENT_CHARS` | 章节正文 < 300 字时**下限跳过**（80 字的章节物理上撑不起 120 字的卡，判了只会逼模型编造）；上限**恒判** |
    | **T3 两问** | `standalone_questions` 至少 2 条，且前两条问的**信息要素不同**（同一要素内才比面相似度 `> 0.6`）；任一侧太短 ⇒ **判不了也报** | 无（缺字段就是没写，看得见） |
    | **T4 出处长度** | `CARD_MIN_SOURCE_CHARS ≤ len(source_text) ≤ CARD_MAX_SOURCE_CHARS` | 章节正文 < 100 字时下限跳过 |
    | **W1 反注水** | `len(content) ≤ CARD_MAX_SOURCE_RATIO × len(source_text)` | 无出处时跳过（C4 缺失已经报过一次，不重复报） |
    | **W2 反注水** | 章节级：`章节内卡总字数 ≤ CARD_MAX_CHAPTER_RATIO × 章节正文字数` | **不在本函数判**（见 `report_card_lengths.py` 的 `coverage` 一栏与 `CARD_MAX_CHAPTER_RATIO` 的说明） |

    ## 为什么 T1/T4/W1/W2 全都只 flag、不进库门（S3 定，与 C1/C4 同一条理由）

    B4 已经用实测把这件事定死了：把新规则做成入库门槛会因影子转正的内容寻址
    **等效删掉一半题目 + 三分之一的复习状态**（见下面 C4 的说明）。厚度规则若拒收，
    被拒的那张卡不会入库 ⇒ 它的 digest 进不了 `hashes_confirmed` ⇒ 转正时同名旧卡
    被判 stale ⇒ 连同 `QuizItem` / `ReviewLog` / `ReviewState` 级联删除。
    而"卡太薄"恰恰是**存量卡的普遍状态**（真库 p50=43 字）——
    用厚度当门，等于一次重跑把大半复习历史删掉。

    正确的动作是**一轮定向重问**（`understanding_service.repair_card_rule_violations`），
    改不好就带着 `metadata.rule_flags` 入库 —— 于是"这一版提示词有没有被执行"
    在数据上看得见，而代价不以删除计。

    ## 为什么"缺失"必须自己也 flag（审计 C-05，2026-11-23）

    改造前 C4 的写是 `if source and chapter and source not in chapter` —— **空出处
    直接跳过**。于是"第一轮就漏了 `source_text`"这一形态既不 flag、也不触发定向
    重问，只会被入库门（`card_intake_service.reject_reason`）拒收；而门拒意味着
    这张卡的 digest 进不了 `hashes_confirmed`，影子转正就会把**同名旧卡连同
    QuizItem / ReviewLog / ReviewState 一起级联删除**（真库 `content_hash`
    3749/3749 非空，没有"无指纹宁多勿删"的缓冲）。

    也就是说：改前只有"出处**写错**"能被重问救回来，"出处**根本没写**"救不回来。
    补上这条判据后，两条形态走同一条路（flag → 定向重问 → 合并 → 过门），
    入库门与转正侧因此不再看到"残卡"。

    ## T1/T4/W1/W2 的字数口径（S3 定，别改成"压空白后"）

    `chapter_len` / `content_len` / `source_len` 全部是**原始长度**（`len(str(...))`），
    与 `report_card_lengths.py` 的 `len(knowledge_cards.content)` 同一把尺子。
    用 `normalize_for_rule`（压空白）算长度会让"卡长 120 字"在这一侧是 119、
    在报表里是 120 —— 两个工具说不出同一个数是本仓反复踩过的坑。
    C1/C4 的**子串**判据仍然用压空白后的文本（那是"逐字比对"的容错），两者不要混。

    ⚠️ 返回的是 `flagged` 而不是 `rejected`：见模块说明。
    本轮审计实测（`04b-rebuttal.md` §C）——把新规则做成入库门槛会因影子转正
    的级联删除而**等效删掉一半题目 + 三分之一的复习状态**。
    """
    issues: List[Issue] = []
    title = normalize_for_rule(point.title)
    content = normalize_for_rule(point.content)
    if title and content and title in content:
        issues.append(
            Issue(
                index=index,
                field="content",
                action="flagged",
                reason="C1 违规：正文复述了标题（title 是 content 的子串）",
            )
        )
    source = normalize_for_rule(point.source_text)
    chapter = normalize_for_rule(chapter_text)
    if not source:
        # ★ 2026-11-23（审计 C-05）：**缺失也要 flag**，不能跳过。
        #
        # 这条判据不看 `chapter` 是否为空：空出处是"模型根本没写"，与"有没有
        # 原文可比"无关；而入库门在 `require_source_text=True`（默认）下无条件
        # 拒收它 ⇒ 不 flag 就等于"门拒之前没有任何人能发现"。
        issues.append(
            Issue(
                index=index,
                field="source_text",
                action="flagged",
                reason=(
                    "C4 缺失：source_text 为空（卡片没有原文出处 ⇒ 入库门会拒收这张卡 ⇒ "
                    "转正时同名旧卡会被判 stale，连同题目与复习记录一起删掉）"
                ),
            )
        )
    elif chapter and source not in chapter:
        issues.append(
            Issue(
                index=index,
                field="source_text",
                action="flagged",
                reason="C4 违规：source_text 不是章节原文的连续子串（改写/拼接/跨段）",
            )
        )
    issues.extend(_thickness_issues(point, chapter_len=len(str(chapter_text or "")), index=index))
    return issues


def _thickness_issues(point: CardPoint, *, chapter_len: int, index: int) -> List[Issue]:
    """T1 / T3 / T4 / W1 / W2：S3 的五条厚度判据（全部 `flagged`）

    单独成函数只为一件事：让"厚度"这一组规则可以**整体**被替换/降级，
    而 C1/C4 那两条与级联删除耦合最深的规则不动。
    """
    issues: List[Issue] = []
    # ⚠️ 这里的字数是**压空白前**的原始长度（`str_strip_whitespace` 已在解析时去掉首尾），
    # 与 `report_card_lengths.py` 的 `len(knowledge_cards.content)` 同一口径。
    # 若用 `normalize_for_rule`（压空白）来算，"卡长 120 字"在这一侧是 119、
    # 在报表里是 120，两个工具就说不出同一个数 —— 本仓反复踩过的坑。
    content_len = len(str(point.content or ""))
    source_len = len(str(point.source_text or ""))

    # T1 厚度（下界只在"这一章装得下一整个知识点"时判；上界恒判）
    if chapter_len >= CARD_THICKNESS_MIN_CHAPTER_CHARS and content_len < CARD_MIN_CONTENT_CHARS:
        issues.append(
            Issue(
                index=index,
                field="content",
                action="flagged",
                reason=(
                    f"T1 过薄：正文 {content_len} 字 < {CARD_MIN_CONTENT_CHARS} 字"
                    f"（章节正文 {chapter_len} 字，容量足够）—— 这个长度的卡出不了 hard，"
                    "请把这条规定的判据、成因、处置、边界合成一张卡"
                ),
            )
        )
    if content_len > CARD_MAX_CONTENT_CHARS:
        issues.append(
            Issue(
                index=index,
                field="content",
                action="flagged",
                reason=(
                    f"T1 过厚：正文 {content_len} 字 > {CARD_MAX_CONTENT_CHARS} 字"
                    "（这不是一张卡，是一段抄录；拆成两个知识点或删掉与判据无关的句子）"
                ),
            )
        )

    # T4 出处长度（下界只在章节本身够长时判；上界恒判）
    if source_len:
        if chapter_len >= CARD_MIN_SOURCE_CHARS and source_len < CARD_MIN_SOURCE_CHARS:
            issues.append(
                Issue(
                    index=index,
                    field="source_text",
                    action="flagged",
                    reason=(
                        f"T4 出处过短：source_text {source_len} 字 < {CARD_MIN_SOURCE_CHARS} 字"
                        "（一条完整规定通常包含判据与处置两处，只引半句 ⇒ 正文只能写半条）"
                    ),
                )
            )
        if source_len > CARD_MAX_SOURCE_CHARS:
            issues.append(
                Issue(
                    index=index,
                    field="source_text",
                    action="flagged",
                    reason=(
                        f"T4 出处过长：source_text {source_len} 字 > {CARD_MAX_SOURCE_CHARS} 字"
                        "（引文要能逐字比对，太长就改成「覆盖这条规定的最短连续片段」）"
                    ),
                )
            )

    # W1 反注水：正文不能明显超出它所引的原文
    if source_len >= 20 and content_len > source_len * CARD_MAX_SOURCE_RATIO:
        issues.append(
            Issue(
                index=index,
                field="content",
                action="flagged",
                reason=(
                    f"W1 疑似注水：正文 {content_len} 字 > 出处 {source_len} 字 × "
                    f"{CARD_MAX_SOURCE_RATIO}（多出来的部分必须能在出处里指认出来，"
                    "否则就是 padding；把出处扩到覆盖完整规定，而不是把正文写长）"
                ),
            )
        )
    # W2（反"把整段抄成一张卡"）**不在这里判** —— 它是章节级读数，
    # 见 `CARD_MAX_CHAPTER_RATIO` 的说明与 `report_card_lengths.py` 的 `coverage` 一栏。

    # T3 两问：必须能回答两个不同的问题
    questions = [str(q).strip() for q in (point.standalone_questions or []) if str(q).strip()]
    if len(questions) < 2:
        issues.append(
            Issue(
                index=index,
                field="standalone_questions",
                action="flagged",
                reason=(
                    f"T3 缺问题：只有 {len(questions)} 个 standalone_questions（要 2 个）"
                    "—— 一条问「是什么/怎么判」，一条问「为什么/怎么办/什么条件下不成立」；"
                    "写不出第二个问题，说明这张卡只有一条陈述"
                ),
            )
        )
    else:
        # 2026-11-26：三种结果必须分开 —— 重复 / 判不了 / 通过。
        # 旧实现在"判不了"时返回 False（= 通过），于是 `["？","。"]` 这种占位句
        # 静默过关（`_agenttmp/x3/card_probe.py` 实测 0 条 flag）。
        detail = question_similarity_detail(questions[0], questions[1])
        if detail is None:
            issues.append(
                Issue(
                    index=index,
                    field="standalone_questions",
                    action="flagged",
                    reason=(
                        "T3 判不了：standalone_questions 的前两条太短"
                        f"（去标点后不足 {CARD_QUESTION_MIN_BIGRAMS} 个字二元组）"
                        "—— 「？/。」这类占位句不算问句，把问题写完整；判不了不等于通过"
                    ),
                )
            )
        elif detail["score"] > CARD_QUESTION_MAX_SIMILARITY:
            issues.append(
                Issue(
                    index=index,
                    field="standalone_questions",
                    action="flagged",
                    reason=(
                        "T3 两问太像：standalone_questions 的前两条问的是同一个信息要素"
                        f"（相似度 {detail['score']:.2f} > {CARD_QUESTION_MAX_SIMILARITY}；"
                        f"Jaccard {detail['jaccard']:.2f} / 短句覆盖 {detail['containment']:.2f}；"
                        f"要素 {detail['kinds_left'] or '未识别'} vs {detail['kinds_right'] or '未识别'}）"
                        "—— 换词、加「请简述」不算换了问题；但**共用主语/前缀是允许的**，"
                        "要换的是「问的是哪个信息要素」（判据 / 成因 / 处置 / 边界）"
                    ),
                )
            )
    return issues


def _question_bigrams(text: str) -> set:
    """内容二元组（中文没有空格，bigram 是最省事的"换说法"度量）

    ⚠️ 2026-11-26 起**先去标点、再去问句骨架词**（`CARD_QUESTION_STOPWORDS`）：
    提示词要求的两问共用主语与前缀（「X怎么判」/「X怎么办」），共用部分的 bigram
    不携带"问的是不是同一件事"的信息，留着只会把合规配对顶到阈值以上。
    """
    chars = _question_stopword_re().sub("", _QUESTION_PUNCT_RE.sub("", str(text or "")))
    return {chars[i : i + 2] for i in range(max(0, len(chars) - 1))}


def _question_bigrams_raw(text: str) -> set:
    """只去空白与标点的二元组（判"判不判得了"用这个口径）

    为什么不复用 `_question_bigrams`：去骨架词之后「浮充怎么判」只剩 2 个 bigram，
    拿它当"太短"的门槛会把**提示词要求的短配对**判成"判不了" —— 那是换个理由
    继续误伤合规形态。门槛量的是"这句话有多少字"，不是"它有多少内容词"。
    """
    chars = _QUESTION_PUNCT_RE.sub("", str(text or ""))
    return {chars[i : i + 2] for i in range(max(0, len(chars) - 1))}


def question_ask_kinds(text: str) -> set:
    """这条问题在问**哪个信息要素**（`CARD_QUESTION_ASK_PATTERNS` 的命中集合）

    提示词 T3 逐字规定了一条问「是什么/怎么判」、一条问「为什么/怎么办/
    什么条件下不成立」—— 所以"要素不同"是提示词自己定义的合规形态。
    识别不出来时返回**空集合**（不是猜一个）：空集合会让调用方退回面相似度。
    """
    body = str(text or "")
    if not body.strip():
        return set()
    return {name for name, pattern in CARD_QUESTION_ASK_PATTERNS.items() if re.search(pattern, body)}


def question_similarity_detail(left: str, right: str) -> Optional[Dict[str, Any]]:
    """T3 判重的**完整读数**（规则与报表共用；`None` = 判不了）

    Returns:
        `None` —— 判不了（某一问去标点后不足 `CARD_QUESTION_MIN_BIGRAMS` 个 bigram，
        或去骨架词后什么都不剩）。调用方必须**报出来**，不许当成"通过"。
        否则：`{"score": 0.0~1.0, "jaccard": float, "containment": float,
                "kinds_left": [...], "kinds_right": [...], "different_elements": bool}`

    ## 两个读数为什么都要
    - `different_elements`：两问的要素集合**不相交** ⇒ `score` 直接记 0（合规形态）；
    - `jaccard`：同要素内部"换说法"的经典读数，但对**长短悬殊**的两句会被稀释
      （实测同义改写只有 0.3125 ⇒ 漏判）；
    - `containment`：`|A∩B| / min(|A|,|B|)`，短句的 bigram 有多少被长句包含 ——
      改写正是这个样子（实测 0.625）。`score = max(jaccard, containment)`。
    """
    raw_left, raw_right = _question_bigrams_raw(left), _question_bigrams_raw(right)
    if len(raw_left) < CARD_QUESTION_MIN_BIGRAMS or len(raw_right) < CARD_QUESTION_MIN_BIGRAMS:
        return None
    kinds_left, kinds_right = question_ask_kinds(left), question_ask_kinds(right)
    left_bg, right_bg = _question_bigrams(left), _question_bigrams(right)
    if not left_bg or not right_bg:
        return None
    inter = len(left_bg & right_bg)
    jaccard = inter / len(left_bg | right_bg)
    containment = inter / min(len(left_bg), len(right_bg))
    different = bool(kinds_left and kinds_right and not (kinds_left & kinds_right))
    return {
        "score": 0.0 if different else max(jaccard, containment),
        "jaccard": jaccard,
        "containment": containment,
        "kinds_left": sorted(kinds_left),
        "kinds_right": sorted(kinds_right),
        "different_elements": different,
    }


def question_similarity(left: str, right: str, *, threshold: float = CARD_QUESTION_MAX_SIMILARITY) -> Optional[float]:
    """T3 相似度读数；`None` = 判不了（**不是**"不同"）

    给报表用的只读入口：`report_*` 类脚本可以对库里的卡批量算一遍，
    先看分布再决定要不要收紧判据 —— 这一步不动任何数据。
    """
    detail = question_similarity_detail(left, right)
    return None if detail is None else detail["score"]


def questions_too_similar(left: str, right: str, *, threshold: float = CARD_QUESTION_MAX_SIMILARITY) -> bool:
    """两个问题是"同一个问题的换说法"吗（`> threshold` 才算，等于不算）

    ## 2026-11-26：判据方向性修正（P0）

    旧实现 = 字二元组 Jaccard `>= 0.6`：提示词 T3 **要求**的那一对
    「X怎么判」/「X怎么办」恰好算出 **0.6000** ⇒ 照提示词写就被判违规，
    进定向重问；而重问话术又要求它"换掉其中一个"，模型只能把问题改得离题更远。
    反方向同样坏：真同义改写只有 0.3125（漏判），两条垃圾问句直接静默通过。

    现在：
    - 主判据是**问的是哪个信息要素**（不同要素 ⇒ 不是同一个问题）；
    - 同一要素内才比面相似度（去标点 + 去骨架词后的 `max(Jaccard, 覆盖率)`）；
    - 判不了返回 `False` **只是为了保持布尔签名**：要不要报"判不了"由调用方
      用 `question_similarity_detail` 区分（`card_rule_issues` 会报一条 T3 判不了）。
    """
    detail = question_similarity_detail(left, right)
    if detail is None:
        return False
    return detail["score"] > threshold


def card_signal_groups(text: Optional[str]) -> List[str]:
    """正文里命中的"信息信号组"名（T2 的机器判据；只用于统计与日志）

    ⚠️ 实测（`_agenttmp/_s3_diag/diag81b.py` Q3）：这组词表**区分不出**厚卡与薄卡
    （80–100 字卡命中 ≥3 组 3.1%，120–160 字卡 5.4%），所以它**不参与**
    `card_rule_issues` 的判定 —— 只作为报表里"这张卡有没有可串联的元件"的读数。
    把它做成判据会让几乎所有卡被标记，重问成本白付。
    """
    body = str(text or "")
    if not body:
        return []
    return [name for name, pattern in CARD_SIGNAL_PATTERNS.items() if re.search(pattern, body)]


def card_rule_factory(chapter_text: str) -> RuleCheck:
    """把章节原文绑进一个 `RuleCheck`（`validate_items(rules=[...])` 用）"""

    def _check(index: int, item: Any) -> List[Issue]:
        if not isinstance(item, CardPoint):
            return []
        return card_rule_issues(item, chapter_text=chapter_text, index=index)

    return _check


def _hops_of(item: QuizQuestion) -> Optional[int]:
    """取 `difficulty_features.hops`（容忍 `"3+"` / `"3"` / `3` / 缺失）"""
    raw = (item.difficulty_features or {}).get("hops")
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    text = str(raw).strip()
    digits = re.findall(r"\d+", text)
    if digits:
        return int(digits[0])
    return None


def difficulty_from_features(features: Dict[str, Any]) -> Optional[str]:
    """按 v4 的**难度映射表**重算难度（对应草案 §2.1 的映射段）

    · easy   ：`answer_in_source = true` 且 `hops = 1`
    · medium ：`answer_in_source = false` 且 `hops ≤ 2`，或 `answer_in_source = true` 但 `hops = 2`
    · hard   ：`hops ≥ 3`

    返回 `None` 表示"特征不成立/没填"，此时**不重算**（不猜）。
    用途只有一处：与模型自报的 `difficulty` 对账，**记 warning 但不拦**
    （草案 §2.3 的 (b)：先观察一周再决定是否拦）。
    """
    if not features:
        return None
    hops = None
    raw_hops = features.get("hops")
    if raw_hops is not None and not isinstance(raw_hops, bool):
        digits = re.findall(r"\d+", str(raw_hops))
        hops = int(digits[0]) if digits else None
    if hops is None:
        return None
    if hops >= HARD_MIN_HOPS:
        return "hard"
    in_source = features.get("answer_in_source")
    if in_source is None:
        return None
    if _truthy(in_source):
        return "easy" if hops <= 1 else "medium"
    return "medium" if hops <= 2 else "hard"


def quiz_rule_issues(
    item: QuizQuestion,
    *,
    card_content: str,
    index: int = 0,
) -> List[Issue]:
    """题目的可判规则（B2）：四类，全部只 flag

    1. **难度供给**：`hard` 要求 `len(卡片正文) ≥ 120` **且** `hops ≥ 3`
       —— 依据是真库实测（<30 字卡 hard 0/1130、≥120 字卡 4.2% 即 17 倍）。
       卡片不够厚就配 hard，只会把标签题**标成** hard（假难度污染 FSRS 标定）。
    2. **干扰项形状**：`choice` 必须恰好 4 个选项，且 `option_error_types`
       里至少两种不同的错误类型（"同范畴"这句祈使句的可判化）。
    3. **考点归属**：`tested_point` 非空时应当在卡片正文里找得到（压空白后子串）。
    4. **绝对化措辞**：题干/选项里出现 `ABSOLUTE_WORDS` 里任一词 ⇒ 自检布尔
       与事实不符，flag（这不是拒收理由，是"模型自检不可信"的证据）。
    """
    issues: List[Issue] = []
    content_len = len(card_content or "")
    if item.difficulty == "hard":
        if content_len < HARD_MIN_CONTENT_CHARS:
            issues.append(
                Issue(
                    index=index,
                    field="difficulty",
                    action="flagged",
                    reason=f"{HARD_SHORTAGE_REASON}（卡片 {content_len} 字 < {HARD_MIN_CONTENT_CHARS}）",
                )
            )
        hops = _hops_of(item)
        if hops is not None and hops < HARD_MIN_HOPS:
            issues.append(
                Issue(
                    index=index,
                    field="difficulty",
                    action="flagged",
                    reason=f"{HOPS_SHORTAGE_REASON}（hops={hops}）",
                )
            )

    if item.question_type == "choice":
        options = item.options or []
        if len(options) != 4:
            issues.append(
                Issue(
                    index=index,
                    field="options",
                    action="flagged",
                    reason=f"选择题选项数 {len(options)} ≠ 4",
                )
            )
        distinct = {t for t in (item.option_error_types or []) if t and t in OPTION_ERROR_TYPES and t != "correct"}
        if item.option_error_types and len(distinct) < 2:
            issues.append(
                Issue(
                    index=index,
                    field="option_error_types",
                    action="flagged",
                    reason=f"干扰项错误类型只有 {len(distinct)} 种（要求 ≥2 种）",
                )
            )

    point = normalize_for_rule(item.tested_point)
    content = normalize_for_rule(card_content)
    if point and content and point not in content:
        issues.append(
            Issue(
                index=index,
                field="tested_point",
                action="flagged",
                reason="tested_point 不是卡片正文的连续子串（考点可能是模型自造的）",
            )
        )

    haystack = f"{item.question}{''.join(item.options or [])}"
    hits = [w for w in ABSOLUTE_WORDS if w in haystack]
    if hits:
        issues.append(
            Issue(
                index=index,
                field="question",
                action="flagged",
                reason=f"题干/选项含绝对化措辞 {hits}（一票否决项 B）",
            )
        )

    claimed = difficulty_from_features(item.difficulty_features or {})
    if claimed and claimed != item.difficulty:
        issues.append(
            Issue(
                index=index,
                field="difficulty",
                action="flagged",
                reason=f"自报难度 {item.difficulty!r} 与特征重算的 {claimed!r} 不一致",
            )
        )
    return issues


def validate_items(
    raw_items: Any,
    model: Type[BaseModel],
    *,
    source: str = "llm",
    rules: Sequence[RuleCheck] = (),
) -> ValidationOutcome:
    """逐条校验 LLM 输出的条目列表

    Args:
        raw_items: LLM 解析出的原始条目（理论上应是 list[dict]，实际什么都有）
        model: 目标模型（`CardPoint` / `QuizQuestion` / `ExtensionPoint`）
        source: 日志里标识来源场景
        rules: 额外的**可判规则**（`RuleCheck` 序列，B2/B4）。

    Returns:
        `ValidationOutcome`：`valid` 是**模型实例**列表（调用方用 `model_dump()`），
        `issues` 记录每条的处置。**永不抛异常** —— 校验层不该把调用搞挂。

    ## 为什么不是"整批校验、失败即整批丢弃"

    长批次里个别条目坏掉是常态。整批丢弃意味着 29 条好的陪 1 条坏的殉葬，
    而重试一次的代价是**再付一次全额费用**（这个项目的成本治理刚做完，
    不该在这里破功）。

    ## `rules` 为什么是"可传入的"而不是写死在这里

    规则需要**上下文**：C4 要章节原文、难度供给要卡片正文。把这些上下文塞进
    `validate_items` 会让它认识每一种业务；反过来（让调用方自己判）又会让
    "判了没有"变成不可见。折中是：**规则住在这里，上下文由调用方绑进来**。
    """
    outcome = ValidationOutcome()
    if not isinstance(raw_items, list):
        outcome.issues.append(
            Issue(
                index=-1,
                field="<batch>",
                action="rejected",
                reason=f"期望 list，实际是 {type(raw_items).__name__}",
            )
        )
        return outcome

    outcome.total = len(raw_items)
    for index, raw in enumerate(raw_items):
        if not isinstance(raw, dict):
            outcome.issues.append(
                Issue(
                    index=index,
                    field="<item>",
                    action="rejected",
                    reason=f"期望对象，实际是 {type(raw).__name__}",
                )
            )
            continue
        try:
            item = model.model_validate(raw)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            field = ".".join(str(p) for p in first.get("loc", ())) or "<item>"
            outcome.issues.append(
                Issue(
                    index=index,
                    field=field,
                    action="rejected",
                    reason=first.get("msg", "校验失败"),
                )
            )
            continue

        for note in getattr(item, "coercion_notes", []) or []:
            field, _, reason = note.partition("=")
            outcome.issues.append(
                Issue(
                    index=index,
                    field=field.strip(),
                    action="coerced",
                    reason=reason.strip(),
                )
            )
        outcome.valid.append(item)
        outcome.valid_indexes.append(index)
        for rule in rules:
            outcome.issues.extend(rule(index, item))

    if outcome.issues:
        # 逐条打日志会淹没控制台：汇总一行，细节交给调用方决定是否展开
        logger.warning("结构化输出校验（%s）: %s", source, outcome.summary())
    return outcome


__all__ = [
    "ABSOLUTE_WORDS",
    "CARD_MAX_CHAPTER_RATIO",
    "CARD_MAX_CONTENT_CHARS",
    "CARD_MAX_SOURCE_CHARS",
    "CARD_MAX_SOURCE_RATIO",
    "CARD_MIN_CONTENT_CHARS",
    "CARD_MIN_SOURCE_CHARS",
    "CARD_QUESTION_ASK_PATTERNS",
    "CARD_QUESTION_MAX_SIMILARITY",
    "CARD_QUESTION_MIN_BIGRAMS",
    "CARD_QUESTION_STOPWORDS",
    "CARD_SELF_CHECK_FIELDS",
    "CARD_SIGNAL_PATTERNS",
    "CARD_THICKNESS_MIN_CHAPTER_CHARS",
    "CARD_TYPES",
    "CARD_WATER_RATIO_MIN_CHAPTER_CHARS",
    "DIFFICULTIES",
    "HARD_MIN_CONTENT_CHARS",
    "HARD_MIN_HOPS",
    "HARD_SHORTAGE_REASON",
    "HOPS_SHORTAGE_REASON",
    "OPTION_ERROR_TYPES",
    "QUESTION_SELF_CHECK_FIELDS",
    "QUESTION_TYPES",
    "RELATION_TYPES",
    "VERDICTS",
    "CardPoint",
    "CardRelationPoint",
    "ExtensionPoint",
    "GradeResult",
    "Issue",
    "QuizQuestion",
    "ValidationOutcome",
    "card_rule_factory",
    "card_rule_issues",
    "card_signal_groups",
    "difficulty_from_features",
    "normalize_for_rule",
    "question_ask_kinds",
    "question_similarity",
    "question_similarity_detail",
    "questions_too_similar",
    "quiz_rule_issues",
    "validate_items",
]
