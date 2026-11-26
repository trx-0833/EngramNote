/**
 * @file 全数据导出（设置页「数据」组）
 *
 * 与 `api/notes.ts` 的 `exportNotesZip` 分工：那边导**笔记正文**
 * （`/notes/export`，人读的 Markdown）；这边导**全部数据资产**
 * （`/settings/export-all`，JSONL × 8 + manifest，字段名跟数据库列）。
 *
 * 下载链路复用 `client.ts` 的 `downloadRequest`（401 刷新 + 重放、
 * 文件名从 `Content-Disposition` 头解析）—— 与单篇/批量笔记导出同一条路，
 * 前端不另造第二套下载规则。
 */
import { downloadRequest } from './client';

/** 导出当前用户的全部数据（ZIP 流式下载） */
export async function exportAllData(): Promise<{ blob: Blob; filename: string | null }> {
  return downloadRequest('/settings/export-all');
}
