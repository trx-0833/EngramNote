/**
 * @file 上传页首批行为测试（C8，2026-11-20）
 *
 * 本页此前是「零单测页面」之一（审计 05-M2 / C8 挂账）。先钉**最要紧**的
 * 三条 —— 它们是用户在拖进文件之前与之后最先撞到的行为：
 *
 * | 行为 | 拆坏了会怎样 |
 * |---|---|
 * | 支持的格式清单可见 | 用户按清单准备文件，清单丢了就只有撞墙才知道 |
 * | 不支持的扩展名被拒绝且**不发请求** | 垃圾文件白占一次 prepare 往返 |
 * | 支持的扩展名走 prepare 并进入上传设置 | 拖了合法文件却没有下一步 = 功能不可用 |
 *
 * 文件投放走的是**真实的 drop 事件入口**（`handleDrop`），不是直接调内部
 * 函数 —— 校验逻辑长在哪个处理器里，只有从入口进来才测得到。
 */
import { fireEvent, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  prepareUpload,
  commitUpload,
  getUploadStatus,
  getNotes,
  getProjects,
  type PreparedUpload,
} from '../api/client';
import Upload from './Upload';
import { renderWithProviders } from '../test/render';

vi.mock('../api/client', () => ({
  prepareUpload: vi.fn(),
  commitUpload: vi.fn(),
  getUploadStatus: vi.fn(),
  getNotes: vi.fn(),
  getProjects: vi.fn(),
}));

const mockedPrepare = vi.mocked(prepareUpload);
const mockedCommit = vi.mocked(commitUpload);
const mockedStatus = vi.mocked(getUploadStatus);
const mockedNotes = vi.mocked(getNotes);
const mockedProjects = vi.mocked(getProjects);

function makePrepared(over: Partial<PreparedUpload> = {}): PreparedUpload {
  return {
    filename: '讲义.pdf',
    source_type: 'pdf',
    page_count: 12,
    temp_id: 'tmp-1',
    ...over,
  };
}

function renderPage() {
  return renderWithProviders(<Upload />, { route: '/upload' });
}

/** 从拖拽区投一个文件（与真实入口同一条 `handleDrop` 路径） */
function dropFile(file: File) {
  fireEvent.drop(screen.getByRole('button', { name: '点击或拖拽文件上传' }), {
    dataTransfer: { files: [file] },
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  // 项目选择器与（personal_note 时的）资料列表都不参与本组用例，桩成"空"
  mockedProjects.mockResolvedValue([]);
  mockedNotes.mockResolvedValue({ items: [], total: 0 } as never);
});

describe('上传页：文件类型筛选（C8 首批）', () => {
  it('★ 支持的格式清单可见：说明文案 + 全部扩展名（用户按它准备文件）', async () => {
    renderPage();

    await screen.findByRole('button', { name: '点击或拖拽文件上传' });
    expect(
      screen.getByText(/支持 PDF、图片、Office 文档、音视频、Markdown 文件/),
    ).toBeInTheDocument();
    // 扩展名清单整串渲染 —— 清单与 ALLOWED_EXTENSIONS 漂移时这条立刻红
    expect(
      screen.getByText('.pdf .png .jpg .jpeg .docx .pptx .xlsx .mp4 .mp3 .wav .m4a .md'),
    ).toBeInTheDocument();
  });

  it('★ 不支持的扩展名被拒绝：可见报错，且不发起 prepare', async () => {
    renderPage();
    await screen.findByRole('button', { name: '点击或拖拽文件上传' });

    dropFile(new File(['MZ…'], '木马.exe', { type: 'application/octet-stream' }));

    expect(await screen.findByRole('alert')).toHaveTextContent('不支持的文件格式: .exe');
    // 拒绝发生在前端：一次 prepare 往返都不该有
    expect(mockedPrepare).not.toHaveBeenCalled();
    expect(mockedCommit).not.toHaveBeenCalled();
  });

  it('★ 支持的扩展名走 prepare 并进入上传设置，提交按钮可点', async () => {
    mockedPrepare.mockResolvedValue(makePrepared());
    renderPage();
    await screen.findByRole('button', { name: '点击或拖拽文件上传' });

    const file = new File(['%PDF-1.4'], '讲义.pdf', { type: 'application/pdf' });
    dropFile(file);

    // prepare 拿到的就是用户投的那个文件
    await waitFor(() => expect(mockedPrepare).toHaveBeenCalledTimes(1));
    expect(mockedPrepare.mock.calls[0][0]).toBe(file);

    // 上传设置面板出现：PDF 的页数说明 + 两个可点的提交按钮
    expect(await screen.findByText('上传设置（共 12 页）')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '不裁剪，直接上传' })).toBeEnabled();
    expect(screen.getByRole('button', { name: '裁剪后上传' })).toBeEnabled();

    // 「不裁剪，直接上传」真的发起 commit：temp_id 与（未改动的）文件名原样带回
    mockedCommit.mockResolvedValue({ id: 'n-1', title: '讲义' } as never);
    mockedStatus.mockResolvedValue({ status: 'converting' } as never);
    await userEvent.click(screen.getByRole('button', { name: '不裁剪，直接上传' }));

    await waitFor(() => expect(mockedCommit).toHaveBeenCalledTimes(1));
    expect(mockedCommit.mock.calls[0][0]).toBe('tmp-1');
    expect(mockedCommit.mock.calls[0][1]).toEqual(
      expect.objectContaining({ filename: '讲义.pdf', note_role: 'material' }),
    );
  });
});
