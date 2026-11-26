# 归档服务（`app/services/_archive/`）

> **状态：归档（不再被生产代码导入）** ｜ 归档于 2026-11-22 ｜ 决定来源：
> `docs/ai-audit-2026-11.md` §3.2 P1-9 / §6.5 D4 + `_agenttmp/ai-audit/IMPL-LEDGER.md` 决策 4
> （项目主人 2026-11-22 已批准「归档」这一动作 —— 见 `AGENTS.md` §6 的删文件前置条件）。

## 1. 归档了什么

| 归档物 | 原位置 | 现在的去向 |
|---|---|---|
| `card_quality_llm_service.py` | `app/services/` | 本目录（`git mv`，历史保留） |
| `note_eval_service.py` | `app/services/` | 本目录（`git mv`） |
| `report_card_quality_llm.py`（CLI） | `scripts/` | `backend/scripts/_archive/`（`git mv`） |
| `note_eval_report.py`（CLI） | `scripts/` | `backend/scripts/_archive/`（`git mv`） |
| `test_quality_llm_services.py` | `tests/` | `backend/tests/_archive/`（`git mv`，见 §5 为什么不再被 pytest 收集） |

两份产出的报告**没有动**（它们是历史快照，属于"结论"而不是"代码"）：

- `docs/card-quality-llm-report-2026-10-22.md`
- `docs/note-eval-report-2026-10-22.md`

## 2. 判据（为什么是「归档」而不是「接进治理」）

三条实测，任何一条单独都不足以归档，三条一起才够（`docs/ai-audit-2026-11.md` §3.2 P1-9）：

1. **入口只有手动 CLI**：`report_card_quality_llm.py:308`、`note_eval_report.py:262`
   是全仓唯一入口 —— 没有 API、没有 Celery Beat、没有前端按钮、没有任何调用方。
   （前端 0 命中；`card_quality_service` 也没有 API 暴露它。）
2. **钱已经花完、结论零采纳**：`llm_calls` 里 `card_quality_score` 569 次 +
   `note_eval` 118 次 = **2.63M tokens**，全部集中在 **2026-10-22 一天**
   （05:50–12:40）。报告里的 `suggested_action` 从未被任何代码读取，
   也没有任何"删除/合并/重写"被执行（脚本自身承诺"只标记不删"）。
3. **补治理没有收益**：给它们接注册表/配额/前端，等于**为一个一次性实验**
   增加长期维护面。审计 §7-7 的结论是明确的：**正确动作是归档，不是"接进注册表"**。

一句话：它们是**一次已经做完的实验**，不是"还没接线的功能"。
（对照组：`generate_extension_knowledge` 同样是"掌握度驱动的小功能"，但它有
前端入口与真库产出 ⇒ 审计 §6.5-D4-4 判定**留**。）

## 3. 唯一被回收的结论

**「43.9% 一致率证明『短 ≠ 差』」** —— 已落到 `app/services/card_intake_service.py`
的 `GateConfig` 注释里（**只写注释，门槛一个字没改**：B4 刚确认过不动入库门，
见 `_agenttmp/ai-audit/04b-rebuttal.md` §C 的破坏性测算）。

数字出处（`docs/card-quality-llm-report-2026-10-22.md` §2）：

| 口径 | 张数 |
|---|---|
| 规则版标记（形态：太短 / 标题回声 / 元信息占位） | 1135 |
| LLM 判低分（语义：无信息量 / 不自足 / 出不了题） | 797 |
| 两版都标记 | 498 |
| **一致率**（规则标记里 LLM 也判差的比例） | **43.9%** |
| 只有规则标记（LLM 认为还行） | 637 |

⇒ 规则版标记的卡里，**一多半（56.1%）LLM 认为有复习价值**。
所以"短"不能当作"差"的判据，更**不能**据此提门槛。

## 4. 复活配方（三步，10 分钟）

1. **搬回来**（保留 git 历史，别用复制）：
   ```powershell
   cd <REPO>
   git mv backend/app/services/_archive/card_quality_llm_service.py backend/app/services/
   git mv backend/app/services/_archive/note_eval_service.py        backend/app/services/
   git mv backend/scripts/_archive/report_card_quality_llm.py       backend/scripts/
   git mv backend/scripts/_archive/note_eval_report.py              backend/scripts/
   git mv backend/tests/_archive/test_quality_llm_services.py       backend/tests/
   ```
2. **改回导入路径**（归档时为了"可运行"改过两处）：
   - `scripts/report_card_quality_llm.py`：`app.services._archive.card_quality_llm_service`
     → `app.services.card_quality_llm_service`，且 `BACKEND_ROOT` 的 `parents[2]` → `parents[1]`；
   - `scripts/note_eval_report.py`：`app.services._archive.note_eval_service`
     → `app.services.note_eval_service`，`BACKEND` 的 `parents[2]` → `parents[1]`。
   （`git diff` 里这两处是归档时**唯一**的代码改动，其余是文档字符串。）
3. **接进治理**（复活的前提，不是可选项）：这两条路径的 `scene` 是
   `card_quality_score` / `note_eval`，**没有登记名** ⇒ `llm_calls.prompt_version`
   恒为 NULL。真要长期保留，必须按 D1b 的形态把提示词搬进 `prompts.py` +
   登记 `PROMPT_VERSIONS` / `PROMPT_VERSION_SINKS` / `SCENE_PROMPTS`，
   否则"这个月钱花在哪"仍然答不出来（这正是它们当初被点名的原因）。

## 5. 归档带来的三处"配套改动"（都不是顺手，是必须）

| 改动 | 文件 | 为什么必须 |
|---|---|---|
| `_archive` 加入 `norecursedirs` | `backend/pytest.ini` | 否则 `tests/_archive/test_quality_llm_services.py` 仍被收集 ⇒ 导入已搬走的模块 ⇒ **收集阶段红** |
| `app/services/_archive/*` 加入 `omit` | `backend/.coveragerc` | `source = app` 会把**从未导入**的文件算进分母（0% 覆盖）。不 omit 就等于用归档代码稀释 59% 门槛 —— 那会让真覆盖率跌破门槛，或逼人写假测试 |
| 本 README + `__init__.py` | 本目录 | `AGENTS.md` §1：归档必须留下"为什么/怎么找回"，否则下一个人只能靠 git 考古 |
