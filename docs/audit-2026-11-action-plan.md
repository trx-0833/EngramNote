# EngramNote 审计修复行动台账（2026-11）

> **状态：活文档（台账）** ｜ 最后核对：2026-11-19 ｜ 权威性：本批次修复的执行台账；发现来源为 2026-11-18 六视角审计（产品/严厉/安全/性能/前端/后端，分册与裁总存于 `_agenttmp/audit/`，该目录已 gitignore，不在仓库内）。
> 现状判据：一切以代码实测为准（AGENTS.md §1）。

## 0. 批准记录（2026-11-19，项目主人逐项点头）

- **文件清理**：删 bge-m3 冗余 `pytorch_model.bin`（保留 safetensors 等其余文件）、`data/chroma/` 遗留目录、`_uxwalk` 走查产物、`_agenttmp` 含 JWT 的走查状态文件；**旧 db 备份保留不删**。
- **接口与产品**：`/review` 进侧边栏 + `/daily` 空壳页撤位；备份状态 UI + 全数据导出。**删 6 个孤儿端点未批（挂账 C1）**；**SM2Info 改名未批（挂账 C2）**。
- **schema 权威**：`create_all + _migrate_sqlite` 为唯一权威，alembic 退役为一次性升级通道（清 `alembic.ini` PG 残值）。
- **存量数据**：`task_runs.user_id` 回填（执行前先做 DB 快照）。
- **依赖**：Pillow 升 13.0.0（跨大版本，回归图片→PDF 链路）；前端 dompurify ^3.4.17（semver 内）。
- 其余代码/文档修复（下表 B 组）按批量预授权执行（AGENTS.md §4 例外条款）：逐项本地提交、不推送。

## 1. 执行清单

> 状态列随执行更新；提交列记短哈希。

| 编号 | 项 | 关键位置 | 状态 | 提交 |
|---|---|---|---|---|
| A1 | 删 bge-m3 冗余 `pytorch_model.bin`（2.17GB，`model.safetensors`/colbert/sparse 等保留） | `backend/data/models/Xorbits/bge-m3/` | 完成（2026-11-19 已执行，释放 2,386.5MB；gitignored 路径无提交） | — |
| A2 | 任务归属接线（审计 01-B1）：`begin_task_run` 传 user_id；`api/tasks.py` 两处 NULL 一律拒绝；补「真实 dispatch 路径建行→B 用户列空」用例；存量回填（先快照） | `tasks/common.py:185`、`api/tasks.py:107,136`、`tests/test_task_runs.py` | 完成 | 05d32ae |
| A3 | 软删除判据改 `trashed_at`（审计 01-B2 前半）：convert/clean/understand 4 处字面文案判据替换；重跑 dispatch 包 try/except 兜底 | `convert_tasks.py:122`、`clean_tasks.py:157`、`understand_tasks.py:79,332`、`api/understanding.py:294-351` | 完成 | 7f64874 |
| A4 | 扫描导入补闸门（审计 03-V1）：`scan_project_source` 过 `validate_staged_file` + 配额 + 笔记数；补三入口参数化测试 | `services/project_service.py:294-342`、`upload_safety.py:111-150` | 完成 | 6cfea62 |
| A5 | 单写者守卫堵 CLI 漏洞（审计 06-Blocker）：`--workers N` CLI 路径感知 | `main.py:96` | 完成 | 7d24eef |
| A6 | 限流中间件换到 RequestContext 内侧 + 按 uid 计数断言（审计 06-M2/03-V7） | `main.py:836-838`、`middleware/rate_limit.py:157-164` | 完成 | 7d24eef |
| A7 | ReviewState 孤儿治理（审计 01-M2）：purge/重跑补删除；due 计数/列表 join 过滤；`review.py:247` 假注释修正；回归用例 | `note_service.py:624-660`、`api/understanding.py:294-338`、`review_state_service.py:334-366` | 完成 | 4c5e18a |
| A8 | 清洗时顺手落库向量（审计 04-U05/W01）：编码结果 `pack_vector` 落库，守降级拒写护栏 | `tasks/clean_tasks.py:273-303`、`tasks/embedding_tasks.py:449-466` | 完成 | fbbc72c |
| A9 | goal 达成判定量纲一行修（审计 01-M7） | `goal_service.py:612-622` | 完成 | a05ddfa |
| A10 | Pillow ~=13.0.0 升级 + 图片→PDF 链路回归（审计 03-V2） | `backend/requirements.txt` | 完成 | 023eb5d |
| A11 | dompurify ^3.4.17（审计 03-V3）+ sanitize.ts 补「勿引入三条绕过选项」注释 | `frontend/package.json:45`、`utils/sanitize.ts` | 完成 | 023eb5d |
| A12 | `/review` 进侧边栏 + `/daily` 撤页（审计 02 导航收口） | `Sidebar.tsx:54-87`、`App.tsx:249`、`DailyMaterials.tsx` 及其测试 | 完成 | 680784d |
| A13 | 备份状态 UI + 全数据导出（审计 02 数据资产缺口）——独立子代理执行 | `api/settings.py`、新导出服务、`Settings.tsx` 数据组 | 完成（子代理实现，总控审阅提交） | 26b251e |
| A14 | alembic 退役：唯一权威写死；`alembic.ini` PG 残值清理；`database.py:467-468` 假注释修正；三源口径文档统一 | `alembic.ini:6`、`database.py:442-497`、`README.md:304`、`docs/settings-plan.md:643` | 完成 | 0a4155d |
| A15 | `start.sh` 补 `--pool=solo -c 1` + 错误注释删除（审计 04/01/06 三方） | `start.sh:160-161` | 完成 | 0a4155d |
| B1 | 转换任务 traceback ×3 脱敏（固定诊断句 + `exc_info=True` 日志；审计 03-V4） | `convert_tasks.py:216,235,288` | 完成 | 3fe6f21 |
| B2 | 任务假成功收尾口径：外层按 `notes.status` 分流终态（审计 01-M3/06-M5） | `convert_tasks.py:363-365`、`clean_tasks.py:630-632`、`understand_tasks.py:584-586` | 完成 | 3fe6f21 |
| B3 | cancelled 纳入收尾扫描（超时未确认即释放；审计 01-M4） | `task_run_service.py:311-319`、`models/task_run.py:60` | 完成（含释放按阶段写失败态的深层修复） | 3fe6f21 |
| B4 | 5 处 `select(实体)` 改显式列（审计 04-U02/03/04） | `chunk_service.py:207`、`chunk_search_service.py:89`、`understanding.py:491-499`（×2 处）、`graph_service.py:455-476` | 部分完成（4/5：get_user_chunks/卡片列表/图谱池核验已毕；search_chunks 见 C14） | 984112f |
| B5 | `encode_text` 真批量（backfill 合并 forward；审计 04-R02） | `embedding_tasks.py:99-133` | 完成 | 984112f |
| B6 | TodayLearn 静默失败：部分失败提示条对齐 Dashboard 语义 + 用例（审计 05-M5） | `TodayLearn.tsx:174-188` | 完成（含本页首批单测×2） | f687576 |
| B7 | SSE 错误路径统一 + 删 `streamAnswer` 死代码（审计 05-M3/M4） | `api/notes.ts:339-378`、`useStreamAnswer.ts:102-167` | 完成 | f687576 |
| B8 | `query-and-state-plan.md:3` 横幅改真实进度（AGENTS.md §1 顺手修正文档） | `frontend/docs/query-and-state-plan.md` | 完成 | f687576 |
| B9 | purge 跨笔记 ReviewLog 置 `card_id=None` 对齐重跑语义（审计 01-M5） | `note_service.py:638` vs `understanding.py:326-334` | 完成 | 502cbd2 |
| B10 | assessment 三处 `str(e)` 改稳定文案 + i18n（审计 06-M7） | `api/assessment.py:46-50,67-68,87-88` | 完成（固定文案进双语表） | 984112f |
| B11 | goal_service 自建引擎并轨共享工厂 + PRAGMA 注册（审计 06-M6） | `goal_service.py:579-580,691-692` | 完成（并入 A9 同批） | a05ddfa |
| B12 | `_hash_to_text_registry` 有界化（审计 04-R03） | `embedding_tasks.py:54,131` | 完成 | 984112f |
| B13 | SMTP 超时参数（审计 06-m21） | `notification_service.py:280` | 完成（30s 超时） | 984112f |
| B14 | 死旋钮治理：`reminder_poll_interval_seconds` 等 3 项 + mineru 4 个双源 env 字段（审计 01-m1/m2） | `config.py:598-602,198-206` | 完成（死旋钮/死字段全部标注） | 984112f+502cbd2 |
| B15 | 图谱兜底文案改用户话术（审计 02 §4.1 想法 #6 残留） | `graph_service.py:493` | 完成 | 984112f |
| B16 | `.env.example` 补安全相关键 + 注释（审计 03-V8） | `backend/.env.example` | 完成 | 35c5fd4 |
| B17 | 文档修正包：AGENTS.md（测试数 1760→2231、环境指针双源说明）、CHANGELOG 补 Unreleased、`docs/README.md:83` mineru 摘要 + 横幅日期 + 本文补行、`README.md:328-341` 补 qa-history-plan 行、`Settings.tsx:16` 过期注释 | 各文件 | 完成 | 35c5fd4 |
| B18 | 契约/依赖漂移检查 + 后端全量 pytest（2231）+ 前端 lint/单测/构建 收尾门禁 | — | 完成（全量 2239 passed / 0 failed / 30 skip；前端 tsc/lint/vitest 883/build；drift 0 新漂移；dump_openapi --check OK） | bae4d16+全量复跑 |

## 2. 挂账清单（本轮不修，原因记录）

| 编号 | 项 | 不修原因 |
|---|---|---|
| C1 | 删 6 个孤儿端点（/report/learning-metrics、/knowledge/blind-spots、/knowledge/mastery、/review/history、/graph/suggest-semantic、/qa/turns/{id}/feedback） | ✅ 完成（4026cad 归档 + a1a557f 删除，主人批"先归档后删除"）：完整档案 docs/orphan-endpoints-archive.md（身世/源码/复活配方）；契约 118→112 paths；qa_turns.feedback 列特意保留供 B2 复活；e2e-full 探针改道 /review/stats；全量 2214 passed |
| C2 | `SM2Info` 改名 `SchedulerInfo` | ✅ 完成（a1a557f）：类名更正、字段名 `sm2` 保留（前端契约不破坏）、前端别名同步 |
| C3 | `api/understanding.py`（1617 行）拆分 | ✅ 完成（2970cd7，子代理实现审阅提交）：拆为 understanding.py(378 行 理解调度)/cards.py(584 行 卡片 CRUD+出题)/qa_stream.py(789 行 问答 SSE)。URL/行为/契约零变（dump --check sha 不变）；7 个测试文件的内部符号引用同步改迁 |
| C4 | 重跑理解影子生成 + 原子替换 | ✅ 完成（2970cd7，主人批方案 A：同内容保留复习记录）：新卡带 is_shadow=True 生成→成功后 promote_shadow_cards 单事务转正（去标记+清旧卡+级联清复习记录/状态/图谱关系+跨笔记外键置空）→失败只删影子保旧卡。同内容由 save_cards_idempotent 复用（不建影子副本）。6 条影子回归 + i18n 文案更新。全量 2225 passed |
| C5 | 图谱默认关 shadowBlur（消融数据 -33%） | ✅ 完成（036aa72，主人拍板「关掉，完全不影响视觉体验」）：richDetail 判据改为只给枢纽/选中/悬停高成本装饰，小图与大图同路径。tsc 0 / vitest 895 |
| C6 | keyset 分页 / FTS bm25 排序 / page_size 9999 上限 | 当前规模无感（审计 04 R-05/06/07） |
| C7 | 5.2 剩余页面 useQuery 迁移（Review/TodayLearn/QuickReview/LearningAssessment/KnowledgeGraph/notedetail 族） | ✅ 完成（34df281，子代理实现审阅提交）：+799/-541，query-and-state-plan 5.2 **执行完毕**。Review 拆双 query（due+stats 独立失效）；TodayLearn 聚合 query 承载 C18 wrap；QuickReview 按 noteId 分键；LearningAssessment 三条条件启用 query；useGraphData 聚合+兼容 shim（57 条不断言全绿）；useNoteDetailData 7 effect→4（2 轮询→refetchInterval） |
| C8 | Upload/QuickReview/CardDetail/LearningAssessment 补单测 | ✅ 完成（34df281）：12 条行为用例——Upload(3)/QuickReview(3)/CardDetail(3)/LearningAssessment(3)。**全仓 20 个页面零单测**的 5 页全部有首批用例 |
| C9 | 小修集合：noUncheckedIndexedAccess / QuestionSets 慢测试 / MINERU zip 下载解压上限 / 视频 Range 校验 / prepare 文件名长度预检 / 12 处 user_id FK 补 ondelete / `trashed_at` 换 TZDateTime / `generate_questions_task` 接入 task_run | 各自极小但批量可观的卫生项，下一轮清 |
| C10 | CI 接入 gitleaks + semgrep（收窄 `^docs/` 豁免） | ✅ 完成（616f447+fe9bc55）：gitleaks 已在 pre-commit 跑（此前已生效）；semgrep 1.186.0 装入 mineru_env，全量扫 backend/app（180 文件 / 4 规则）→9 处 f-string SQL 全核实为已知安全场景（DDL/迁移/硬编码表名），逐条 # nosemgrep 行内标注后**基线 0 findings**。接入 lefthook pre-commit 的 sast job（piped: false 暂不阻断，跑两周观察后可收紧） |
| C11 | KaTeX 字体只留 woff2（dist -0.8MB） | 构建产物优化 |
| C12 | 旧 db 备份（约 44MB） | 主人选择保留（备份是安全网） |
| C13 | QA/AI 模块 8 条工程问题（qa 两表零迁移、ask.py meta 硬编码 0 等） | 属 AI 范围工程债，随 C3/C4 一并规划 |
| C14 | `search_chunks` 显式列化（chunk_search_service.py 的 `select(Chunk)`）与图谱建议池 14MB 向量的缓存化 | RAG 热路径重构需独立回归批：当前实测 31ms/问（万级 chunk 时必塌）；图谱池经核验**已是**显式列（审计 04 口径修正），剩余的是体积级缓存/移交 worker |
| C15 | **M8 真实进度上报**（convert/clean/understand 的 0.05/0.15/0.95 写死占位，审计 01-M8） | ✅ 完成（adfffe7）：stage_progress 真实单位进度 + understand 按章节批次回调（失败批次也推进）+ clean 嵌入 64/批编码批间上报 + convert 挪线程（asyncio.to_thread，旧写法 join 冻结事件循环）+ 云端轮询按时长基准回调（call_soon_threadsafe 桥回）。行为测试×2 + 单测×5 + 接线契约×4 |
| C16 | **e2e 全链路未跑** | ✅ 完成（2026-11-19）：`npm run e2e` 30 passed（含设置页新功能、导航、QA 历史、登录、i18n、焦点陷阱）+ `npm run a11y` 25 passed（/daily 场景移除后一致）；axe 需人工确认项为存量色对比疑点（非违规） |
| C17 | 音频 ASR 链路从未实测（审计 02 闭环 A 缺口） | ✅ 完成（2026-11-20 实测）：仓库已有 `speech-zh-16k.wav`（一段关于锂离子电池浮充电压的中文语音），全链路验证通过——VAD 检测 1 段(130-5630ms) → Qwen3-ASR 转写正确（「锂离子电池的浮充电压一般保持在2.23到2.27伏」）→ Markdown 生成 → 清洗完成（`status=cleaned`、1 chunk）。标题「未命名」为预期行为（需 LLM 生成，属 AI 范围）。挂账销 |
| C18 | 产品侧洞察与收口缺口（审计 02 §8）：掌握度分布校准/薄弱点可读性（96% 卡 0-20 档）、清积压模式（每日上限默认 10、队列 50/次）、上传一级入口+体积/页数预检、KnowledgeCards↔QuestionSets 互链与命名说明 | ✅ 主体完成（6fea557+0cfcaed）：清积压模式（积压徽章+一键调高上限）、上传进学习组一级导航（内联↑移除）、互链双按钮。掌握度分布校准（96% 卡 0-20 档）为 AI 侧内容质量问题，展示侧分位数方案挂账 C22 |
| C19 | settings-plan.md §9.4 自认未做：修改密码、删除账号、深色主题 | 分别需要认证/会话策略、不可逆数据策略、视觉审计 |
| C20 | 测试余噪：2 个 PytestUnhandledThreadExceptionWarning（备份直连回退路径的线程异常用例）；7 处「前端文件存在性」防御 skip（test_week5_6 等） | 小项；线程异常用例宜改为显式捕获断言 |
| C21 | gradio 的 `pillow<13` pin 冲突（mineru 传递依赖，本应用不 import） | ✅ 完成（2026-11-21 环境变更）：gradio 6.17.3→6.32.0——pillow 告警消失（6.32 放宽到 `<14.0`）。**副作用**：gradio 6.32 同时加严了 huggingface-hub 下限（`>=1.16.0`），与 transformers 4.57 的 `<1.0` 冲突——**不存在同时兼容两者的 gradio 版本**（逐版扫过 6.18–6.32）。新告警同样无害（app 不走 gradio 的 hf-hub 路径，自有 hf-hub 0.36.2 供 transformers/mineru 使用）。全量 2225 passed 确认零影响。等 transformers 升级接受 hf-hub>=1.0 后告警自动消失 |

## 3. 收尾门禁（B18）

1. 后端：`cd backend && <PYTHON> -m pytest -q`（全量 2231 例）+ `python -m ruff check app tests scripts`
2. 前端：`npm run lint` / `npx vitest run` / `npm run build`
3. 契约与依赖：`npm run gen:api`（A13 新端点后）+ `npm run gen:api:drift` + 如适用 `backend/scripts/check_dependency_drift.py`
4. `git status` 干净、全部本地提交、不推送
