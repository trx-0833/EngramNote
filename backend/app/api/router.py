"""
API 总路由注册模块

本模块负责将所有 API 子路由统一注册到一个总路由器上，
实现路由的模块化组织和管理。

主要职责：
- 创建总路由器 api_router
- 注册认证相关路由（/api/auth）
- 注册笔记 CRUD 路由（/api/notes）
- 注册文件上传路由（/api/upload）

设计决策：
- 每个功能模块有独立的路由文件，便于维护和扩展
- 通过 prefix 为每个模块设置 URL 前缀，避免路由冲突
- 通过 tags 为 OpenAPI 文档自动分组
"""

from fastapi import APIRouter

from .auth import router as auth_router
from .notes import router as notes_router
from .upload import router as upload_router
from .cleaning import router as cleaning_router
from .understanding import router as understanding_router
from .cards import router as understanding_cards_router
from .qa_stream import router as understanding_qa_stream_router
from .review import router as review_router
from .quick_review import router as quick_review_router
from .report import router as report_router
from .graph import router as graph_router
from .folders import router as folders_router
from .projects import router as projects_router
from .assessment import router as assessment_router
from .knowledge import router as knowledge_router
from .goals import router as goals_router
from .tasks import router as tasks_router
from .llm import router as llm_router
from .settings import router as settings_router
from .qa import router as qa_router

# 创建总路由器，所有子路由将挂载到此路由器
api_router = APIRouter()

# 注册认证模块路由，前缀 /auth，OpenAPI 标签为"认证"
api_router.include_router(auth_router, prefix="/auth", tags=["认证"])
# 注册笔记模块路由：/notes 前缀已在 api/notes 包的聚合 router 上声明（子路由 register 时不得同时为空）
api_router.include_router(notes_router)
# 注册上传模块路由，前缀 /upload，OpenAPI 标签为"上传"
api_router.include_router(upload_router, prefix="/upload", tags=["上传"])
# 注册清洗模块路由，前缀 /cleaning，OpenAPI 标签为"清洗"
api_router.include_router(cleaning_router, prefix="/cleaning", tags=["清洗"])
# 注册理解模块路由，前缀 /understanding，OpenAPI 标签为"理解"
api_router.include_router(understanding_router, prefix="/understanding", tags=["理解"])
# 注册卡片与题目路由（C3 拆分自 understanding，URL 前缀不变，标签保持一致）。
# ⚠️ 必须挂在 understanding_router 之后：`/{note_id}/cards` 要先于 `/cards/{card_id}`
# 注册，否则 `/understanding/cards/cards` 这类请求会匹配错端点（拆分前同一文件内
# 前者本来就先注册，顺序是行为的一部分）。
api_router.include_router(understanding_cards_router, prefix="/understanding", tags=["理解"])
# 注册问答与建议路由（C3 拆分自 understanding，URL 前缀不变，标签保持一致）
api_router.include_router(understanding_qa_stream_router, prefix="/understanding", tags=["理解"])
# 注册复习模块路由，前缀 /review，OpenAPI 标签为"复习"
api_router.include_router(review_router, prefix="/review", tags=["复习"])
# 注册快速复习路由，前缀 /review，OpenAPI 标签为"复习"
api_router.include_router(quick_review_router, prefix="/review", tags=["复习"])
# 注册学习报告路由，前缀 /report，OpenAPI 标签为"学习报告"
api_router.include_router(report_router, prefix="/report", tags=["学习报告"])
# 注册知识图谱路由，前缀 /graph，OpenAPI 标签为"知识图谱"
api_router.include_router(graph_router, prefix="/graph", tags=["知识图谱"])
# 注册文件夹路由，前缀 /folders，OpenAPI 标签为"文件夹"
api_router.include_router(folders_router, prefix="/folders", tags=["文件夹"])
# 注册项目路由，前缀 /projects，OpenAPI 标签为"项目"
api_router.include_router(projects_router, prefix="/projects", tags=["项目"])
# 注册学习评估路由，前缀 /assessment，OpenAPI 标签为"学习评估"
api_router.include_router(assessment_router, prefix="/assessment", tags=["学习评估"])
# 注册知识点管理路由，前缀 /knowledge，OpenAPI 标签为"知识点管理"
api_router.include_router(knowledge_router, prefix="/knowledge", tags=["知识点管理"])
# 注册学习目标路由，前缀 /goals，OpenAPI 标签为"学习目标"
api_router.include_router(goals_router, prefix="/goals", tags=["学习目标"])
# 注册任务进度路由，前缀 /tasks，OpenAPI 标签为"任务进度"
api_router.include_router(tasks_router, prefix="/tasks", tags=["任务进度"])
# 注册 LLM 用量与成本路由，前缀 /llm，OpenAPI 标签为"LLM 成本"（阶段 4.2）
api_router.include_router(llm_router, prefix="/llm", tags=["LLM 成本"])
# 注册用户设置路由，前缀 /settings，OpenAPI 标签为"设置"
api_router.include_router(settings_router, prefix="/settings", tags=["设置"])
# 注册 AI 问答历史路由，前缀 /qa，OpenAPI 标签为"问答历史"
api_router.include_router(qa_router, prefix="/qa", tags=["问答历史"])
