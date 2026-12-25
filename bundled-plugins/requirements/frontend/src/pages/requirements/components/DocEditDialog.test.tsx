/**
 * 文档行内「编辑」弹窗（文档版本号 + 关联项目版本）：
 * - 文档版本号必填非空：空值提交被拦，不发起请求；
 * - 一次提交两个字段：updateDocument 收到 {id, versionLabel, projectVersionId, projectVersionName}，
 *   项目版本下拉与壳层 host.versions 同源，成功后 onClose + onSaved（父级刷新列表）；
 * - 清空项目版本 = 未关联（提交空串）；
 * - 后端 duplicate_version 冲突回落到版本号字段错误行，弹窗保持打开可改后重试。
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { mocks } = vi.hoisted(() => ({
  mocks: {
    updateDocument: vi.fn(),
  },
}));

vi.mock('../api', () => ({
  api: { updateDocument: mocks.updateDocument },
}));

const HOST_VERSIONS = [
  { id: 'pv-1', name: 'V1.0' },
  { id: 'pv-2', name: 'V2.0' },
];

vi.mock('../../../hooks/useHost', async () => {
  const { getCopy } = await import('../../../i18n');
  return {
    useHost: () => ({
      lang: 'zh' as const,
      t: getCopy('zh'),
      versions: HOST_VERSIONS,
      versionNames: { 'pv-1': 'V1.0', 'pv-2': 'V2.0' },
      canWrite: true,
    }),
  };
});

import { DocEditDialog } from './DocEditDialog';
import type { RequirementDocument } from '../../../types';

const DOC: RequirementDocument = {
  id: 'd1',
  name: 'PRD',
  docType: 'PRD',
  currentVersion: 'V1.0',
  projectVersionId: 'pv-1',
  projectVersionName: 'V1.0',
};

function renderDialog(doc: RequirementDocument | null = DOC) {
  const onClose = vi.fn();
  const onSaved = vi.fn();
  render(
    <AntdApp>
      <DocEditDialog open doc={doc} onClose={onClose} onSaved={onSaved} />
    </AntdApp>,
  );
  return { onClose, onSaved };
}

function versionInput(): HTMLInputElement {
  return document.querySelector<HTMLInputElement>('.ant-modal input')!;
}

async function saveButton(): Promise<HTMLButtonElement> {
  // antd Button 对两个汉字自动插入空格（「保 存」），按正则匹配可访问名。
  return (await screen.findByRole('button', { name: /保\s*存/ })) as HTMLButtonElement;
}

/** antd v6 Select：mousedown 展开，选项文本在 .ant-select-item-option-content 里。 */
async function pickOption(label: string): Promise<void> {
  const sel = document.querySelector<HTMLElement>('.ant-select');
  const trigger = sel?.querySelector('.ant-select-selector');
  if (trigger) fireEvent.mouseDown(trigger);
  if (sel) { fireEvent.mouseDown(sel); fireEvent.click(sel); }
  const opt = await screen.findByText(label, { selector: '.ant-select-item-option-content' });
  fireEvent.click(opt);
}

async function clearSelect(): Promise<void> {
  const sel = document.querySelector<HTMLElement>('.ant-select');
  if (sel) fireEvent.mouseEnter(sel);
  const clear = await screen.findByRole('button', { name: /clear/i })
    .catch(() => document.querySelector<HTMLElement>('.ant-select-clear'));
  if (clear) fireEvent.click(clear);
}

beforeEach(() => {
  mocks.updateDocument.mockReset().mockResolvedValue({ ok: true });
});

describe('DocEditDialog 文档版本编辑', () => {
  it('文档版本号清空后提交被拦：不发起请求、字段错误行提示、不回调 onSaved', async () => {
    const { onSaved } = renderDialog();
    fireEvent.change(versionInput(), { target: { value: '   ' } });
    fireEvent.click(await saveButton());
    // 字段错误行与 antd message 提示同文案：断言至少出现一处。
    expect((await screen.findAllByText('请填写文档版本号')).length).toBeGreaterThan(0);
    expect(mocks.updateDocument).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
  });

  it('一次提交两个字段：改版本号 + 换项目版本，成功后关闭并回调 onSaved', async () => {
    const { onClose, onSaved } = renderDialog();
    fireEvent.change(versionInput(), { target: { value: 'V1.1' } });
    await pickOption('V2.0');
    fireEvent.click(await saveButton());
    await waitFor(() =>
      expect(mocks.updateDocument).toHaveBeenCalledWith({
        id: 'd1',
        versionLabel: 'V1.1',
        projectVersionId: 'pv-2',
        projectVersionName: 'V2.0',
      }),
    );
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(onSaved).toHaveBeenCalled();
  });

  it('项目版本清空 = 未关联：提交空串与空名称', async () => {
    renderDialog();
    await clearSelect();
    fireEvent.click(await saveButton());
    await waitFor(() =>
      expect(mocks.updateDocument).toHaveBeenCalledWith({
        id: 'd1',
        versionLabel: 'V1.0',
        projectVersionId: '',
        projectVersionName: '',
      }),
    );
  });

  it('后端版本号冲突回落实名错误行：弹窗保持打开、onSaved 不被调', async () => {
    mocks.updateDocument.mockRejectedValue(
      Object.assign(new Error('文档版本号 V2.0 已存在，请更换版本号。'), { code: 'duplicate_version' }),
    );
    const { onClose, onSaved } = renderDialog();
    fireEvent.change(versionInput(), { target: { value: 'V2.0' } });
    fireEvent.click(await saveButton());
    expect(await screen.findByText('文档版本号 V2.0 已存在，请更换版本号。')).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
  });
});
