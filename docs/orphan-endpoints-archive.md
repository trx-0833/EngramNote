# 孤儿端点档案（2026-11-19 归档）

> **状态：历史快照** ｜ 冻结于 2026-11-19 ｜ 权威性：仅供追溯——记录 C1 删除的六个端点的身世、源码与复活配方；**不是现状依据**（这些端点已不在代码与契约里）。
> 删除决定：docs/audit-2026-11-action-plan.md C1（项目主人 2026-11-19 批准，先归档后删除）。
> 完整源码永远在 git 里——本档案是"知道删过什么、为什么删、怎么找回"的地图。

---

## 0. 为什么删（身世结论，git 考古 2026-11-19）

六个端点三种身世，**没有一个是"给未来新功能预留的设计"**：

1. **四个是 v1.0 遗产**（盲点/掌握度/复习历史/语义推断建议）：2026-07-13 初代"后端能力先行"铺下，对应功能后来被别的实现顶替（薄弱点→`/report/weak-points`、掌握度→卡片列表字段、图谱建议→`/graph/suggest`），旧草稿没人删，三个月来每轮契约迁移/限流补全/安全审计都在为它们付费。
2. **一个大重构伴生物**（学习度量）：2026-09-11 "度量层" 批次随 ReviewState 抽取顺带落库（`bf83878`），前端从未立项，仪表盘实际用 /daily、/weekly-trend、/weak-points。
3. **一个在建一半**（问答反馈）：2026-11-17 QA 审计轮 B2 项（`0523734`）——后端先行建好"点赞/点踩"落库端点，前端按钮从未开工。数据模型层（`qa_turns.feedback` 列 + `QATurn` 模型字段）**保留在库里**，复活只需端点+wrapper+按钮三件。

## 1. 快览表

| # | 端点 | 身世 | 出生提交 | 被谁顶替/缺什么 |
|---|---|---|---|---|
| 1 | `GET /api/knowledge/blind-spots` | v1.0 遗产 | `a037df5`(2026-07-13) | 薄弱点走 `/report/weak-points`；两套口径并存是漂移源 |
| 2 | `GET /api/knowledge/mastery` | v1.0 遗产 | `a037df5` | 掌握度走卡片列表字段；且 mastery 分布从未校准（96% 卡 0-20 档） |
| 3 | `GET /api/review/history` | v1.0 遗产 | `b5f7d38`(v1.0) | 无任何页面展示复习历史；e2e-full 曾用它当落库探针（已改用 /review/stats） |
| 4 | `POST /api/graph/suggest-semantic` | v1.0 遗产 | `a037df5` | 图谱页走 `/graph/suggest`；LLM 语义推断走 `auto_suggest_relations` 的 Beat 路径 |
| 5 | `GET /api/report/learning-metrics` | 重构伴生物 | `bf83878`(2026-09-11) | 前端从未立项；仪表盘用 /daily + /weekly-trend + /weak-points |
| 6 | `POST /api/qa/turns/{turn_id}/feedback` | 在建一半 | `0523734`(2026-11-17) | B2 计划的前端按钮（QA 回答卡片 👍/👎）从未建 |

## 2. 逐条档案

### 2.1 `GET /api/knowledge/blind-spots`（删除时位于 `app/api/knowledge.py:191-260`）

```python
@router.get("/blind-spots", response_model=BlindSpotListResponse)
async def list_blind_spots(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    link_id: Optional[str] = Query(None, description="按笔记-资料关联过滤"),
    material_id: Optional[str] = Query(None, description="按资料 ID 过滤 source_note_ids"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """查询当前用户的盲点卡片列表

    支持按 link_id（笔记-资料关联）或 material_id（资料 ID）过滤。
    由于 source_note_ids 为 JSON 列，采用先查全部盲点卡片再 Python 端过滤后切片分页的方式。
    """
    # 基础条件：当前用户的盲点卡片（回收站笔记的卡片暂不可见）
    result = await db.execute(
        select(KnowledgeCard).where(
            KnowledgeCard.user_id == current_user.id,
            KnowledgeCard.card_category == CardCategory.blind_spot,
            Note.not_trashed(KnowledgeCard.note_id),
        )
    )
    cards = list(result.scalars().all())

    # link_id 过滤：查 NoteMaterialLink 拿 personal_note_id 与 material_note_id
    link_personal_id: Optional[str] = None
    link_material_id: Optional[str] = None
    if link_id:
        link_result = await db.execute(
            select(NoteMaterialLink).where(
                NoteMaterialLink.id == link_id,
                NoteMaterialLink.user_id == current_user.id,
            )
        )
        link = link_result.scalars().first()
        if not link:
            raise AppError(NOTE_MATERIAL_LINK_NOT_FOUND, "笔记-资料关联不存在或无权访问", 404)
        link_personal_id = link.personal_note_id
        link_material_id = link.material_note_id

    # Python 端过滤 source_note_ids（JSON 列）
    filtered: List[KnowledgeCard] = []
    for card in cards:
        ids = card.source_note_ids or []
        if link_id:
            if link_personal_id in ids and link_material_id in ids:
                filtered.append(card)
        elif material_id:
            if material_id in ids:
                filtered.append(card)
        else:
            filtered.append(card)

    total = len(filtered)
    start = (page - 1) * page_size
    end = start + page_size
    page_items = filtered[start:end]

    return BlindSpotListResponse(
        items=[KnowledgeCardResponse.model_validate(card) for card in page_items],
        total=total, page=page, page_size=page_size,
    )
```

**随删的专属资产**：`BlindSpotListResponse`（schemas/knowledge.py）、前端 wrapper `getBlindSpots`（api/knowledge.ts）。
**复活配方**：`git show 660b97b^:backend/app/api/knowledge.py`（C1 删除前的最后版本）取回函数体 + 响应模型 + wrapper，重跑 `dump_openapi.py` + `npm run gen:api`。

### 2.2 `GET /api/knowledge/mastery`（删除时位于 `app/api/knowledge.py:263-340`）

```python
@router.get("/mastery", response_model=MasteryOverviewResponse)
async def mastery_overview(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    card_category: Optional[str] = Query(None, description="按类别过滤：regular/blind_spot/extension"),
):
    """查询当前用户的知识卡片掌握度概览

    按 mastery_level ASC 排序（掌握度低的在前，便于关注薄弱点）。
    total 与 average_mastery 基于全部匹配卡片计算（非仅当前页）。
    review_count 通过一次性 group_by 查询每张卡片下的 QuizItem 数量。
    """
    # 构建查询条件（含 CardCategory 校验，无效值 → CARD_CATEGORY_INVALID 400）
    conditions = [KnowledgeCard.user_id == current_user.id, Note.not_trashed(KnowledgeCard.note_id)]
    if card_category:
        cat = CardCategory(card_category)   # ValueError → AppError(CARD_CATEGORY_INVALID, 400)
        conditions.append(KnowledgeCard.card_category == cat)

    stats_query = select(
        func.count().label("total"),
        func.avg(KnowledgeCard.mastery_level).label("avg_mastery"),
    ).where(*conditions)
    # 分页查询 mastery_level ASC + 一次性 group_by QuizItem.card_id 计数（避免 N+1）
    # 返回 MasteryOverviewResponse(items=[MasteryOverviewItem(...)], total, average_mastery)
```

**随删的专属资产**：`MasteryOverviewItem` / `MasteryOverviewResponse`（schemas/knowledge.py）、wrapper `getMasteryOverview`。
**将来若做 C18 洞察闭环**：此类"掌握度概览"端点大概率会**按新的展示决策重新设计**（审计发现 mastery 分布从未校准——96% 卡片在 0-20 档，旧实现直接复用也不对）。到时新写比考古复用更干净。

### 2.3 `GET /api/review/history`（删除时位于 `app/api/review.py:177-195` + `review_service.get_review_history`）

```python
@router.get("/history", response_model=ReviewHistoryResponse)
async def get_review_history(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """获取复习历史（分页），按答题时间降序排列，最新的在前。"""
    result = await review_service.get_review_history(
        user_id=current_user.id, db=db, page=page, page_size=page_size,
    )
    return ReviewHistoryResponse(**result)
```

服务层 `review_service.get_review_history`（删除时 :716-776）：`ReviewLog` 按 `user_id` 过滤、`review_at` 降序、offset/limit 分页，逐行拼 dict（id/quiz_id/note_id/user_answer/is_correct/quality/time_spent_ms/review_at）。
**随删的专属资产**：`ReviewHistoryItem` / `ReviewHistoryResponse`（schemas/review.py）、wrapper `getReviewHistory`（api/review.ts）。
**注意**：`e2e-full.spec.ts` 曾用它当"提交真的落库了"的探针——C1 删除时已把该探针改为 `/api/review/stats` 的 `today_done` 计数。

### 2.4 `POST /api/graph/suggest-semantic`（删除时位于 `app/api/graph.py:381-393`）

```python
@router.post("/suggest-semantic", response_model=SemanticRelationsResponse)
async def suggest_semantic_relations_api(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """触发语义关系推断（手动）

    基于用户的所有知识卡片（限 100 张），用 LLM 推断 prerequisite/subsequent/contrast 关系。
    已存在任何关系的卡片对会被跳过，不重复推断。
    """
    result = await suggest_semantic_relations(current_user.id, db)
    return result
```

服务层 `graph_service.suggest_semantic_relations`（删除时 :1157-1334）：取用户 ≤100 张卡片 → 构建有向/无向已存在关系集合（prerequisite/subsequent 保留方向，contrast 排序去重，见 decisions.md#F-17）→ 每批 20 张调 `llm_service.infer_card_relations` → 校验（ID 在批内、类型合法、对不存在）→ 建 suggested 状态的 `CardRelation` → 返回 `{success, new_count, skipped_count, message}`。
**随删的专属资产**：`SemanticRelationsResponse`（schemas/graph.py）、wrapper `suggestSemanticRelations`、限流规则 `(r"^/api/graph/suggest-semantic$", 10, "llm")`。

### 2.5 `GET /api/report/learning-metrics`（删除时位于 `app/api/report.py:84-104`）

```python
@router.get("/learning-metrics", response_model=LearningMetricsResponse)
async def get_learning_metrics(
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
):
    """获取学习度量（阶段 3.14）

    返回四类度量与数据质量说明：retention（保持率曲线）、calibration（校准曲线）、
    lapses（遗忘分布/leech 候选）、load/forecast（未来到期量）。每个曲线都带
    insufficient_data 与 min_sample——现场实测相邻复习对 0 条、自评样本 0 条。
    """
    metrics = await learning_metrics_service.get_learning_metrics(db, current_user.id)
    return LearningMetricsResponse(**metrics)
```

**随删的专属资产（整文件）**：`app/services/learning_metrics_service.py`（441 行，单提交 `bf83878` 落库后从未再改）及其测试 `tests/test_learning_metrics.py`；schemas/report.py 的整段"学习度量"模型（RetentionBucket/RetentionCurve/CalibrationTier/CalibrationCurve/LeechCandidate/LapseDistribution/ReviewLoad/ForecastDay/Forecast/DataQuality/LearningMetricsResponse）。
**备注**：这套度量的设计思想（保持率/校准曲线 + insufficient_data 诚实标注）将来做 C18 洞察闭环时值得**参考**——用 `git show bf83878:backend/app/services/learning_metrics_service.py` 可取回全文，但同样建议按新展示决策重新设计而非直接复用。

### 2.6 `POST /api/qa/turns/{turn_id}/feedback`（删除时位于 `app/api/qa.py:266-283`，B2）

```python
@router.post("/turns/{turn_id}/feedback", status_code=status.HTTP_204_NO_CONTENT)
async def submit_turn_feedback(
    turn_id: str,
    payload: QATurnFeedbackRequest,
    current_user: User = Depends(get_current_user_dependency),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """B2：给某一轮回答点赞/踩（可取消）。

    越权一律 404：既要挡住改别人的数据，也不要通过 403/404 的差异泄露"这条存在"。
    """
    turn = await qa_service.get_turn(db, user_id=current_user.id, turn_id=turn_id)
    if turn is None:
        raise AppError(QA_TURN_NOT_FOUND, "这条回答不存在或已删除", 404)
    turn.feedback = payload.rating
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
```

**随删的专属资产**：`QATurnFeedbackRequest`（`rating: Optional[Literal["up","down"]]`，schemas/qa.py）。
**特意保留的资产（复活时直接用）**：`qa_turns.feedback` 数据库列、`QATurn.feedback` 模型字段（B2/B4 迁移已加，`TestColumnsExist` 仍守着它们）。
**这是六条里唯一"在建一半"的**——复活三件套：①端点+schema（`git show 0523734:backend/app/api/qa.py`）；②前端 wrapper；③QA 回答卡片加 👍/👎 按钮调它。原测试 `test_qa_feedback.py::TestFeedbackEndpoint`（写/改/取消/越权 404/非法值 422）随 `git show` 一并取回。

## 3. 通用复活配方

1. 从 git 取源：`git show <删除前最后提交>:<文件路径>`（本档案各条已给出精确提交）。
2. 恢复后端端点 + 响应模型 → `python scripts/dump_openapi.py`（重新生成契约）。
3. `cd frontend && npm run gen:api` → wrapper 若也删了则从同一提交取回。
4. `npm run gen:api:drift` 确认 0 新漂移；补/恢复对应测试。
5. 若有限流需求（如 suggest-semantic 原来有 10/min "llm" 规则），同步恢复 rate_limit.py 的规则——`test_rate_limit_coverage` 的"每条规则必须命中真实路由"守卫会盯着。

> 删除时的提交哈希（复活时从这里 show）：C1 批次提交见 `docs/audit-2026-11-action-plan.md` 状态列。
