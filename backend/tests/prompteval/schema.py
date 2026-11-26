"""用例与策略的数据结构 + YAML 加载/校验

## 为什么用例是 YAML 而断言名是"注册表里的字符串"

固定输入集与断言策略必须能被**产品/用户**读懂并修改（谁来定 `must_not` 是 D2 的最大成本，
见 `docs/ai-audit-2026-11.md` §6.5 D2）。所以用例是数据，不是代码。

代价是"写错名字会静默跳过"——那是最坏的失败形态（绿着但什么都没测）。
因此这里做了**双向校验**：YAML 里出现 `checks.py` 没实现的检查名 → 直接抛
`EvalSchemaError`；`checks.py` 实现了但 YAML 里从没出现过的检查 → `test_prompteval_harness.py`
里有一条用例报出来（避免"实现了却没人用"的死检查）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

#: 三个场景 + 流式骨架。**新增场景要同时加执行器分支**（`runner.py`），
#: 否则加载时会报"未知场景"。
SCENES = (
    "understanding_session",
    "question_session",
    "rag_answer",
    "rag_answer_stream",
)


class EvalSchemaError(ValueError):
    """用例/策略写错（未知静态检查名、未知场景、非法字段）"""


#: 基线版本号的合法形态：数字串（`"1"` / `"4"` / `"5"` / `"6"`）或两个哨兵值。
#:
#: 为什么必须是**数据**而不是注释：W2 已把出题 builders 的键改成 `"1"/"4"/"5"`
#: 并把谱系声明到 `"6"`（草案 v4），抽卡的 `understanding_session` 也要升 `"2"`。
#: 基线文件是按 `db:quiz_items` / `db:knowledge_cards` 配对的**某一版**的真实产出 ——
#: 写成字段之后，"这条基线是哪一版产的"可以被测试断言，将来 v4 的基线进来时
#: 不会与 v1 的基线混在一个报告里却看不出来。
BASELINE_VERSION_PATTERN = r"^(?:\d+|pre-registry|synthetic)$"

#: 两个哨兵值的确切含义（数字串以外的合法取值只有这两个）
BASELINE_VERSION_SENTINELS = {
    "pre-registry": (
        "基线产在提示词登记表存在之前（流式问答的 system 曾是 endpoint 内联字面量）⇒ "
        "没有版本号可写；写 `1` 会把它伪装成 A1 收口后的 v1 文本"
    ),
    "synthetic": "手写的最小合规样例，不是任何模型产出（`provenance: synthetic-contract`）",
}


@dataclass
class EvalCase:
    """一条用例：固定输入 + 断言策略"""

    id: str
    scene: str
    title: str
    #: **产出这条基线的提示词版本**（`PROMPT_VERSIONS` 里的取值，或哨兵值）。
    #:
    #: 与 `inputs.version`（"这次请求要哪一版"）是**两件事**：
    #: `inputs.version` 是自变量，`baseline_version` 是因变量所属的批次。
    #: 两者不一致时，回放比较的就不是"同一版的前后差异" —— 门禁用例里有断言兜住。
    baseline_version: str = ""
    #: 场景入参。**只引用 `evalsets/samples/*.json` 里的键**（不内联长文本，
    #: 否则 24 条用例里会有 24 份复制粘贴的电站章节，改一处漏三处）。
    inputs: Dict[str, Any] = field(default_factory=dict)
    #: 确定性断言：名字 → 参数（`true` 表示无参）
    must: Dict[str, Any] = field(default_factory=dict)
    #: 负面断言：禁止出现的字面串（归一化后匹配，见 `checks.normalize`）
    must_not: List[str] = field(default_factory=list)
    #: 正面断言：每个元素是一组"任选其一"的可选串
    must_contain: List[List[str]] = field(default_factory=list)
    #: 行级禁令：[{text: "（推断）", startswith: "结论"}]
    lines_forbid: List[Dict[str, str]] = field(default_factory=list)
    #: 小节级禁令：[{heading: "资料外补充", forbid: "\\[\\d+\\]"}]
    section_rules: List[Dict[str, str]] = field(default_factory=list)
    #: 只报不卡：名字 → 参数
    advisory: Dict[str, Any] = field(default_factory=dict)
    #: 为什么这么定这条策略（写给人看；`must_contain` 尤其需要）
    why: str = ""
    #: `False` ⇒ 整条用例只报不卡（用于"契约尚未落地"的探索性用例）
    gate: bool = True
    #: YAML 文件路径（报告里给出，便于定位）
    source_path: Optional[Path] = None

    def describe(self) -> str:
        return f"{self.id} ({self.scene}, 基线 {self.baseline_version or '**未标注**'}) — {self.title}"

    @property
    def recorded_path(self) -> Path:
        """基线文件与它的 `cases.yaml` **同目录**（按场景分开，便于 review diff）"""
        if self.source_path is not None:
            return Path(self.source_path).with_name(f"{self.id}.recorded.json")
        raise EvalSchemaError(f"{self.id}: 用例没有 source_path，无法定位基线文件")


@dataclass
class RecordedResponse:
    """落盘的模型原始响应（record 产出物，replay 的输入）

    ⚠️ `provenance` 是**必须**字段：本仓现在既有真模型记录（真库账本里的历史调用），
    也有"契约样例"（手写的最小合规样本）。两者在报告里必须区分得开 —— 否则
    "synthetic 样例全绿"会被读成"提示词质量合格"，那是假绿灯。
    """

    case_id: str
    scene: str
    #: `db:knowledge_cards` / `db:quiz_items` / `db:qa_turns` / `synthetic-contract` / `llm:<provider>/<model>`
    provenance: str
    content: str
    recorded_at: str = ""
    provider: str = ""
    model: str = ""
    finish_reason: str = ""
    usage: Dict[str, Any] = field(default_factory=dict)
    latency_ms: Optional[float] = None
    #: 送给模型的 messages 的摘要（`sha256(json.dumps(messages, ensure_ascii=False))[:32]`）
    messages_digest: str = ""
    #: 场景附加事实：`source_count`（RAG 的 N）、`chapter_texts`（抽卡的章节原文）等
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def is_real_model_output(self) -> bool:
        """是不是"真模型真的产出过这段文本"（而不是手写契约样例）"""
        return self.provenance != "synthetic-contract"

    def to_json(self) -> str:
        payload = {
            "case_id": self.case_id,
            "scene": self.scene,
            "provenance": self.provenance,
            "recorded_at": self.recorded_at,
            "provider": self.provider,
            "model": self.model,
            "finish_reason": self.finish_reason,
            "usage": self.usage,
            "latency_ms": self.latency_ms,
            "messages_digest": self.messages_digest,
            "content": self.content,
            "extra": self.extra,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RecordedResponse":
        allowed = {f for f in cls.__dataclass_fields__}
        unknown = set(data) - allowed
        if unknown:
            raise EvalSchemaError(f"recorded 文件里有未知字段: {sorted(unknown)}")
        return cls(**data)


def _load_yaml(path: Path) -> Any:
    import yaml  # 项目已装 PyYAML（`backend/requirements*.txt`），不引入新依赖

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:  # pragma: no cover - 语法错时给出定位
        raise EvalSchemaError(f"{path}: YAML 解析失败: {exc}") from exc
    if not isinstance(data, (dict, list)):
        raise EvalSchemaError(f"{path}: 顶层必须是映射（单条用例）或含 `cases:` 的列表式文件")
    return data


def parse_case(data: Dict[str, Any], *, source_path: Optional[Path] = None) -> EvalCase:
    """把一个 dict 解析成 `EvalCase`，并对未知检查名/未知场景报错"""
    from .checks import ADVISORY_CHECKS, CHECKS

    case_id = str(data.get("id") or "").strip()
    if not case_id:
        raise EvalSchemaError(f"{source_path}: 缺 `id`")
    scene = str(data.get("scene") or "")
    if scene not in SCENES:
        raise EvalSchemaError(f"{case_id}: 未知 scene={scene!r}，可选 {SCENES}")

    must = data.get("must") or {}
    advisory = data.get("advisory") or {}
    if not isinstance(must, dict) or not isinstance(advisory, dict):
        raise EvalSchemaError(f"{case_id}: `must` / `advisory` 必须是映射")

    unknown_must = set(must) - set(CHECKS)
    if unknown_must:
        raise EvalSchemaError(
            f"{case_id}: `must` 里有未实现的检查 {sorted(unknown_must)}；"
            f"已实现: {sorted(CHECKS)}（写错名字会被静默跳过，所以这里直接报错）"
        )
    unknown_adv = set(advisory) - set(ADVISORY_CHECKS)
    if unknown_adv:
        raise EvalSchemaError(
            f"{case_id}: `advisory` 里有未实现的检查 {sorted(unknown_adv)}；已实现: {sorted(ADVISORY_CHECKS)}"
        )

    must_not = data.get("must_not") or []
    if not isinstance(must_not, list) or not all(isinstance(s, str) for s in must_not):
        raise EvalSchemaError(f"{case_id}: `must_not` 必须是字符串列表")

    must_contain = data.get("must_contain") or []
    if not isinstance(must_contain, list):
        raise EvalSchemaError(f"{case_id}: `must_contain` 必须是列表（每个元素是一组可选串）")
    for group in must_contain:
        if isinstance(group, str):
            raise EvalSchemaError(
                f"{case_id}: `must_contain` 的每个元素必须是**列表**（任选其一），"
                f"写成字符串会变成「必须全部出现」的另一种语义"
            )

    for rule in data.get("lines_forbid") or []:
        if not isinstance(rule, dict) or "text" not in rule:
            raise EvalSchemaError(f"{case_id}: `lines_forbid` 每项必须是 {{text: ..., startswith?: ...}}")
    for rule in data.get("section_rules") or []:
        if not isinstance(rule, dict) or "heading" not in rule or "forbid" not in rule:
            raise EvalSchemaError(f"{case_id}: `section_rules` 每项必须是 {{heading: ..., forbid: <正则>}}")

    baseline_version = data.get("baseline_version")
    baseline_version = "" if baseline_version is None else str(baseline_version).strip()
    if baseline_version and not re.match(BASELINE_VERSION_PATTERN, baseline_version):
        raise EvalSchemaError(
            f"{case_id}: `baseline_version={baseline_version!r}` 不合法；"
            f'必须是 `{BASELINE_VERSION_PATTERN}` 形态：数字串（如 "1"/"4"/"6"）或 '
            f"{sorted(BASELINE_VERSION_SENTINELS)}"
        )

    return EvalCase(
        id=case_id,
        scene=scene,
        title=str(data.get("title") or case_id),
        baseline_version=baseline_version,
        inputs=data.get("inputs") or {},
        must=must,
        must_not=must_not,
        must_contain=must_contain,
        lines_forbid=list(data.get("lines_forbid") or []),
        section_rules=list(data.get("section_rules") or []),
        advisory=advisory,
        why=str(data.get("why") or ""),
        gate=bool(data.get("gate", True)),
        source_path=source_path,
    )


def load_cases(root: Path) -> Dict[str, EvalCase]:
    """加载 `tests/evalsets/<scene>/*.yaml`（按 id 索引；id 重复 = 报错）

    一个 YAML 可以是**一条**用例（顶层就是字段），也可以是**一组**用例
    （顶层 `cases: [ {...}, ... ]`）。按场景分组的写法让 24 条用例只需要 3 个文件，
    diff 时也不会淹没在文件列表里。
    """
    root = Path(root)
    if not root.is_dir():
        raise EvalSchemaError(f"evalsets 目录不存在: {root}")
    cases: Dict[str, EvalCase] = {}
    for path in sorted(root.rglob("*.yaml")):
        if path.parent.name == SAMPLES_DIR_KEY:
            continue
        for case in parse_cases(_load_yaml(path), source_path=path):
            if case.id in cases:
                raise EvalSchemaError(f"用例 id 重复: {case.id}（{cases[case.id].source_path} 与 {path}）")
            cases[case.id] = case
    if not cases:
        raise EvalSchemaError(f"{root} 下没有找到任何 *.yaml 用例")
    return cases


#: 样本目录名（`evalsets/samples/` 下是数据，不是用例）
SAMPLES_DIR_KEY = "samples"


def parse_cases(data: Any, *, source_path: Optional[Path] = None) -> List[EvalCase]:
    """一个 YAML 文件 → 一条或多条用例"""
    if isinstance(data, list):
        return [parse_case(item, source_path=source_path) for item in data]
    if isinstance(data, dict) and "cases" in data:
        items = data["cases"]
        if not isinstance(items, list):
            raise EvalSchemaError(f"{source_path}: `cases` 必须是列表")
        return [parse_case(item, source_path=source_path) for item in items]
    return [parse_case(data, source_path=source_path)]


def recorded_path(root: Path, case_id: str) -> Path:
    """按 id 找基线路径（先扫 YAML 定位 id 所在目录；找不到则退回 evalsets 根）"""
    for path in Path(root).rglob("*.yaml"):
        if path.parent.name == SAMPLES_DIR_KEY:
            continue
        try:
            cases = parse_cases(_load_yaml(path), source_path=path)
        except EvalSchemaError:
            continue
        if any(case.id == case_id for case in cases):
            return path.with_name(f"{case_id}.recorded.json")
    return Path(root) / f"{case_id}.recorded.json"


def load_recorded(root: Path, case_id: str) -> RecordedResponse:
    path = recorded_path(root, case_id)
    if not path.is_file():
        raise FileNotFoundError(
            f"{case_id}: 缺少基线 {path.name} —— 先跑 `python scripts/eval_prompt_outputs.py "
            f"--baseline-from-db`（真库账本取样，零成本）或 `--record`（真调模型，花钱）"
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    recorded = RecordedResponse.from_dict(data)
    if recorded.case_id != case_id:
        raise EvalSchemaError(f"{path}: case_id 不一致（{recorded.case_id} != {case_id}）")
    return recorded
