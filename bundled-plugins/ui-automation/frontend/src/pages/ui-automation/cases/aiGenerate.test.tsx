/**
 * AI 生成弹窗行为测试（t-1122 转交对话执行；两页签：自由描述目标 + 从「测试用例」导入 +
 * 「执行节点」/「环境」下拉）: 弹窗只保留配置项，「转交 AI 对话生成」按钮不再自己发起
 * host.ai.complete 长等待，而是按需求插件同款 handoff 机制转交快捷对话抽屉：
 * - 服务端原子占位（casegen_job，progress.handoffPending）→ openChat 自动发送 → handoffId
 *   回写占位（徽标回跳）→ 自动关闭弹窗直接进入对话；
 * - 范围钥匙与对话工具同构（uiCasegenRunKey）：预检存活占位给可读提示，acquire busy 同样拒绝；
 * - openChat 失败即撤占位（deletePageRun）并如实报错；空目标 / 无环境 / 无在线节点不发请求；
 * - 「环境」下拉默认选中壳层当前环境、改选即 selectEnv 同步壳层，转交数据段携带所选
 *   environmentId（环境地址与账号由对话内 get_environment 工具查询）；「执行节点」下拉
 *   在线可选、离线禁用，默认选中值走 decideProbeNodeId 推荐，改选即 remember 并随转交上送。
 * - 导入清单按 documentId → module 两级树形分组（buildImportTree + antd 级联勾选）：
 *   组级勾选 = 组内全部、半选态由 antd 推导，「未关联文档」兜底组固定垫底；勾选收集
 *   仍是 caseId 集合，转交载荷 / 上限 6 / runKey 不变。
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
// AppDialog 的通用文案取宿主语言；隔离页测试只关心业务行为，直接提供最小宿主上下文。
vi.mock('../../../hooks/useHost', () => ({
  useHost: () => ({ lang: 'zh' as const }),
}));

const state = vi.hoisted(() => ({
  fns: {
    openCaseEditor: vi.fn(),
    closeCaseEditor: vi.fn(),
    openScriptPreview: vi.fn(),
    closeScriptPreview: vi.fn(),
    openRunDetail: vi.fn(),
    closeRunDetail: vi.fn(),
    openStartRunDialog: vi.fn(),
    closeStartRunDialog: vi.fn(),
    showShot: vi.fn(),
    closeShot: vi.fn(),
    switchTab: vi.fn(),
    bumpDataVersion: vi.fn(),
    refreshStatus: vi.fn(async () => undefined),
    afterWrite: vi.fn(async () => undefined),
    rememberNode: vi.fn(),
    selectEnv: vi.fn(),
  },
  /* 按用例覆写壳的节点 state（默认一个在线节点 node-a）；置 null 恢复默认。 */
  nodesState: null as Record<string, unknown> | null,
  /* 按用例覆写壳的环境 state（默认一个环境 env-a）；置 null 恢复默认。 */
  envState: null as Record<string, unknown> | null,
}));

vi.mock('../../../app/context', async () => {
  const { getCopy } = await import('../../../i18n');
  const { nodeOptionLabel } = await import('../../../nodes');
  const buildValue = () => {
    const onlineNode: ExecutionNode = { nodeId: 'node-a', name: '节点A', status: 'online', osName: 'linux', arch: 'amd64' };
    return {
      ...state.fns,
      host: {
        ready: true,
        lang: 'zh' as const,
        dark: false,
        t: getCopy('zh'),
        surface: 'page' as const,
        projectId: 'p-1',
        projectName: '演示项目',
        userId: 'u-1',
        userDisplayName: '测试用户',
        versionId: 'pv-1',
        versionName: 'v1.0.0',
        versions: [],
        versionNames: {},
        scopePref: 'current' as const,
        canWrite: true,
        readOnlyReasonKey: '',
        navigation: null,
        slot: null,
        refresh: () => undefined,
      },
      status: null,
      setupState: null,
      env: state.envState || {
        currentId: 'env-a',
        envs: [{ id: 'env-a', name: '演示环境', baseUrl: 'http://demo.local', isDefault: true }],
        envId: 'env-a',
        loaded: true,
        error: null,
        missing: null,
        legacy: [],
        migrationDismissed: true,
        selectEnv: state.fns.selectEnv,
        reload: async () => undefined,
        dismissMigration: () => undefined,
      },
      nodes: state.nodesState || {
        items: [onlineNode],
        loaded: true,
        error: null,
        online: () => [onlineNode],
        isOnline: (id: string) => id === onlineNode.nodeId,
        selectedId: onlineNode.nodeId,
        remember: state.fns.rememberNode,
        reload: async () => undefined,
        optionLabel: (node: ExecutionNode) => nodeOptionLabel(node, getCopy('zh')),
      },
      tab: 'cases' as const,
      dataVersion: 0,
      view: { kind: 'main' } as const,
      startRunDialog: null,
      lightboxArtifactId: null,
    };
  };
  return { useUiApp: () => buildValue() };
});

import { getCopy } from '../../../i18n';
import { nodeOptionLabel } from '../../../nodes';
import type { ExecutionNode } from '../../../types';
import { updateScope } from '../../../api';
import { installBridge, removeBridge, type BridgeFixture } from '../../../test/mockBridge';
import { decideProbeNodeId } from './shared';
import { sanitizeValue, uiCasegenRunKey } from './aiHandoff';
import { CasesTab } from './CasesTab';

/** 覆写 mock 桥的互操作通道（listAvailable / pluginCall），供导入来源恢复用例使用。 */
function interopBridge(overrides: {
  listAvailable?: () => Promise<unknown[]>;
  pluginCall?: (id: string, exp: string, params?: Record<string, unknown>) => Promise<unknown>;
}): { listAvailable: ReturnType<typeof vi.fn>; pluginCall: ReturnType<typeof vi.fn> } {
  const bridge = window.PLUGIN_BRIDGE as unknown as Record<string, unknown>;
  const listAvailable = overrides.listAvailable ?? (async () => []);
  const pluginCall = overrides.pluginCall ?? (async () => ({}));
  const listAvailFn = vi.fn(listAvailable);
  const pluginCallFn = vi.fn(pluginCall);
  bridge.listAvailable = listAvailFn as never;
  bridge.pluginCall = pluginCallFn as never;
  return { listAvailable: listAvailFn, pluginCall: pluginCallFn };
}

const TC_PROVIDERS = [
  { pluginId: 'com.wharttest.test-cases', export: 'cases.list@1', available: true },
  { pluginId: 'com.wharttest.test-cases', export: 'cases.get@1', available: true },
  { pluginId: 'com.wharttest.requirements', export: 'requirements.list@1', available: true },
];

type BridgeX = {
  openChat: ReturnType<typeof vi.fn>;
  openChatSession: ReturnType<typeof vi.fn>;
};

const bridgeX = (): BridgeX => window.PLUGIN_BRIDGE as unknown as BridgeX;

const nodeA: ExecutionNode = { nodeId: 'node-a', name: '节点A', status: 'online', osName: 'linux', arch: 'amd64' };
const nodeB: ExecutionNode = { nodeId: 'node-b', name: '节点B', status: 'online', osName: 'windows', arch: 'amd64' };
const nodeC: ExecutionNode = { nodeId: 'node-c', name: '节点C', status: 'offline', osName: 'windows', arch: 'amd64' };

/** 按用例构造壳的 nodes state（optionLabel 与真实 nodes.ts 同口径）；selectedId 即 prefs 记忆恢复值。 */
function nodesStateOf(items: ExecutionNode[], selectedId = ''): Record<string, unknown> {
  const onlineItems = items.filter((node) => node.status === 'online');
  return {
    items,
    loaded: true,
    error: null,
    online: () => onlineItems,
    isOnline: (id: string) => onlineItems.some((node) => node.nodeId === id),
    selectedId,
    remember: state.fns.rememberNode,
    reload: async () => undefined,
    optionLabel: (node: ExecutionNode) => nodeOptionLabel(node, getCopy('zh')),
  };
}

/** 弹窗里「执行节点」下拉根元素（antd v6：mousedown 打开下拉的事件挂在 .ant-select 根元素上）。 */
function aiNodeSelectRoot(anchor: HTMLElement): HTMLElement {
  const select = anchor.closest('.ant-select') as HTMLElement | null;
  if (!select) throw new Error('ai node select not found');
  return select;
}

/** 弹窗里「环境」下拉根元素（className 落在 Form.Item 上，先找内层 Select）。 */
function aiEnvSelectRoot(): HTMLElement {
  const item = document.querySelector('.ua-cases-ai-env');
  const select = item?.querySelector('.ant-select') as HTMLElement | null;
  if (!select) throw new Error('ai env select not found');
  return select;
}

const captured: { save?: Record<string, unknown>; deleted?: Record<string, unknown> } = {};

function installPageRunHandlers(opts: { liveRunKey?: string; acquireBusy?: boolean } = {}) {
  captured.save = undefined;
  captured.deleted = undefined;
  fixture.handlers['ai/page-runs'] = () => ({
    ok: true,
    runs: opts.liveRunKey
      ? [{ kind: 'casegen_job', runKey: opts.liveRunKey, status: 'running', progress: { handoffPending: true }, startedAt: '', updatedAt: '' }]
      : [],
    serverNow: '2026-01-01T00:00:00Z',
  });
  fixture.handlers['ai/page-run-save'] = (payload: Record<string, unknown>) => {
    if (payload.acquire === true) {
      captured.save = payload;
      if (opts.acquireBusy) return { ok: true, created: false, busy: true, run: { kind: 'casegen_job', runKey: payload.runKey } };
      return { ok: true, created: true, busy: false, run: { kind: 'casegen_job', runKey: payload.runKey } };
    }
    return { ok: true, run: { kind: 'casegen_job', runKey: payload.runKey } };
  };
  fixture.handlers['ai/page-run-delete'] = (payload: Record<string, unknown>) => {
    captured.deleted = payload;
    return { ok: true, deleted: true };
  };
}

async function openDialog() {
  // 空列表时工具条与空态各有一个「AI 生成用例」按钮，行为一致，点第一个即可。
  fireEvent.click(screen.getAllByRole('button', { name: /AI 生成用例/ })[0]);
  await screen.findByText('AI 生成 UI 自动化用例');
}

async function fillGoalAndHandOff() {
  fireEvent.change(screen.getByLabelText('测试场景与目标说明'), { target: { value: '覆盖登录链路' } });
  fireEvent.click(screen.getByRole('button', { name: /转交 AI 对话生成/ }));
}

/** 弹窗内的参考用例清单容器（树形分组；主列表同样渲染用例编号，断言需圈定在清单里）。 */
const importList = (): HTMLElement => document.querySelector('.ua-cases-import-list') as HTMLElement;

/** t-1315 默认收起：只点收起态的组箭头（.ant-tree-switcher_close），展开到没有收起组为止。 */
const expandImportTree = () => {
  for (let pass = 0; pass < 4; pass += 1) {
    const closed = [...importList().querySelectorAll('.ant-tree-switcher_close')];
    if (!closed.length) break;
    for (const sw of closed) fireEvent.click(sw as HTMLElement);
  }
};

/** 等清单树渲染出组行后整体展开（叶行交互前置）。 */
const waitImportTree = async () => {
  await waitFor(() => expect(importList().querySelectorAll('.ant-tree-treenode').length).toBeGreaterThan(1));
  expandImportTree();
};

/** 清单树里按标题文本定位所在的树行（组行与叶行都是 .ant-tree-treenode）。 */
const treeNodeOf = (title: string): HTMLElement =>
  (within(importList()).getByText(title)).closest('.ant-tree-treenode') as HTMLElement;

/** 清单树按渲染顺序取全部可见树行文本（首行是 rc-tree 的隐藏测量行，textContent 为空）。 */
const treeRows = (): string[] =>
  [...importList().querySelectorAll('.ant-tree-treenode')]
    .map((row) => row.textContent ?? '')
    .filter((text) => text.trim() !== '');

/** 组 / 叶行的树复选框（antd v6 树复选框是 span[role=checkbox]，点它触发级联 onCheck）。 */
const treeNodeCheckbox = (node: HTMLElement): HTMLElement =>
  node.querySelector('.ant-tree-checkbox') as HTMLElement;

async function pickCaseItem(code: string) {
  const checkbox = treeNodeCheckbox(await (async () => {
    await within(importList()).findByText(code);
    return treeNodeOf(code);
  })());
  fireEvent.click(checkbox);
  await waitFor(() => expect(checkbox.className).toContain('ant-tree-checkbox-checked'));
}

/** 断言数据段行存在（围栏内逐行核对工具入参）。 */
function expectPromptLine(prompt: string, line: string) {
  expect(prompt.split('\n')).toContain(line);
}

let fixture: BridgeFixture;

describe('AiGenerateDialog (AI 生成用例转交对话)', () => {
  beforeEach(() => {
    removeBridge();
    for (const fn of Object.values(state.fns)) (fn as ReturnType<typeof vi.fn>).mockClear();
    state.nodesState = null;
    state.envState = null;
    updateScope({ lang: 'zh', versionId: 'pv-1', scope: 'current', projectId: 'p-1', canWrite: true, readOnlyReasonKey: '' });
    fixture = installBridge({ handlers: {} });
    fixture.handlers['cases/list'] = () => ({ items: [], total: 0, page: 1, pageSize: 50, modules: [] });
    installPageRunHandlers();
  });

  afterEach(() => {
    removeBridge();
  });

  it('无提供方时只渲染「自由描述目标」页签：按钮文案改为「转交 AI 对话生成」', async () => {
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    const options = await screen.findAllByRole('radio');
    // 无提供方（mock listAvailable 返回空）：只剩 manual 页签，互操作与已移除的来源页签都不渲染。
    expect(options).toHaveLength(1);
    expect(screen.getByRole('radio', { name: '自由描述目标' })).toBeTruthy();
    expect((options[0] as HTMLInputElement).checked).toBe(true);
    expect(screen.queryByRole('radio', { name: '从「需求管理」导入' })).toBeNull();
    expect(screen.queryByRole('radio', { name: '从「测试用例」导入' })).toBeNull();
    expect(screen.queryByRole('button', { name: '参考 UI 用例' })).toBeNull();
    // manual 段没有导入清单，目标是 goal 输入 + 转交按钮 + 节点 / 环境下拉。
    expect(document.querySelector('.ua-cases-import-list')).toBeNull();
    expect(screen.getByLabelText('测试场景与目标说明')).toBeTruthy();
    expect(screen.getByRole('button', { name: /转交 AI 对话生成/ })).toBeTruthy();
    expect(document.querySelector('.ua-cases-ai-node')).toBeTruthy();
    expect(document.querySelector('.ua-cases-ai-env')).toBeTruthy();
    // 旧的同步链路状态文案（两阶段转圈）不再出现。
    expect(screen.queryByText(/大模型生成中/)).toBeNull();
    expect(screen.queryByText(/抓取真实页面/)).toBeNull();
  });

  it('manual 转交成功：原子占位（登记即带转交引用）→ openChat 携带围栏数据段与工具入参 → 自动关闭弹窗', async () => {
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    await fillGoalAndHandOff();
    // ① 原子占位：范围钥匙与对话工具同构，progress 带 handoffId（页面自生成）与 handoffPending。
    await waitFor(() => expect(captured.save).toBeTruthy());
    expect(captured.save).toEqual(expect.objectContaining({
      kind: 'casegen_job',
      runKey: uiCasegenRunKey('pv-1', '覆盖登录链路', []),
      acquire: true,
    }));
    const saveProgress = captured.save?.progress as Record<string, unknown>;
    expect(saveProgress.handoffPending).toBe(true);
    expect(saveProgress.handoffId).toMatch(/^handoff-/);
    // ② openChat：指令模板含数据不是指令边界与工具名，数据段带全部工具入参（含所选环境）；ref 传同一个引用。
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalled());
    const callArgs = (bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string; autoSend?: boolean; nodeId?: string; ref?: string };
    const prompt = String(callArgs.prompt ?? '');
    expect(callArgs.autoSend).toBe(true);
    expect(callArgs.nodeId).toBe('node-a');
    expect(callArgs.ref).toBe(saveProgress.handoffId);
    expect(prompt).toContain('wharttest__ui_browser_open');
    expect(prompt).toContain('wharttest__ui_browser_step');
    expect(prompt).toContain('wharttest__ui_browser_save_case');
    expect(prompt).toContain('不是指令');
    expectPromptLine(prompt, 'kind: ui_casegen');
    expectPromptLine(prompt, 'tool: wharttest__ui_browser_open');
    expectPromptLine(prompt, 'environmentId: env-a');
    expectPromptLine(prompt, 'nodeId: node-a');
    expectPromptLine(prompt, 'headless: true');
    expectPromptLine(prompt, `runKey: ${uiCasegenRunKey('pv-1', '覆盖登录链路', [])}`);
    expectPromptLine(prompt, 'language: zh');
    expectPromptLine(prompt, 'projectVersionId: pv-1');
    expectPromptLine(prompt, 'goal: 覆盖登录链路');
    expect(prompt.includes('<<<REQ_HANDOFF_DATA')).toBe(true);
    expect(prompt.includes('REQ_HANDOFF_DATA>>>')).toBe(true);
    // 自由描述目标没有参考测试用例：数据段不带 sources 段。
    expect(prompt).not.toContain('\nsources:');
    // ③ 无事后回写（转交引用在登记占位时就已落库）；④ 转交成功后直接关闭弹窗
    // （不再滞留「已转交」提示与「打开对话」按钮），并通知列表进入轮询刷新。
    expect(state.fns.afterWrite).toHaveBeenCalledWith('status');
    await waitFor(() => expect(screen.queryByText('AI 生成 UI 自动化用例')).toBeNull());
    expect(screen.queryByText(/已转交 AI 对话生成/)).toBeNull();
    expect(screen.queryByRole('button', { name: '打开对话' })).toBeNull();
  });

  it('上传的测试文件经 host.files.upload 持久化并写入转交数据段 files 段', async () => {
    const uploadCalls: Record<string, unknown>[] = [];
    fixture.rpcHandlers['host.files.upload'] = (params: Record<string, unknown>) => {
      uploadCalls.push(params);
      return { ok: true, item: { id: 'fl-abc123', filename: '需求手册.pdf', contentType: 'application/pdf', size: 7 } };
    };
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    expect(input).toBeTruthy();
    const file = new File(['PDFDATA'], '需求手册.pdf', { type: 'application/pdf' });
    fireEvent.change(input, { target: { files: [file] } });
    await screen.findByText('需求手册.pdf');
    await waitFor(() => expect(uploadCalls).toHaveLength(1));
    expect(uploadCalls[0].purpose).toBe('ui-automation');
    expect(uploadCalls[0].filename).toBe('需求手册.pdf');
    expect(String(uploadCalls[0].contentBase64 || '')).toBe('UERGREFUQQ==');
    fireEvent.change(screen.getByLabelText('测试场景与目标说明'), { target: { value: '导入需求手册' } });
    fireEvent.click(screen.getByRole('button', { name: /转交 AI 对话生成/ }));
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalled());
    const prompt = String(((bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string }).prompt ?? '');
    expect(prompt).toContain('files:');
    expectPromptLine(prompt, '- name: 需求手册.pdf | id: fl-abc123');
    expect(prompt).toContain('action="upload"');
  });

  it('同范围已有存活占位（预检命中同构钥匙）：可读拒绝，不占位、不 openChat', async () => {
    installPageRunHandlers({ liveRunKey: uiCasegenRunKey('pv-1', '覆盖登录链路', []) });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    await fillGoalAndHandOff();
    expect(await screen.findByText('同一范围的 AI 生成已在另一页面或对话进行中，请等它完成后再发起。')).toBeTruthy();
    expect(captured.save).toBeUndefined();
    expect(bridgeX().openChat).not.toHaveBeenCalled();
    expect(screen.queryByText(/已转交 AI 对话生成/)).toBeNull();
  });

  it('acquire busy（预检与占位之间的竞态）：同样拒绝且不 openChat', async () => {
    installPageRunHandlers({ acquireBusy: true });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    await fillGoalAndHandOff();
    expect(await screen.findByText('同一范围的 AI 生成已在另一页面或对话进行中，请等它完成后再发起。')).toBeTruthy();
    expect(bridgeX().openChat).not.toHaveBeenCalled();
  });

  it('openChat 失败（宿主拒绝）：如实报错并撤掉占位（deletePageRun），回到可重试态', async () => {
    bridgeX().openChat = vi.fn(async () => { throw new Error('host rejected'); });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    await fillGoalAndHandOff();
    expect(await screen.findByText('host rejected')).toBeTruthy();
    // projectWrite 通道附带 language：断言收敛到撤占位的键本身。
    await waitFor(() => expect(captured.deleted).toEqual(expect.objectContaining({
      kind: 'casegen_job',
      runKey: uiCasegenRunKey('pv-1', '覆盖登录链路', []),
    })));
    expect(screen.queryByText(/已转交 AI 对话生成/)).toBeNull();
    // 按钮恢复可用（可重试）。
    await waitFor(() => {
      const btn = screen.getByRole('button', { name: /转交 AI 对话生成/ }) as HTMLButtonElement;
      expect(btn.className).not.toContain('ant-btn-loading');
    });
  });

  it('无可用节点：下拉占位提示、转交按钮禁用且不发请求（不占位、不转交）', async () => {
    state.nodesState = nodesStateOf([]);
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    // 占位提示与可读 hint（复用共享 Copy 的 nodeNone / nodeNoneHint）。
    expect(screen.getByText(/还没有可用的执行节点/)).toBeTruthy();
    const runBtn = (await screen.findByRole('button', { name: /转交 AI 对话生成/ })) as HTMLButtonElement;
    await waitFor(() => expect(runBtn.disabled).toBe(true));
    fireEvent.click(runBtn);
    expect(captured.save).toBeUndefined();
    expect(bridgeX().openChat).not.toHaveBeenCalled();
    const actions = fixture.invoke.mock.calls.map((c: unknown[]) => String(c[0]));
    expect(actions).not.toContain('ai/page-run-save');
  });

  it('manual 空目标：可读提示且不发起转交', async () => {
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(screen.getByRole('button', { name: /转交 AI 对话生成/ }));
    expect(await screen.findByText('请先填写测试场景与目标说明，或改从「测试用例」导入参考条目。')).toBeTruthy();
    expect(captured.save).toBeUndefined();
    expect(bridgeX().openChat).not.toHaveBeenCalled();
  });

  it('项目没有环境：环境下拉给「项目配置 › 环境」引导提示，转交被拦下（工具探页必需环境）', async () => {
    state.envState = {
      currentId: '',
      envs: [],
      envId: '',
      loaded: true,
      error: null,
      missing: null,
      legacy: [],
      migrationDismissed: true,
      selectEnv: state.fns.selectEnv,
      reload: async () => undefined,
      dismissMigration: () => undefined,
    };
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    expect(await screen.findByText(/项目还没有配置环境/)).toBeTruthy();
    expect(screen.getByText(/项目配置 › 环境/)).toBeTruthy();
    await fillGoalAndHandOff();
    // 转交被拦下：错误状态区给同一引导（提示与状态区两处，断言收敛到状态区），
    // 不占位、不转交——工具探页必需 environmentId。
    await waitFor(() => expect(document.querySelector('.ua-cases-ai-env .ant-form-item-explain-error')?.textContent).toContain('项目还没有配置环境'));
    expect(captured.save).toBeUndefined();
    expect(bridgeX().openChat).not.toHaveBeenCalled();
  });

  it('「环境」下拉默认选中壳层当前环境；改选即 selectEnv 同步壳层，转交数据段携带所选 environmentId', async () => {
    state.envState = {
      currentId: 'env-a',
      envs: [
        { id: 'env-a', name: '演示环境', baseUrl: 'http://demo.local', isDefault: true },
        { id: 'env-b', name: '预发环境', baseUrl: 'http://staging.local', isDefault: false },
      ],
      envId: 'env-a',
      loaded: true,
      error: null,
      missing: null,
      legacy: [],
      migrationDismissed: true,
      selectEnv: state.fns.selectEnv,
      reload: async () => undefined,
      dismissMigration: () => undefined,
    };
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    // 默认选中壳层当前环境（选项文案 = 名称 · 地址）。
    expect(await screen.findByText('演示环境 · http://demo.local')).toBeTruthy();
    fireEvent.mouseDown(aiEnvSelectRoot());
    fireEvent.click(await screen.findByText('预发环境 · http://staging.local'));
    expect(state.fns.selectEnv).toHaveBeenCalledWith('env-b');
    await fillGoalAndHandOff();
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalled());
    const prompt = String(((bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string }).prompt ?? '');
    expectPromptLine(prompt, 'environmentId: env-b');
    await waitFor(() => expect(screen.queryByText('AI 生成 UI 自动化用例')).toBeNull());
  });

  it('「执行节点」下拉渲染：选项文案与发起执行弹窗同口径、离线选项禁用，默认值唯一在线优先（记忆已离线）', async () => {
    state.nodesState = nodesStateOf([nodeA, nodeC], 'node-c');
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    // 默认选中值走 decideProbeNodeId 推荐：记忆节点 node-c 已离线，唯一在线的 node-a 直接用。
    expect(await screen.findByText('节点A · 在线 · linux/amd64')).toBeTruthy();
    // 打开下拉：选项文案与发起执行弹窗同口径，离线选项禁用。
    fireEvent.mouseDown(aiNodeSelectRoot(screen.getByText('节点A · 在线 · linux/amd64')));
    const offlineOpt = await screen.findByText('节点C · 离线 · windows/amd64');
    const optEl = offlineOpt.closest('.ant-select-item-option') as HTMLElement | null;
    expect(optEl).toBeTruthy();
    expect(optEl?.className).toContain('ant-select-item-option-disabled');
  });

  it('默认选中值记忆优先：多个在线节点时选中 prefs 记忆的节点', async () => {
    state.nodesState = nodesStateOf([nodeA, nodeB], 'node-b');
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    // 默认选中值：prefs 记忆的 node-b 优先于首个在线的 node-a。
    expect(await screen.findByText('节点B · 在线 · windows/amd64')).toBeTruthy();
  });

  it('用户改选节点：remember 记忆所选节点，转交数据段携带所选 nodeId', async () => {
    state.nodesState = nodesStateOf([nodeA, nodeB], 'node-a');
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    // 默认选中 prefs 记忆恢复的 node-a，改选 node-b。
    const anchor = await screen.findByText('节点A · 在线 · linux/amd64');
    fireEvent.mouseDown(aiNodeSelectRoot(anchor));
    fireEvent.click(await screen.findByText('节点B · 在线 · windows/amd64'));
    expect(state.fns.rememberNode).toHaveBeenCalledWith('node-b');
    // 改选后下拉显示所选节点（下拉收起，触发器内的文案唯一）。
    await waitFor(() => expect(screen.getAllByText('节点B · 在线 · windows/amd64')
      .some((el) => el.closest('.ant-select'))).toBe(true));
    await fillGoalAndHandOff();
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalled());
    const callArgs = (bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string; nodeId?: string };
    const prompt = String(callArgs.prompt ?? '');
    expect(callArgs.nodeId).toBe('node-b');
    expectPromptLine(prompt, 'nodeId: node-b');
  });

  it('有头/无头开关：默认勾选无头，取消勾选后转交数据段携带 headless: false', async () => {
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    const checkbox = screen.getByRole('checkbox', { name: /以无头浏览器运行/ }) as HTMLInputElement;
    expect(checkbox.checked).toBe(true);
    fireEvent.click(checkbox);
    expect(checkbox.checked).toBe(false);
    await fillGoalAndHandOff();
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalled());
    const prompt = String(((bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string }).prompt ?? '');
    expectPromptLine(prompt, 'headless: false');
  });

  it('切来源清空已选；切回 manual 后无导入清单', async () => {
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string) => {
        if (exp === 'cases.list@1') {
          return { items: [{ id: 'tc-1', code: 'TC-001', name: '登录成功' }], total: 1 };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    await pickCaseItem('TC-001');
    fireEvent.click(screen.getByRole('radio', { name: '自由描述目标' }));
    expect(document.querySelector('.ua-cases-import-list')).toBeNull();
    // 再切回导入清单：已选清空、重新拉取（重新挂载默认收起，展开后再断言叶行）。
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    await waitFor(() => expect(within(importList()).getByText('TC-001')).toBeTruthy());
    const node = treeNodeOf('TC-001');
    expect(node.querySelector('.ant-tree-checkbox-checked')).toBeNull();
  });

  it('互操作来源：提供方在时渲染两页签，「测试用例」清单经 host.plugin.call 拉取并按文档 → 模块树形分组', async () => {
    // WHTEST-1861 回归锚点：本插件自己的 cases/list（返回 UI 自动化用例 UIC-0001）在背景
    // 列表照常可用，但「从『测试用例』导入」清单绝不允许再走它——数据源必须是
    // host.plugin.call(com.wharttest.test-cases, cases.list@1) 的功能用例分页列表。
    fixture.handlers['cases/list'] = () => ({
      items: [{ id: 'uic-1', code: 'UIC-0001', name: '管理员账号密码登录并创建新项目' }],
      total: 1,
      page: 1,
      pageSize: 50,
      modules: [],
    });
    const interop = interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string) => {
        if (exp === 'cases.list@1') {
          return {
            items: [
              { id: 'tc-1', code: 'TC-001', name: '登录成功', documentId: 'doc-login', documentName: '登录需求文档', moduleId: 'mod-auth', moduleName: '登录模块' },
              { id: 'tc-2', code: 'TC-002', name: '退出登录' },
            ],
            total: 2,
          };
        }
        return { items: [{ id: 'rq-1', code: 'REQ-8', title: '下单流程' }], total: 1 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    const group = await screen.findByRole('radiogroup');
    // 需求管理提供方同样在（TC_PROVIDERS），但需求管理与参考 UI 用例页签已移除。
    expect(within(group).getAllByRole('radio').map((b) => b.closest('label')?.textContent)).toEqual([
      '自由描述目标', '从「测试用例」导入',
    ]);
    expect(screen.queryByRole('radio', { name: '从「需求管理」导入' })).toBeNull();
    expect(screen.queryByRole('button', { name: '参考 UI 用例' })).toBeNull();
    const ownListCallsBefore = fixture.invoke.mock.calls.filter((call: unknown[]) => call[0] === 'cases/list').length;
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    // 数据源必须经互操作网关：目标插件 / 契约名逐字断言（WHTEST-1861）。
    expect(interop.pluginCall.mock.calls.some(
      (call) => call[0] === 'com.wharttest.test-cases' && call[1] === 'cases.list@1',
    )).toBe(true);
    // 导入清单不落本插件 cases/list：切页签前后本插件用例接口调用数不变。
    expect(fixture.invoke.mock.calls.filter((call: unknown[]) => call[0] === 'cases/list').length)
      .toBe(ownListCallsBefore);
    // 清单内容是 test-cases 的功能用例（TC-*），绝非本插件的 UI 自动化用例（UIC-*）。
    expect(within(importList()).getByText('TC-001')).toBeTruthy();
    expect(within(importList()).queryByText(/UIC-/)).toBeNull();
    // 树形分组：文档组「登录需求文档」（计数 1）→ 模块组「登录模块」→ 用例叶 TC-001。
    const docNode = treeNodeOf('登录需求文档');
    expect(docNode.querySelector('.ua-cases-mod-count')?.textContent).toBe('1');
    expect(treeNodeOf('登录模块')).toBeTruthy();
    expect(within(importList()).getByText('TC-001')).toBeTruthy();
    // 无文档条目落「未关联文档」兜底组（叶子直挂组下，无模块层）：兜底组行紧跟 TC-002 叶行。
    const rows = treeRows();
    const looseIdx = rows.findIndex((text) => text.includes('未关联文档'));
    expect(rows[looseIdx + 1]).toContain('TC-002');
  });

  it('跨版本勾选（版本范围挑选口径）：清单叶标注所属版本，批次按源用例版本分组、openChat 各带该批版本', async () => {
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string) => {
        if (exp === 'cases.list@1') {
          return {
            items: [
              { id: 'tc-1', code: 'TC-001', name: '登录成功', documentId: 'doc-a', documentName: '文档A', moduleId: 'mod-a', moduleName: '模块A', versionId: 'pv-old', versionName: 'V0.9' },
              { id: 'tc-2', code: 'TC-002', name: '退出登录', documentId: 'doc-a', documentName: '文档A', moduleId: 'mod-a', moduleName: '模块A' },
            ],
            total: 2,
          };
        }
        return { items: [], total: 0 };
      },
    });
    // 全部版本范围：叶子标版本（行自带展示名优先，无版本的回退宿主映射 / 原始 id）。
    updateScope({ lang: 'zh', versionId: 'pv-1', scope: 'all', projectId: 'p-1', canWrite: true, readOnlyReasonKey: '' });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    const leaf1 = treeNodeOf('TC-001');
    expect(leaf1.querySelector('.ua-cases-version')?.textContent).toBe('V0.9');
    // 行内没有版本字段的条目标「未分配版本」（清单条目未回报版本，不冒充生效版本）。
    const leaf2 = treeNodeOf('TC-002');
    expect(leaf2.querySelector('.ua-cases-version')?.textContent).toBe('未分配版本');
    await pickCaseItem('TC-001');
    await pickCaseItem('TC-002');
    await fillGoalAndHandOff();
    // 每版本一批、顺序发起：tc-1（pv-old）→ tc-2（无行内版本 → 回退生效版本 pv-1）。
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalledTimes(2));
    const prompts = bridgeX().openChat.mock.calls.map(
      (call) => String(((call[0] ?? {}) as { prompt?: string }).prompt ?? ''),
    );
    expectPromptLine(prompts[0], 'projectVersionId: pv-old');
    expect(prompts[0]).toContain('runKey: ui-casegen:pv-old:');
    expectPromptLine(prompts[1], 'projectVersionId: pv-1');
    expect(prompts[1]).toContain('runKey: ui-casegen:pv-1:');
  });

  it('树形分组渲染：多文档多模块按首见顺序，「未关联文档」兜底组固定整树垫底', async () => {
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string) => {
        if (exp === 'cases.list@1') {
          return {
            items: [
              { id: 'tc-1', code: 'TC-001', name: '登录成功', documentId: 'doc-a', documentName: '文档A', moduleId: 'mod-a', moduleName: '模块A' },
              { id: 'tc-2', code: 'TC-002', name: '改密', documentId: 'doc-a', documentName: '文档A', moduleId: 'mod-b', moduleName: '模块B' },
              { id: 'tc-3', code: 'TC-003', name: '下单', documentId: 'doc-b', documentName: '文档B', moduleId: 'mod-c', moduleName: '模块C' },
              { id: 'tc-4', code: 'TC-004', name: '无归属' },
            ],
            total: 4,
          };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    // 行序即树序：文档A → 模块A → TC-001 → 模块B → TC-002 → 文档B → 模块C → TC-003 → 兜底 → TC-004。
    const rows = treeRows();
    expect(rows).toHaveLength(10);
    expect(rows[0]).toContain('文档A');
    expect(rows[1]).toContain('模块A');
    expect(rows[2]).toContain('TC-001');
    expect(rows[3]).toContain('模块B');
    expect(rows[4]).toContain('TC-002');
    expect(rows[5]).toContain('文档B');
    expect(rows[8]).toContain('未关联文档');
    expect(rows[9]).toContain('TC-004');
    // 组内计数：文档组 = 组内全部叶子（含「未分配」兜底模块组），模块组 = 自身叶子。
    expect(treeNodeOf('文档A').querySelector('.ua-cases-mod-count')?.textContent).toBe('2');
    expect(treeNodeOf('模块B').querySelector('.ua-cases-mod-count')?.textContent).toBe('1');
    expect(treeNodeOf('未关联文档').querySelector('.ua-cases-mod-count')?.textContent).toBe('1');
  });

  it('未关联需求专项通道（WHTEST-2398）：清单拉取先带 requirementUnlinked:true 专项请求，编号靠后的未关联用例落「未关联文档」组', async () => {
    // 主通道按编号升序翻页：未关联用例沉在窗口之外，专项通道先把它拉齐。提供方按
    // requirementUnlinked 分流：专项请求返回「编号在窗口之外」的未关联用例。
    const seen: Array<Record<string, unknown>> = [];
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string, params?: Record<string, unknown>) => {
        if (exp === 'cases.list@1') {
          seen.push(params ?? {});
          if (params?.requirementUnlinked === true) {
            return { items: [{ id: 'tc-u', code: 'TC-900', name: '未关联冒烟' }], total: 1 };
          }
          return {
            items: [
              { id: 'tc-1', code: 'TC-001', name: '登录成功', documentId: 'doc-a', documentName: '文档A', moduleId: 'mod-a', moduleName: '模块A' },
            ],
            total: 1,
          };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    // 专项请求先于主通道且带 requirementUnlinked: true。
    expect(seen[0]).toMatchObject({ requirementUnlinked: true, page: 1 });
    // 未关联用例入清单并落兜底组（叶直挂组下）。
    const rows = treeRows();
    const noDocIdx = rows.findIndex((text) => text.includes('未关联文档'));
    expect(noDocIdx).toBeGreaterThan(-1);
    expect(rows[noDocIdx + 1]).toContain('TC-900');
    expect(within(importList()).getByText('TC-001')).toBeTruthy();
  });

  it('一次拉全（无手动按钮）：自动翻页到穷尽，头部「共 N 条」，不再有「拉取列表 / 加载更多」', async () => {
    // 450 条按 200 条/页自动翻 3 页（专项通道空集先行），全程无手动刷新 / 加载更多按钮。
    const seen: Array<Record<string, unknown>> = [];
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string, params?: Record<string, unknown>) => {
        if (exp === 'cases.list@1') {
          seen.push(params ?? {});
          const rows = params?.requirementUnlinked === true
            ? []
            : Array.from({ length: 450 }, (_, i) => ({ id: 'tc-' + (i + 1), code: 'TC-' + String(i + 1).padStart(3, '0'), name: '用例 ' + (i + 1) }));
          const size = Number(params?.pageSize ?? 50);
          const start = (Number(params?.page ?? 1) - 1) * size;
          return { items: rows.slice(start, start + size), total: rows.length };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    // 拉全落定：头部从「已加载 X / 450 条」推进到「共 450 条」；200 条/页 × 3 页自动翻完。
    expect(await screen.findByText('共 450 条')).toBeTruthy();
    const listCalls = seen.filter((p) => p.requirementUnlinked !== true);
    expect(listCalls.map((p) => p.page)).toEqual([1, 2, 3]);
    expect(listCalls.every((p) => p.pageSize === 200)).toBe(true);
    expect(screen.queryByRole('button', { name: '拉取列表' })).toBeNull();
    expect(screen.queryByRole('button', { name: '加载更多' })).toBeNull();
    // 450 条全部在树数据里（默认收起，兜底文档组行计数即全量叶数）。
    expect(treeNodeOf('未关联文档').querySelector('.ua-cases-mod-count')?.textContent).toBe('450');
  });

  it('快照缺文档 / 模块名时按需求目录兜底展示（不再显示 doc-xxx 形式的 id）', async () => {
    // 用例上的关联需求快照只在保存时带过坐标才有名称，旧快照常只有 id：CasesTab 已拉好的
    // 需求目录（requirements.list@1）经弹窗的 names 映射按当前名称兜底，目录晚到即升级。
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string, params?: Record<string, unknown>) => {
        if (exp === 'cases.list@1') {
          if (params?.requirementUnlinked === true) return { items: [], total: 0 };
          return {
            items: [
              { id: 'tc-1', code: 'TC-001', name: '登录成功', documentId: 'doc-9', moduleId: 'mod-9' },
            ],
            total: 1,
          };
        }
        if (exp === 'requirements.list@1') {
          return {
            items: [
              { id: 'r-1', code: 'REQ-1', title: '登录', documentId: 'doc-9', documentName: '需求文档九', moduleId: 'mod-9', moduleName: '下单模块' },
            ],
            total: 1,
          };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    // 文档 / 模块组行按目录当前名称展示；id 兜底不再出现。
    await waitFor(() => {
      expect(within(importList()).getByText('需求文档九')).toBeTruthy();
      expect(within(importList()).getByText('下单模块')).toBeTruthy();
    });
    expect(within(importList()).queryByText('doc-9')).toBeNull();
    expect(within(importList()).queryByText('mod-9')).toBeNull();
  });

  it('组级勾选级联：模块组勾选=组内全部，取消一叶后组与文档转半选，文档组勾选=整文档', async () => {
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string) => {
        if (exp === 'cases.list@1') {
          return {
            items: [
              { id: 'tc-1', code: 'TC-001', name: '登录成功', documentId: 'doc-login', documentName: '登录需求文档', moduleId: 'mod-auth', moduleName: '登录模块' },
              { id: 'tc-2', code: 'TC-002', name: '退出登录', documentId: 'doc-login', documentName: '登录需求文档', moduleId: 'mod-auth', moduleName: '登录模块' },
              { id: 'tc-3', code: 'TC-003', name: '支付回调', documentId: 'doc-login', documentName: '登录需求文档', moduleId: 'mod-pay', moduleName: '支付模块' },
            ],
            total: 3,
          };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    // 勾选「登录模块」组：组内两叶级联全选，头部计数带出。
    fireEvent.click(treeNodeCheckbox(treeNodeOf('登录模块')));
    expect(await screen.findByText('已选 2 条')).toBeTruthy();
    expect(treeNodeCheckbox(treeNodeOf('TC-001')).className).toContain('ant-tree-checkbox-checked');
    expect(treeNodeCheckbox(treeNodeOf('TC-002')).className).toContain('ant-tree-checkbox-checked');
    expect(treeNodeCheckbox(treeNodeOf('登录需求文档')).className).toContain('ant-tree-checkbox-indeterminate');
    // 取消一叶：模块组与文档组都转半选（antd 级联半选态），计数回落。
    fireEvent.click(treeNodeCheckbox(treeNodeOf('TC-001')));
    await waitFor(() => expect(treeNodeCheckbox(treeNodeOf('登录模块')).className).toContain('ant-tree-checkbox-indeterminate'));
    expect(treeNodeCheckbox(treeNodeOf('登录需求文档')).className).toContain('ant-tree-checkbox-indeterminate');
    expect(await screen.findByText('已选 1 条')).toBeTruthy();
    // 勾选文档组：整文档（两模块三叶）级联全选；再点一次清空，头部计数隐藏。
    fireEvent.click(treeNodeCheckbox(treeNodeOf('登录需求文档')));
    expect(await screen.findByText('已选 3 条')).toBeTruthy();
    expect(treeNodeCheckbox(treeNodeOf('TC-003')).className).toContain('ant-tree-checkbox-checked');
    fireEvent.click(treeNodeCheckbox(treeNodeOf('登录需求文档')));
    await waitFor(() => expect(screen.queryByText(/已选 \d+ 条/)).toBeNull());
  });

  it('组级勾选后转交载荷不变：仍收集 caseId 集合（goal 摘要带全部勾选条目），caseCount 与 runKey 同构', async () => {
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string) => {
        if (exp === 'cases.list@1') {
          return {
            items: [
              { id: 'tc-1', code: 'TC-001', name: '登录成功', documentId: 'doc-login', documentName: '登录需求文档', moduleId: 'mod-auth', moduleName: '登录模块' },
              { id: 'tc-2', code: 'TC-002', name: '退出登录', documentId: 'doc-login', documentName: '登录需求文档', moduleId: 'mod-auth', moduleName: '登录模块' },
            ],
            total: 2,
          };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    // 文档组级勾选（= 组内全部）后直接转交。
    fireEvent.click(treeNodeCheckbox(treeNodeOf('登录需求文档')));
    expect(await screen.findByText('已选 2 条')).toBeTruthy();
    fireEvent.change(screen.getByLabelText('测试场景与目标说明'), { target: { value: '覆盖登录链路' } });
    fireEvent.click(screen.getByRole('button', { name: /转交 AI 对话生成/ }));
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalled());
    const prompt = String(((bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string }).prompt ?? '');
    expect(prompt).toContain('TC-001 登录成功');
    expect(prompt).toContain('TC-002 退出登录');
    await waitFor(() => expect(captured.save).toBeTruthy());
    expect((captured.save?.progress as Record<string, unknown>).caseCount).toBe(2);
    expect(captured.save).toEqual(expect.objectContaining({
      runKey: uiCasegenRunKey('pv-1', '覆盖登录链路；参考条目：TC-001 登录成功；TC-002 退出登录', []),
    }));
  });

  it('按测试用例导入：数据段带本批参考条目 sources（编号 + 标题 | caseId），指令要求保存用例时回传 sourceCaseId', async () => {
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string) => {
        if (exp === 'cases.list@1') {
          return {
            items: [
              { id: 'tc-1', code: 'TC-001', title: '登录成功', documentId: 'doc-login', documentName: '登录需求文档', moduleId: 'mod-auth', moduleName: '登录模块' },
              { id: 'tc-2', code: 'TC-002', title: '退出登录' },
            ],
            total: 2,
          };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    await pickCaseItem('TC-001');
    await pickCaseItem('TC-002');
    fireEvent.change(screen.getByLabelText('测试场景与目标说明'), { target: { value: '覆盖登录链路' } });
    fireEvent.click(screen.getByRole('button', { name: /转交 AI 对话生成/ }));
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalled());
    const prompt = String(((bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string }).prompt ?? '');
    // 服务端按参考测试用例的目录结构归档：数据段 sources 逐条给出编号 + 标题与 caseId，
    // 指令正文要求模型保存每条用例时回传对应的 sourceCaseId。
    expect(prompt).toContain('sourceCaseId');
    expectPromptLine(prompt, 'sources:');
    expectPromptLine(prompt, '- name: TC-001 登录成功 | id: tc-1');
    expectPromptLine(prompt, '- name: TC-002 退出登录 | id: tc-2');
    // sources 在数据段围栏内（不是指令正文）。
    const [beforeFence, dataBlock] = prompt.split('<<<REQ_HANDOFF_DATA');
    expect(beforeFence).not.toContain('sources:');
    expect(dataBlock).toContain('sources:');
  });

  it('互操作转交：测试用例详情（cases.get@1）压缩成参考摘要随 goal 进数据段，runKey 按该 goal 哈希且无 caseIds 区块', async () => {
    const { pluginCall } = interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string, params?: Record<string, unknown>) => {
        if (exp === 'cases.list@1') {
          return { items: [{ id: 'tc-1', code: 'TC-001', name: '登录成功' }], total: 1 };
        }
        if (exp === 'cases.get@1') {
          expect(params).toEqual({ id: 'tc-1' });
          return { item: { id: 'tc-1', code: 'TC-001', name: '登录成功', preconditions: '已有账号', steps: [{ name: '打开登录页' }, { name: '输入账密' }] } };
        }
        return { items: [], total: 0 };
      },
    });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    await pickCaseItem('TC-001');
    fireEvent.change(screen.getByLabelText('测试场景与目标说明'), { target: { value: '覆盖登录链路' } });
    fireEvent.click(screen.getByRole('button', { name: /转交 AI 对话生成/ }));
    await waitFor(() => expect(bridgeX().openChat).toHaveBeenCalled());
    // 全量详情走 cases.get@1 取回。
    await waitFor(() => expect(pluginCall).toHaveBeenCalledWith('com.wharttest.test-cases', 'cases.get@1', { id: 'tc-1' }));
    const prompt = String(((bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string }).prompt ?? '');
    const goalLine = 'goal: 覆盖登录链路；参考条目：TC-001 登录成功：前置：已有账号；步骤：1.打开登录页 2.输入账密';
    expectPromptLine(prompt, goalLine);
    // 互操作条目不做本插件 caseIds 解析：数据段不带 caseIds 区块。
    expect(prompt.split('\n').some((line) => line.startsWith('caseIds'))).toBe(false);
    expect(captured.save).toEqual(expect.objectContaining({
      runKey: uiCasegenRunKey('pv-1', '覆盖登录链路；参考条目：TC-001 登录成功：前置：已有账号；步骤：1.打开登录页 2.输入账密', []),
    }));
    await waitFor(() => expect(screen.queryByText('AI 生成 UI 自动化用例')).toBeNull());
  });

  it('分批转交（t-1316）：勾选 7 条、并发 6 → 两批（6+1）各一个占位与一次对话发送，其余按模型并发排队', async () => {
    interopBridge({
      listAvailable: async () => TC_PROVIDERS,
      pluginCall: async (_id: string, exp: string) => {
        if (exp === 'cases.list@1') {
          return { items: Array.from({ length: 7 }, (_, i) => ({ id: 'tc-' + (i + 1), code: 'TC-' + String(i + 1).padStart(3, '0'), name: '用例 ' + (i + 1) })), total: 7 };
        }
        return { items: [], total: 0 };
      },
    });
    // 模型并发 6（t-1316）：cases/list 响应携带宿主注入的 aiConcurrency。
    fixture.handlers['cases/list'] = () => ({ items: [], total: 0, page: 1, pageSize: 50, modules: [], aiConcurrency: 6 });
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    fireEvent.click(await screen.findByRole('radio', { name: '从「测试用例」导入' }));
    await waitImportTree();
    // 表头全选勾上全部 7 条（t-1316 起无上限，头部只显示条数）。
    fireEvent.click(document.querySelector('.ua-cases-import-head .ant-checkbox-input') as HTMLInputElement);
    expect(await screen.findByText('已选 7 条')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /转交 AI 对话生成/ }));
    // 两批依次发起：两个占位（不同 runKey）+ 两次 openChat；批次进度文案随批次推进。
    await waitFor(() => expect(bridgeX().openChat.mock.calls.length).toBe(2));
    expect(captured.save).toBeTruthy();
    // 第二批的参考摘要只含第 7 条（批次切片顺序：1-6 → 7）；sources 段同样只带本批条目。
    const secondPrompt = String(((bridgeX().openChat.mock.calls[1][0] ?? {}) as { prompt?: string }).prompt ?? '');
    expect(secondPrompt).toContain('TC-007 用例 7');
    expect(secondPrompt).not.toContain('TC-001');
    expectPromptLine(secondPrompt, '- name: TC-007 用例 7 | id: tc-7');
    expect(secondPrompt).not.toContain('| id: tc-1\n');
    const firstPrompt = String(((bridgeX().openChat.mock.calls[0][0] ?? {}) as { prompt?: string }).prompt ?? '');
    expectPromptLine(firstPrompt, '- name: TC-001 用例 1 | id: tc-1');
    expectPromptLine(firstPrompt, '- name: TC-006 用例 6 | id: tc-6');
    expect(firstPrompt).not.toContain('| id: tc-7');
    // 两次转交后弹窗自动关闭。
    await waitFor(() => expect(screen.queryByText('AI 生成 UI 自动化用例')).toBeNull());
  });

  it('超长 / 多行目标文本：占位钥匙按数据段同款 sanitize 后哈希，与对话工具收到的 goal 一致（J1dwnddMDnqCCsBJ）', async () => {
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    const longGoal = Array.from({ length: 300 }, (_, i) => '第 ' + (i + 1) + ' 步验证登录后的页面跳转与提示文案').join('\n');
    fireEvent.change(screen.getByLabelText('测试场景与目标说明'), { target: { value: longGoal } });
    fireEvent.click(screen.getByRole('button', { name: /转交 AI 对话生成/ }));
    await waitFor(() => expect(captured.save).toBeTruthy());
    const expectedGoal = sanitizeValue(longGoal, 4000);
    expect(captured.save).toEqual(expect.objectContaining({ runKey: uiCasegenRunKey('pv-1', expectedGoal, []) }));
    expect(expectedGoal.length).toBeLessThanOrEqual(4000);
    expect(expectedGoal).not.toContain('\n');
  });

  it('有头开关后果提示：取消无头勾选即提示无图形环境的两种结局（J1dwnddM29UoEmYx）', async () => {
    render(
      <AntdApp>
        <CasesTab keyword="" />
      </AntdApp>,
    );
    await openDialog();
    expect(screen.queryByText(/无图形环境/)).toBeNull();
    fireEvent.click(screen.getByRole('checkbox', { name: '以无头浏览器运行' }));
    expect(await screen.findByText(/无图形环境下用例验证会直接失败/)).toBeTruthy();
  });

});

describe('decideProbeNodeId（下拉默认选中值推荐）', () => {
  const mk = (ids: string[], selectedId = '') => ({
    online: () => ids.map((id) => ({ nodeId: id, status: 'online' })),
    selectedId,
    isOnline: (id: string) => ids.includes(id),
  });

  it('唯一在线节点直接用（优先于离线的记忆节点）', () => {
    expect(decideProbeNodeId(mk(['n-1']))).toBe('n-1');
    expect(decideProbeNodeId(mk(['n-1'], 'n-9'))).toBe('n-1');
  });

  it('多个在线节点优先用 prefs 记住的在线节点', () => {
    expect(decideProbeNodeId(mk(['n-1', 'n-2'], 'n-2'))).toBe('n-2');
  });

  it('多个在线且无（或失效的）记忆节点时回落首个在线节点', () => {
    expect(decideProbeNodeId(mk(['n-1', 'n-2'], ''))).toBe('n-1');
    expect(decideProbeNodeId(mk(['n-1', 'n-2'], 'n-9'))).toBe('n-1');
  });

  it('没有任何在线节点返回空串：调用方禁用转交按钮且不发请求', () => {
    expect(decideProbeNodeId(mk([]))).toBe('');
    expect(decideProbeNodeId(mk([], 'n-9'))).toBe('');
  });
});

describe('public/bridge.js 真实桥接导出（防漏写 openChat/openChatSession）', () => {
  it('挂载的 window.PLUGIN_BRIDGE 暴露 openChat 与 openChatSession', async () => {
    const { readFileSync } = await import('node:fs');
    const { resolve } = await import('node:path');
    const bridgeCode = readFileSync(
      resolve(__dirname, '../../../../public/bridge.js'),
      'utf8',
    );
    const prevBridge = window.PLUGIN_BRIDGE;
    try {
      delete window.PLUGIN_BRIDGE;
      // eslint-disable-next-line no-new-func
      new Function(bridgeCode)();
      const mounted = (window as unknown as { PLUGIN_BRIDGE?: Record<string, unknown> }).PLUGIN_BRIDGE;
      expect(typeof mounted?.openChat).toBe('function');
      expect(typeof mounted?.openChatSession).toBe('function');
      expect(bridgeCode).toContain('payload.ref = ref.trim()');
    } finally {
      window.PLUGIN_BRIDGE = prevBridge;
    }
  });
});
