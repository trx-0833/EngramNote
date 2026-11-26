/**
 * @file 知识点管理 API
 * @description 拓展知识点与卡片标记
 * （2026-11-19 C1：盲点/掌握度/语义推断三个孤儿 wrapper 已随端点删除，
 *  档案见 docs/orphan-endpoints-archive.md）
 * （2026-11-22 D4：`extractCombined` wrapper 与它的 `CombinedExtractResponse` 类型已删。
 *  它是 C1 清理时**漏删**的第四个孤儿：全前端零调用点，后端端点
 *  `POST /knowledge/links/{link_id}/extract-combined` 保留为内部/脚本工具，
 *  但产品里没有任何入口。依据：`docs/ai-audit-2026-11.md` §3.2 P1-10 / §6.5 D4。）
 */
import { request, type KnowledgeCard } from './client';
import type { BodyOf, Schema } from './generated/types';

// --- 知识点相关类型（阶段 5.1 / S2：来源已改为 OpenAPI 生成类型）---

/** 拓展生成响应（生成自 `ExtensionGenerateResponse`） */
export type ExtensionGenerateResponse = Schema<'ExtensionGenerateResponse'>;

/**
 * 为拓展卡片立即出题的回执（生成自 `ExtensionQuestionsTriggeredResponse`）
 *
 * `target_categories` 带默认值 → 生成类型里是必填；目前恒为 `["extension"]`。
 */
export type ExtensionQuestionsTriggeredResponse = Schema<'ExtensionQuestionsTriggeredResponse'>;

/**
 * 标记/取消标记重点、难点的请求体（阶段 5.1 / S3：`PATCH /knowledge/cards/{card_id}/mark`）
 *
 * 契约 `CardMarkRequest` 的两个字段都可选且**没有 `default`**（`Optional[bool] = None`），
 * 所以不需要 `BodyWithDefaults`：省略字段 = 后端不改这个字段
 * （后端 `mark_card`：`if req.is_key_point is not None: …`）。
 * 传 `null` 与不传在运行时同样等价。
 */
export type MarkCardPayload = BodyOf<'/knowledge/cards/{card_id}/mark', 'patch'>;

/** 生成拓展知识点 */
export async function generateExtension(
  cardId: string,
  materialNoteId?: string,
): Promise<ExtensionGenerateResponse> {
  // `POST /knowledge/cards/{card_id}/generate-extension` 的请求体：契约只有
  // `material_note_id?: string | null`；`materialNoteId` 为 undefined 时
  // JSON.stringify 会省略该字段（保持原有行为）
  const body: BodyOf<'/knowledge/cards/{card_id}/generate-extension', 'post'> = {
    material_note_id: materialNoteId,
  };
  return request<ExtensionGenerateResponse>(`/knowledge/cards/${cardId}/generate-extension`, {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

/** 为拓展卡片立即出题（生成自 `ExtensionQuestionsTriggeredResponse`，含 `target_categories`） */
export async function generateExtensionQuestions(
  cardId: string,
): Promise<ExtensionQuestionsTriggeredResponse> {
  return request(`/knowledge/cards/${cardId}/generate-questions`, { method: 'POST' });
}

/** 标记/取消标记重点、难点（`data` 的类型由契约派生，见 `MarkCardPayload`） */
export async function markCard(cardId: string, data: MarkCardPayload): Promise<KnowledgeCard> {
  return request<KnowledgeCard>(`/knowledge/cards/${cardId}/mark`, {
    method: 'PATCH',
    body: JSON.stringify(data),
  });
}
