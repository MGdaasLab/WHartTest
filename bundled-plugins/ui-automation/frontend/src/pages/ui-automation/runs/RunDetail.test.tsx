import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { App as AntdApp } from 'antd';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import App from '../../../App';
import { UiAppProvider } from '../../../app/context';
import { HostProvider } from '../../../hooks/useHost';
import { RunDetail } from './RunDetail';
import { installBridge, removeBridge, type BridgeFixture } from '../../../test/mockBridge';
import type { Run, RunCaseResult, RunStep } from '../../../types';
import { b64ToBytes, bytesToBase64, buildTraceReplayUrl, concatBytes, TRACE_CHUNK_BYTES, TRACE_DOWNLOAD_MAX_BYTES } from './detail/trace';
import { parseWhartUiTaskLog } from './detail/whartUiTaskLog';
import { clearWhartUiShotCache } from './detail/InlineShot';
import { RUN_DETAIL_COPIES } from './i18nDetail';
import type { ReportShotDeps } from './detail/reportExport';

// 导出报告时的缩略图编码走 canvas，jsdom 里没有：只把这一处换成桩；取图、占位图与文本转换
// 仍用真实实现（WHTEST-2238）。
const reportThumbStub = vi.hoisted(() => ({ thumb: vi.fn() }));
vi.mock('./detail/reportExportDom', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./detail/reportExportDom')>();
  return {
    ...actual,
    reportShotDeps: (label: string): ReportShotDeps => ({
      ...actual.reportShotDeps(label),
      thumb: reportThumbStub.thumb,
    }),
  };
});

/** 报告骨架里的一张截图：与 worker script_export.shot_placeholder 同一形状。 */
function shotFigure(artifactId: string, sizeBytes = 3): string {
  return `<figure class="shot"><img src="wht-shot:${artifactId}:${sizeBytes}" alt="${artifactId}"><figcaption>${artifactId}</figcaption></figure>`;
}

function encodeBase64Utf8(text: string): string {
  return bytesToBase64(new TextEncoder().encode(text));
}

function decodeBase64Utf8(base64: string): string {
  return new TextDecoder().decode(b64ToBytes(base64));
}

function stepFixture(overrides: Partial<RunStep> = {}): RunStep {
  return {
    stepId: 's-' + String(overrides.no ?? 1),
    no: overrides.no ?? 1,
    name: '',
    action: '',
    target: null,
    value: '',
    status: 'passed',
    durationMs: 0,
    message: '',
    screenshotId: '',
    locatorHealed: false,
    usedLocator: null,
    extracted: null,
    domSnapshot: '',
    blockedRequests: [],
    ...overrides,
  };
}

function runFixture(overrides: Partial<Run> = {}): Run {
  return {
    id: 'r-1',
    versionId: 'pv-1',
    code: 'RUN-1',
    name: '登录链路执行',
    status: 'done',
    environmentId: 'env-a',
    environmentName: '测试环境',
    nodeId: 'n1',
    nodeName: '节点一',
    browser: 'chromium',
    headless: true,
    engine: 'playwright',
    caseIds: [],
    suiteIds: [],
    total: 4,
    passed: 3,
    failed: 1,
    error: 0,
    skipped: 0,
    passRate: 75,
    durationMs: 17547,
    errorMessage: '',
    createdBy: 'u-1',
    createdAt: '2026-12-16T10:00:00Z',
    startedAt: '2026-12-16T10:00:01Z',
    finishedAt: '2026-12-16T10:00:19Z',
    results: [],
    ...overrides,
  };
}

const FULL_LOG = [
  '命令：whart-ui run --url http://127.0.0.1:3081/app --goal 登录系统 --out /tmp/whart-ui-out-1.json（URL 已脱敏）',
  'whart-ui 执行成功（exit 0）。',
  '模型执行步骤（3 步）：',
  '  1. 打开页面（页面：http://127.0.0.1:3081/） -> 成功',
  '  2. 点击 登录按钮 -> 成功',
  '  3. 断言 元素可见 -> 失败',
  '最终页面 URL：http://127.0.0.1:3081/app/projects',
  '模型侧耗时 3456 ms（whart-ui --out 上报的模型执行耗时，区别于平台计时）',
  '目标：登录系统并验证跳转',
  '第二步：进入项目首页',
  '输出：步骤 3 失败：元素未找到',
  '重试 1 次仍失败',
].join('\n');


function playwrightResults() {
  return [{
    caseId: 'c-1',
    code: 'UIC-0001',
    name: '登录成功',
    status: 'failed',
    durationMs: 8000,
    message: '元素未找到：login-btn',
    steps: [
      stepFixture({ no: 1, name: '打开登录页', action: 'goto', target: '/login', durationMs: 1200 }),
      stepFixture({ no: 2, name: '点击登录', action: 'click', target: '登录按钮', status: 'failed',
        locatorHealed: true, message: 'Timeout 5000ms exceeded.', screenshotId: 'shot-1', durationMs: 5200 }),
    ],
    lastUrl: '',
    goalBackfilled: true,
  }];
}

/** 两个用例的执行结果（多用例收起 / 展开回归用）：用例 1 失败带 trace 与两张截图，用例 2 通过带一张截图。 */
function multiCaseResults() {
  return [
    {
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'failed', durationMs: 8000,
      message: '元素未找到：login-btn',
      steps: [stepFixture({ no: 1, name: '打开登录页', action: 'goto', target: '/login', durationMs: 1200 })],
      lastUrl: '',
      traceArtifactId: 't-c1',
      screenshotIds: ['art-1', 'art-11'], screenshotNames: ['shot-1', 'shot-1b'],
    },
    {
      caseId: 'c-2', code: 'UIC-0002', name: '登出成功', status: 'passed', durationMs: 4000,
      message: '',
      steps: [stepFixture({ no: 1, name: '打开首页', action: 'goto', target: '/home', durationMs: 900 })],
      lastUrl: '',
      screenshotIds: ['art-2'], screenshotNames: ['shot-2'],
    },
  ];
}

function caseHeads(): HTMLElement[] {
  return [...document.querySelectorAll('.ua-rd-case-head')] as HTMLElement[];
}

/** 一条步骤行各带自己截图的用例结果：screenshotNames 仍是产物文件名（WHTEST-2238 图注回归用）。 */
function captionedResult(): RunCaseResult {
  const steps = [
    stepFixture({ no: 1, name: '打开登录页', action: 'goto', message: '已打开 /login', screenshotId: 'art-1' }),
    stepFixture({ no: 2, action: 'fill', target: '用户名', value: 'alice', screenshotId: 'art-2' }),
    stepFixture({ no: 3, action: 'click', target: '登录', screenshotId: 'art-3' }),
    stepFixture({ no: 4, action: 'screenshot', message: '已截取当前视口截图', screenshotId: 'art-4' }),
    // 第 5 步的截图没入库：图注条里没有它。
    stepFixture({ no: 5, action: 'click', target: '提交', message: '第 5 步；截图保存失败（step-05.jpg）' }),
  ];
  return {
    caseId: 'c-1', code: 'UIC-0003', name: '密码错误登录', status: 'passed', durationMs: 9001, message: '',
    steps, lastUrl: '',
    screenshotIds: ['art-1', 'art-2', 'art-3', 'art-4', 'art-9'],
    screenshotNames: [
      'whart-ui-01-step-01.jpg', 'whart-ui-02-step-02.jpg', 'whart-ui-03-step-03.jpg',
      'whart-ui-04-step-04.jpg', 'step_9_done',
    ],
  };
}

const STEP_CAPTIONS = ['步骤 1 · 打开登录页', '步骤 2 · 输入「alice」到「用户名」', '步骤 3 · 点击「登录」', '步骤 4', 'step_9_done'];

function shotCaptions(selector: string, expectedCount: number): Promise<HTMLElement[]> {
  return waitFor(() => {
    const nodes = [...document.querySelectorAll(selector)] as HTMLElement[];
    if (nodes.length !== expectedCount) throw new Error(`captions under ${selector}: ${nodes.length}`);
    return nodes;
  });
}

let detailRun: Run;
let fixture: BridgeFixture;

const baseHandlers = {
  status: () => ({ counts: { cases: 2, suites: 1, runs: 1 }, engine: { ready: true }, onlineNodeCount: 1 }),
  'migration/legacy-environments': () => ({ items: [] }),
  'execution-nodes/list': () => ({ items: [{ nodeId: 'n1', name: '节点一', status: 'online', osName: 'linux', arch: 'amd64' }] }),
  'runs/list': () => ({ items: [runFixture()], total: 1, page: 1, pageSize: 20 }),
  'runs/get': () => ({ item: detailRun }),
};

function renderApp() {
  return render(<HostProvider><App /></HostProvider>);
}

async function openRunDetailAction() {
  fireEvent.click(await screen.findByRole('button', { name: '查看详情' }));
}

async function openDetail() {
  fireEvent.click(await screen.findByRole('radio', { name: /执行记录/ }));
  await screen.findByText('RUN-1');
  await openRunDetailAction();
  await screen.findByTestId('run-detail-title');
}

function invokeCalls(action: string): Record<string, unknown>[] {
  return fixture.invoke.mock.calls
    .filter((call: unknown[]) => call[0] === action)
    .map((call: unknown[]) => ((call[2] || {}) as Record<string, unknown>));
}

function invokeCount(action: string): number {
  return fixture.invoke.mock.calls.filter((call: unknown[]) => call[0] === action).length;
}

function caseDiagnoseButton() {
  const buttons = screen.getAllByRole('button', { name: 'AI 修复并重试' });
  const withText = buttons.find((el) => el.textContent === 'AI 修复并重试');
  expect(withText).toBeTruthy();
  return withText as HTMLButtonElement;
}

describe("RunDetail", () => {
  beforeEach(() => {
    removeBridge();
    clearWhartUiShotCache();
    reportThumbStub.thumb.mockReset();
    detailRun = runFixture({ results: playwrightResults() });
    fixture = installBridge({ handlers: { ...baseHandlers } });
  });

  afterEach(() => {
    cleanup();
    removeBridge();
  });

  it('renders header, KPI summary, meta and Playwright step rows for a done run', async () => {
    renderApp();
    await openDetail();
    expect(screen.getByTestId('run-detail-title').textContent).toBe('执行详情 · RUN-1 登录链路执行');
    // 修复后主页常驻，列表与抽屉可能展示同名状态/指标；这里显式限定抽屉正文。
    const detail = within(screen.getByTestId('run-detail-body'));
    expect(detail.getByText('已完成')).toBeTruthy();
    expect(detail.getByText('3 / 4')).toBeTruthy();
    expect(detail.getByText('75%')).toBeTruthy();
    expect(detail.getByText('17.5 秒')).toBeTruthy();
    expect(detail.getByText('节点一')).toBeTruthy();
    expect(detail.getByText('测试环境')).toBeTruthy();
    expect(detail.getByText('Playwright 步骤引擎')).toBeTruthy();
    expect(detail.getByText('Chromium · 无头')).toBeTruthy();
    expect(detail.getByText('UIC-0001')).toBeTruthy();
    expect(detail.getByText('备选定位器自愈')).toBeTruthy();
    expect(detail.getByText('执行目标已回填')).toBeTruthy();
    expect(detail.getByText('Timeout 5000ms exceeded.')).toBeTruthy();
    expect(detail.getByText('5.2 秒')).toBeTruthy();
    // 终态 run 无取消按钮；底部操作条有导出与关闭。
    expect(screen.queryByRole('button', { name: '取消执行' })).toBeNull();
    expect(screen.getByRole('button', { name: '导出 HTML 报告' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /^关\s*闭$/ })).toBeTruthy();
    const calls = invokeCalls('runs/get');
    expect(calls[0]).toEqual(expect.objectContaining({ runId: 'r-1' }));
  });

  it('轮询防闪（WHTEST-2152）：runs/get 同载荷秒不再重渲详情正文，载荷变化才落 DOM', async () => {
    // 真实链路每秒反序列化出全新对象：handler 每次返回克隆，防闪门必须按内容判等
    // （而非对象引用）跳过 setRun。断言口径取「详情正文 DOM 变更数」：静止秒正文零变更
    // （页面不闪的直接因果），载荷落终态那一拍正文照常更新、轮询随之停止。
    detailRun = runFixture({ status: 'running', passRate: null, finishedAt: null, results: playwrightResults() });
    fixture.handlers['runs/get'] = () => ({ item: { ...detailRun } });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let mutations = 0;
    let observer: MutationObserver | null = null;
    try {
      render(
        <HostProvider>
          <AntdApp>
            <UiAppProvider>
              <RunDetail runId="r-1" onClose={() => {}} />
            </UiAppProvider>
          </AntdApp>
        </HostProvider>,
      );
      await screen.findByTestId('run-detail-title');
      const bodyNode = screen.getByTestId('run-detail-body');
      observer = new MutationObserver((records) => { mutations += records.length; });
      observer.observe(bodyNode, { childList: true, subtree: true, characterData: true, attributes: true });
      // 放三拍：壳层首屏加载（status / env / nodes / prefs）与首轮门内提交全部落定后再取基线，
      // 避免把一次性装载的 DOM 变更误计入轮询窗口。
      await act(async () => { await vi.advanceTimersByTimeAsync(3200); });
      mutations = 0;
      for (let second = 0; second < 3; second += 1) {
        await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      }
      // 三次同载荷轮询：详情正文零 DOM 变更（防闪门生效，页面不闪）。
      expect(mutations).toBe(0);
      detailRun = { ...detailRun, status: 'done', passRate: 75 };
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      // 载荷变化的那一拍恢复更新：正文落终态文案，且轮询随之停止。
      await screen.findByText('已完成');
      expect(mutations).toBeGreaterThan(0);
      const atTerminal = mutations;
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      expect(mutations).toBe(atTerminal);
    } finally {
      observer?.disconnect();
      vi.useRealTimers();
    }
  });

  it('polls runs/get once per second while active, stops at terminal status and after unmount', async () => {
    detailRun = runFixture({ status: 'running', passRate: null, finishedAt: null, results: playwrightResults() });
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderApp();
      await openDetail();
      const afterMount = invokeCount("runs/get");
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(invokeCount("runs/get")).toBe(afterMount + 1);
      detailRun = { ...detailRun, status: 'done', passRate: 75 };
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      const atTerminal = invokeCount("runs/get");
      expect(atTerminal).toBe(afterMount + 2);
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      expect(invokeCount("runs/get")).toBe(atTerminal);
      cleanup();
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(invokeCount("runs/get")).toBe(atTerminal);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows a retryable error state when runs/get fails', async () => {
    fixture.handlers['runs/get'] = () => { throw new Error('boom'); };
    renderApp();
    fireEvent.click(await screen.findByRole('radio', { name: /执行记录/ }));
    await screen.findByText('RUN-1');
    fireEvent.click(screen.getByRole('button', { name: '查看详情' }));
    await screen.findByText('执行详情加载失败');
    expect(screen.getByText('boom')).toBeTruthy();
    expect(screen.getByRole('button', { name: /^重\s*试$/ })).toBeTruthy();
  });

  it('closes back to the main view through the single onClose exit', async () => {
    renderApp();
    await openDetail();
    fireEvent.click(screen.getByRole('button', { name: /^关\s*闭$/ }));
    await screen.findByRole('button', { name: '发起执行' });
  });

  it('cancels an active run from the footer and refreshes to 已取消', async () => {
    detailRun = runFixture({ status: 'running', passRate: null, finishedAt: null, results: playwrightResults() });
    // 取消即置终态（WHEST-2136：后端 runs/cancel 立即落库 cancelled）：断言详情页取消
    // 真实调用 runs/cancel，并随后立即重取 runs/get 刷新出「已取消」。
    fixture.handlers['runs/cancel'] = () => {
      detailRun = runFixture({ status: 'cancelled', passRate: null, finishedAt: null, results: [] });
      return { id: 'r-1' };
    };
    renderApp();
    await openDetail();
    const before = invokeCount('runs/get');
    fireEvent.click(screen.getByRole('button', { name: '取消执行' }));
    await waitFor(() => expect(invokeCalls('runs/cancel')[0]).toEqual(expect.objectContaining({ runId: 'r-1' })));
    await waitFor(() => expect(invokeCount('runs/get')).toBeGreaterThan(before));
    await waitFor(() => expect(screen.getByText('已取消')).toBeTruthy());
  });

  it('exports the self-contained HTML report via exports/run + host.download', async () => {
    renderApp();
    await openDetail();
    fireEvent.click(screen.getByRole('button', { name: '导出 HTML 报告' }));
    await waitFor(() => expect(invokeCalls('exports/run')[0]).toEqual(expect.objectContaining({
      runId: 'r-1', projectName: '演示项目', versionName: 'v1.0.0',
    })));
    await waitFor(() => expect(screen.getByText('导出成功')).toBeTruthy());
    expect(fixture.downloads[0]).toEqual(expect.objectContaining({ mimeType: 'text/html' }));
  });

  it('导出报告时把骨架里的每张截图都填上：装得下就嵌原图（WHTEST-2238）', async () => {
    const skeleton = `<html><body><section class="case"><div class="case-body">${shotFigure('art-1')}${shotFigure('art-2')}${shotFigure('art-1')}</div></section></body></html>`;
    fixture.handlers['exports/run'] = () => ({
      filename: 'ui-report-RUN-1.html', mimeType: 'text/html', contentBase64: encodeBase64Utf8(skeleton),
    });
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => {
      const artifactId = String(payload.artifactId || '');
      return { id: artifactId, mimeType: 'image/jpeg', sizeBytes: 3, dataBase64: 'QUJD' };
    };
    renderApp();
    await openDetail();
    fireEvent.click(screen.getByRole('button', { name: '导出 HTML 报告' }));
    await waitFor(() => expect(screen.getByText('导出成功')).toBeTruthy());
    const download = fixture.downloads[0];
    expect(download).toEqual(expect.objectContaining({
      filename: 'ui-report-RUN-1.html', mimeType: 'text/html',
    }));
    const html = decodeBase64Utf8(String(download.contentBase64));
    // 骨架里三处占位符全部换成截图，不再留 whart-shot: 占位、也不再有丢图的预算。
    expect(html).not.toContain('wht-shot:');
    expect(html.match(/src="data:image\/jpeg;base64,QUJD"/g)).toHaveLength(3);
    // 同一张截图被引用两处，只取回一次。
    expect(invokeCalls('artifacts/get')).toEqual([{ artifactId: 'art-1' }, { artifactId: 'art-2' }]);
    expect(reportThumbStub.thumb).not.toHaveBeenCalled();
  });

  it('导出报告时原图装不下就嵌缩略图，取不到的那张用占位图顶上（WHTEST-2238）', async () => {
    reportThumbStub.thumb.mockImplementation(async () => 'data:image/jpeg;base64,/9j/thumb');
    // 每张原图声明 9 MB：三张合计远超宿主 20 MiB 下载上限 → 必须走缩略图。
    const skeleton = `<html><body>${shotFigure('art-1', 9_000_000)}${shotFigure('art-2', 9_000_000)}${shotFigure('art-3', 9_000_000)}</body></html>`;
    fixture.handlers['exports/run'] = () => ({
      filename: 'ui-report-RUN-1.html', mimeType: 'text/html', contentBase64: encodeBase64Utf8(skeleton),
    });
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => {
      const artifactId = String(payload.artifactId || '');
      if (artifactId === 'art-2') return { ok: false, code: 'not_found', message: '截图不存在或无权访问。' };
      return { id: artifactId, mimeType: 'image/jpeg', sizeBytes: 9_000_000, dataBase64: 'QUJD' };
    };
    renderApp();
    await openDetail();
    fireEvent.click(screen.getByRole('button', { name: '导出 HTML 报告' }));
    await waitFor(() => expect(screen.getByText('导出成功')).toBeTruthy());
    const html = decodeBase64Utf8(String(fixture.downloads[0].contentBase64));
    expect(html).not.toContain('wht-shot:');
    expect(html).toContain('src="data:image/jpeg;base64,/9j/thumb" alt="art-1"');
    expect(html).toContain('src="data:image/jpeg;base64,/9j/thumb" alt="art-3"');
    // 取不到的那张不留断图：占位图（文案「截图不可用」按 URL 编码在 SVG 里）顶在原位。
    expect(html).toMatch(/src="data:image\/svg\+xml;charset=utf-8,[^"]*" alt="art-2"/);
    expect(html).toContain(encodeURIComponent('截图不可用'));
    expect(reportThumbStub.thumb).toHaveBeenCalled();
  });

  it('导出报告失败时提示错误、不触发下载', async () => {
    fixture.handlers['exports/run'] = () => { throw new Error('导出失败'); };
    renderApp();
    await openDetail();
    fireEvent.click(screen.getByRole('button', { name: '导出 HTML 报告' }));
    await waitFor(() => expect(screen.getByText('导出失败')).toBeTruthy());
    expect(fixture.downloads).toEqual([]);
  });

  it('截图图注对回步骤：显示「步骤 N · 步骤描述」而不是文件名（WHTEST-2238）', async () => {
    detailRun = runFixture({ results: [captionedResult()] });
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => (
      { id: String(payload.artifactId || ''), mimeType: 'image/jpeg', sizeBytes: 3, dataBase64: 'QUJD' }
    );
    renderApp();
    await openDetail();
    const captions = await shotCaptions('.ua-rd-case-body .ua-wu-shot-cap', 5);
    // 对得回步骤的写步骤名（显式「截图」步骤没有可读描述，只有「步骤 4」）；对不回的沿用存储的展示名。
    expect(captions.map((node) => node.textContent)).toEqual(STEP_CAPTIONS);
    // 图注单行省略，title 给全文；alt 与图注同文。
    expect(captions[2].getAttribute('title')).toBe('步骤 3 · 点击「登录」');
    expect(document.querySelector('img[data-r-shot="art-3"]')?.getAttribute('alt')).toBe('步骤 3 · 点击「登录」');
    expect(document.querySelector('img[data-r-shot="art-9"]')?.getAttribute('alt')).toBe('step_9_done');
    expect(document.querySelector('.ua-rd-inner')?.textContent).not.toContain('whart-ui-01-step-01.jpg');
  });

  it('多用例收起态的截图条同样用步骤名做图注（WHTEST-2238）', async () => {
    const first = captionedResult();
    detailRun = runFixture({
      results: [
        first,
        {
          ...first, caseId: 'c-2', code: 'UIC-0004', name: '登出', steps: [],
          screenshotNames: ['a', 'b', 'c', 'd', 'e'],
        },
      ],
    });
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => (
      { id: String(payload.artifactId || ''), mimeType: 'image/jpeg', sizeBytes: 3, dataBase64: 'QUJD' }
    );
    renderApp();
    await openDetail();
    const captions = await shotCaptions('.ua-rd-case-strip .ua-wu-shot-cap', 10);
    expect(captions.slice(0, 5).map((node) => node.textContent)).toEqual(STEP_CAPTIONS);
    // 没有步骤可对的用例沿用存储的展示名，不冒充步骤。
    expect(captions.slice(5).map((node) => node.textContent)).toEqual(['a', 'b', 'c', 'd', 'e']);
  });

  it('图注文案中英成对：有描述「步骤 N · 描述」，无描述只有「步骤 N」（WHTEST-2238）', () => {
    expect(RUN_DETAIL_COPIES.zh.stepShotCaption(3, '点击「登录」')).toBe('步骤 3 · 点击「登录」');
    expect(RUN_DETAIL_COPIES.zh.stepShotCaption(4, '')).toBe('步骤 4');
    expect(RUN_DETAIL_COPIES.en.stepShotCaption(3, 'Click "Login"')).toBe('Step 3 · Click "Login"');
    expect(RUN_DETAIL_COPIES.en.stepShotCaption(4, '')).toBe('Step 4');
  });

  it('whart-ui branch renders task-log sections, verdict pill and hides steps/diagnose', async () => {
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'passed', durationMs: 3000,
      message: FULL_LOG, steps: [],
      lastUrl: '',
    }] });
    renderApp();
    await openDetail();
    expect(screen.getByText('whart-ui 模型驱动')).toBeTruthy();
    expect(screen.getByText('命令')).toBeTruthy();
    expect(screen.getByText('whart-ui run --url http://127.0.0.1:3081/app --goal 登录系统 --out /tmp/whart-ui-out-1.json（URL 已脱敏）')).toBeTruthy();
    expect(screen.getByText('whart-ui 执行成功（exit 0）。')).toBeTruthy();
    expect(document.querySelector('.ua-rd-case-body .status--success')).toBeTruthy();
    expect(screen.getByText('模型执行步骤（3 步）')).toBeTruthy();
    expect(screen.getByText(/1\. 打开页面（页面：http:\/\/127\.0\.0\.1:3081\/） -> 成功/)).toBeTruthy();
    expect(screen.getByText('最终页面 URL / 模型侧耗时')).toBeTruthy();
    expect(screen.getByText('http://127.0.0.1:3081/app/projects')).toBeTruthy();
    expect(screen.getByText('3456 ms（whart-ui --out 上报的模型执行耗时，区别于平台计时）')).toBeTruthy();
    expect(screen.getByText('目标')).toBeTruthy();
    expect(screen.getByText(/第二步：进入项目首页/)).toBeTruthy();
    expect(screen.getByText(/步骤 3 失败：元素未找到/)).toBeTruthy();
    expect(screen.getByText(/重试 1 次仍失败/)).toBeTruthy();
    // whart-ui 无步骤表格、AI 诊断入口隐藏。（上游重构后主页在抽屉下常驻，列表行的
    // AI 修复并重试入口仍在可访问树里；这里显式限定抽屉正文判定隐藏。）
    const detail = within(screen.getByTestId('run-detail-body'));
    expect(detail.queryByRole('button', { name: 'AI 修复并重试' })).toBeNull();
  });

  it('whart-ui missing sections render only existing blocks; empty output shows 无输出', async () => {
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'failed', durationMs: 3000,
      message: '目标：登录\n输出：', steps: [],
      lastUrl: '',
    }] });
    renderApp();
    await openDetail();
    expect(screen.getByText('目标')).toBeTruthy();
    expect(screen.getByText('输出')).toBeTruthy();
    expect(screen.getByText('无输出')).toBeTruthy();
    expect(screen.queryByText('命令')).toBeNull();
    expect(screen.queryByText('最终页面 URL / 模型侧耗时')).toBeNull();
  });

  it('whart-ui --out warning line is kept in the meta notes block', async () => {
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'failed', durationMs: 3000,
      message: [
        '命令：whart-ui run --url http://a --goal g --out /tmp/o.json（URL 已脱敏）',
        'whart-ui 执行失败（exit 1）。',
        '--out 增强信息不可用：--out 记录不存在',
        '目标：登录',
        '输出：exit 1',
      ].join('\n'), steps: [],
      lastUrl: '',
    }] });
    renderApp();
    await openDetail();
    expect(screen.getByText('--out 增强信息不可用：--out 记录不存在')).toBeTruthy();
    expect(document.querySelector('.ua-rd-case-body .status--danger')).toBeTruthy();
  });

  it('whart-ui unparsable message falls back to the raw block', async () => {
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'cancelled', durationMs: 3000,
      message: '执行已取消', steps: [],
      lastUrl: '',
    }] });
    renderApp();
    await openDetail();
    expect(screen.getByText('执行已取消')).toBeTruthy();
    expect(screen.queryByText('命令')).toBeNull();
    expect(screen.queryByText('输出')).toBeNull();
  });

  it('whart-ui inline shots load once per artifact, show captions and drop head shot buttons; cache survives reopen', async () => {
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'passed', durationMs: 3000,
      message: FULL_LOG, steps: [],
      lastUrl: '',
      screenshotIds: ['art-1', 'art-2'], screenshotNames: ['step_2_fill', 'step_3_assert'],
    }] });
    const shotBase64: Record<string, string> = { 'art-1': 'QUFB', 'art-2': 'QkJC' };
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => {
      const id = String(payload.artifactId);
      if (!(id in shotBase64)) throw new Error("artifact missing: " + id);
      return { id, mimeType: 'image/png', sizeBytes: 3, dataBase64: shotBase64[id] };
    };
    renderApp();
    await openDetail();
    // 展开态正文已有三列截图网格：头部「查看截图 1..N」一排按钮冗余，不再渲染（t-1387）。
    expect(screen.queryByRole('button', { name: '查看截图 1' })).toBeNull();
    expect(screen.queryByRole('button', { name: '查看截图 2' })).toBeNull();
    // 占位 img 逐张 artifacts/get 填 src（内嵌缓存与整组预览预取各拉一次：集合一致即可）。
    await waitFor(() => expect((document.querySelector('img[data-r-shot="art-1"]') as HTMLImageElement | null)?.src).toBe('data:image/png;base64,QUFB'));
    expect((document.querySelector('img[data-r-shot="art-2"]') as HTMLImageElement).src).toBe('data:image/png;base64,QkJC');
    expect(screen.getByText('step_2_fill')).toBeTruthy();
    expect(screen.getByText('step_3_assert')).toBeTruthy();
    // 文件名标签带完整文件名 title（t-1392）：单行省略后悬停可看全名。
    expect((document.querySelector('.ua-wu-shot-cap') as HTMLElement).getAttribute('title')).toBe('step_2_fill');
    expect([...new Set(invokeCalls('artifacts/get').map((p) => p.artifactId))].sort()).toEqual(['art-1', 'art-2']);
    // 截图区块排在「输出」之后。
    const body = document.querySelector("[data-testid=\"run-detail-body\"]") as HTMLElement;
    expect(body.textContent.indexOf('重试 1 次仍失败')).toBeLessThan(body.innerHTML.indexOf('ua-wu-shots'));
    // 缓存：关闭后重开同一详情零新增 artifacts/get（内嵌与预览双缓存都命中）。
    const callsBeforeReopen = invokeCount('artifacts/get');
    fireEvent.click(screen.getByRole('button', { name: /^关\s*闭$/ }));
    await screen.findByRole('button', { name: '发起执行' });
    await openRunDetailAction();
    await waitFor(() => expect((document.querySelector('img[data-r-shot="art-1"]') as HTMLImageElement | null)?.src).toBe('data:image/png;base64,QUFB'));
    expect(invokeCount('artifacts/get')).toBe(callsBeforeReopen);
  });

  it('a broken inline shot only swaps its own placeholder and keeps the others', async () => {
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'passed', durationMs: 3000,
      message: FULL_LOG, steps: [],
      lastUrl: '',
      screenshotIds: ['art-1', 'art-2'], screenshotNames: ['step_2_fill', 'step_3_assert'],
    }] });
    const shotBase64: Record<string, string> = { 'art-1': 'QUFB' };
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => {
      const id = String(payload.artifactId);
      if (!(id in shotBase64)) throw new Error("artifact missing: " + id);
      return { id, mimeType: 'image/png', sizeBytes: 3, dataBase64: shotBase64[id] };
    };
    renderApp();
    await openDetail();
    await waitFor(() => expect((document.querySelector('img[data-r-shot="art-1"]') as HTMLImageElement | null)?.src).toBe('data:image/png;base64,QUFB'));
    await screen.findByText('artifact missing: art-2');
    expect(document.querySelector('img[data-r-shot="art-2"]')).toBeNull();
    expect(document.querySelector('.ua-wu-shot--error')).toBeTruthy();
  });

  it('clicking an inline shot opens the grouped preview with position indicator', async () => {
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'passed', durationMs: 3000,
      message: FULL_LOG, steps: [],
      lastUrl: '',
      screenshotIds: ['art-2'], screenshotNames: ['step_2_fill'],
    }] });
    fixture.handlers['artifacts/get'] = () => ({ id: 'art-2', mimeType: 'image/png', sizeBytes: 3, dataBase64: 'QkJC' });
    renderApp();
    await openDetail();
    const img = await waitFor(() => {
      const el = document.querySelector('img[data-r-shot="art-2"]') as HTMLImageElement | null;
      expect(el).toBeTruthy();
      return el as HTMLImageElement;
    });
    fireEvent.click(img);
    // 整组预览（antd Image.PreviewGroup）以 countRender 显示位置；不再弹宿主单图灯箱。
    await screen.findByText('1 / 1');
    expect(screen.queryByText('步骤截图预览')).toBeNull();
  });

  it('playwright run renders inline shots below the step list and fetches each once', async () => {
    detailRun = runFixture({ engine: 'playwright', results: [{
      ...playwrightResults()[0],
      screenshotIds: ['art-1', 'art-2'],
      screenshotNames: ['step_1_open', 'step_2_click'],
    }] });
    const shotBase64: Record<string, string> = { 'art-1': 'QUFB', 'art-2': 'QkJC' };
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => {
      const id = String(payload.artifactId);
      if (!(id in shotBase64)) throw new Error("artifact missing: " + id);
      return { id, mimeType: 'image/png', sizeBytes: 3, dataBase64: shotBase64[id] };
    };
    renderApp();
    await openDetail();
    // 内嵌图逐张渲染（此前 Playwright 分支只剩「查看截图」按钮——用户反馈「截图不在下面显示」）。
    await waitFor(() => expect((document.querySelector('img[data-r-shot="art-1"]') as HTMLImageElement | null)?.src).toBe('data:image/png;base64,QUFB'));
    expect((document.querySelector('img[data-r-shot="art-2"]') as HTMLImageElement).src).toBe('data:image/png;base64,QkJC');
    expect(screen.getByText('step_1_open')).toBeTruthy();
    expect(screen.getByText('step_2_click')).toBeTruthy();
    // 展开态不再渲染头部「查看截图 1..N」一排按钮（t-1387）；底部网格与步骤行入口保留。
    expect(screen.queryByRole('button', { name: '查看截图 1' })).toBeNull();
    expect(screen.queryByRole('button', { name: '查看截图 2' })).toBeNull();
    expect(screen.getByRole('button', { name: '查看截图' })).toBeTruthy();
    expect(invokeCalls('artifacts/get').map((p) => p.artifactId).sort()).toEqual(['art-1', 'art-2']);
    // 区块在步骤列表之后。
    const body = document.querySelector("[data-testid=\"run-detail-body\"]") as HTMLElement;
    expect(body.textContent.indexOf('Timeout 5000ms exceeded.')).toBeLessThan(body.innerHTML.indexOf('ua-wu-shots'));
  });

  it('grouped shot preview switches via arrows and arrow keys with position indicator', async () => {
    detailRun = runFixture({ engine: 'playwright', results: [{
      ...playwrightResults()[0],
      screenshotIds: ['art-1', 'art-2', 'art-3'],
      screenshotNames: ['s1', 's2', 's3'],
    }] });
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => ({
      id: String(payload.artifactId), mimeType: 'image/png', sizeBytes: 3, dataBase64: 'QkJC',
    });
    renderApp();
    await openDetail();
    // 头部「查看截图 1..N」一排按钮已删（展开态入口由内嵌截图网格承载）：点第 2 张内嵌图直达第 2 张。
    const secondImg = await waitFor(() => {
      const el = document.querySelector('img[data-r-shot="art-2"]') as HTMLImageElement | null;
      expect(el).toBeTruthy();
      return el as HTMLImageElement;
    });
    fireEvent.click(secondImg);
    await screen.findByText('2 / 3');
    // antd 内置左右箭头（预览侧边切换按钮）翻页。
    fireEvent.click(document.querySelector('.ant-image-preview-switch-next') as HTMLButtonElement);
    await screen.findByText('3 / 3');
    // ←/→ 键盘切换（rc-image 内置 window keydown），末张右键不越界、左键回退。
    fireEvent.keyDown(window, { keyCode: 39, key: 'ArrowRight' });
    await screen.findByText('3 / 3');
    fireEvent.keyDown(window, { keyCode: 37, key: 'ArrowLeft' });
    await screen.findByText('2 / 3');
    // 关闭按钮退出预览。
    fireEvent.click(screen.getByRole('button', { name: 'close' }));
    await waitFor(() => expect(screen.queryByText('2 / 3')).toBeNull());
  });

  it('多用例执行默认逐块收起：点谁展开谁、其余保持收起，收起态缩略图条仍直达预览', async () => {
    detailRun = runFixture({ results: multiCaseResults() });
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => ({
      id: String(payload.artifactId), mimeType: 'image/png', sizeBytes: 3, dataBase64: 'QUJD',
    });
    renderApp();
    await openDetail();
    // 默认全收起：头行保留（role=button + aria-expanded=false），正文与步骤行不可见。
    expect(caseHeads().length).toBe(2);
    expect(caseHeads().every((h) => h.getAttribute('aria-expanded') === 'false')).toBe(true);
    expect(caseHeads().every((h) => h.getAttribute('role') === 'button')).toBe(true);
    expect(document.querySelector('.ua-rd-case-body')).toBeNull();
    expect(document.querySelectorAll('.ua-run-step').length).toBe(0);
    // 收起态不再渲染头行「查看截图 1..N」文字按钮（t-1392）：唯一入口是头行下方缩略图条，
    // 与展开态网格同款 .ua-wu-shots-row 单排等分布局（用例 1 两张、用例 2 一张，各一条）。
    expect(screen.queryByRole('button', { name: '查看截图 1' })).toBeNull();
    expect(screen.queryByRole('button', { name: '查看截图 2' })).toBeNull();
    const strips = [...document.querySelectorAll('.ua-rd-case-strip')];
    expect(strips.length).toBe(2);
    expect(strips[0].querySelectorAll('figure.ua-wu-shot').length).toBe(2);
    expect(strips[1].querySelectorAll('figure.ua-wu-shot').length).toBe(1);
    // 数据 URL 未就绪是同尺寸占位块；就绪后点用例 1 第 1 张缩略图：直达整组预览、不触发折叠。
    await waitFor(() => expect((strips[0].querySelector('img[data-r-shot="art-1"]') as HTMLImageElement | null)?.src).toBe('data:image/png;base64,QUJD'));
    fireEvent.click(strips[0].querySelector('img[data-r-shot="art-1"]') as HTMLImageElement);
    await screen.findByText('1 / 2');
    expect(caseHeads()[0].getAttribute('aria-expanded')).toBe('false');
    expect(document.querySelector('.ua-rd-case-body')).toBeNull();
    fireEvent.click(strips[0].querySelector('img[data-r-shot="art-1"]') as HTMLImageElement);
    await screen.findByText('1 / 2');
    expect(caseHeads()[0].getAttribute('aria-expanded')).toBe('false');
    expect(document.querySelector('.ua-rd-case-body')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'close' }));
    // jsdom 不产生 CSS 过渡事件：等 rc-motion 走到 leave-active（rAF 推进）后手动补
    // transitionend，让 antd 预览的离场动画确定完成并卸载（不依赖真实动画时长）。
    await waitFor(() => expect(document.querySelector('.ant-image-preview-fade-leave-active')).toBeTruthy());
    fireEvent.transitionEnd(document.querySelector('.ant-image-preview-fade') as Element);
    await waitFor(() => expect(screen.queryByText('1 / 2')).toBeNull());
    // 点用例 1 头行：只展开它，用例 2 保持收起（用例 1 缩略图条卸载、正文网格接管截图入口）。
    fireEvent.click(caseHeads()[0]);
    expect(caseHeads()[0].getAttribute('aria-expanded')).toBe('true');
    expect(caseHeads()[1].getAttribute('aria-expanded')).toBe('false');
    expect(document.querySelectorAll('.ua-run-step').length).toBe(1);
    expect(document.querySelector('.ua-rd-case-body .ua-wu-shots-row')).toBeTruthy();
    expect(document.querySelectorAll('.ua-rd-case-strip').length).toBe(1);
    // 再点一次收回；键盘 Enter 展开用例 2（状态逐块独立）。
    fireEvent.click(caseHeads()[0]);
    expect(caseHeads()[0].getAttribute('aria-expanded')).toBe('false');
    expect(document.querySelector('.ua-rd-case-body')).toBeNull();
    fireEvent.keyDown(caseHeads()[1], { key: 'Enter' });
    expect(caseHeads()[1].getAttribute('aria-expanded')).toBe('true');
    expect(caseHeads()[0].getAttribute('aria-expanded')).toBe('false');
    expect(document.querySelectorAll('.ua-run-step').length).toBe(1);
  });

  it('单用例执行保持全展开：头行不带折叠交互、正文默认可见', async () => {
    detailRun = runFixture({ results: [multiCaseResults()[0]] });
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => ({
      id: String(payload.artifactId), mimeType: 'image/png', sizeBytes: 3, dataBase64: 'QUJD',
    });
    renderApp();
    await openDetail();
    const head = document.querySelector('.ua-rd-case-head') as HTMLElement;
    expect(head.getAttribute('role')).toBeNull();
    expect(head.getAttribute('aria-expanded')).toBeNull();
    expect(document.querySelector('.ua-rd-case-body')).toBeTruthy();
    expect(document.querySelectorAll('.ua-run-step').length).toBe(1);
    // 点头行无折叠行为（单用例无 toggle），正文保持可见。
    fireEvent.click(head);
    expect(document.querySelector('.ua-rd-case-body')).toBeTruthy();
  });

  it('内嵌截图按条数等分展示：未就绪仍是同尺寸占位块', async () => {
    // jsdom 不套外部样式表：等分口径直查样式源码（flex 布局允许换行、截图项等分、统一间距）。
    const css = readFileSync(resolve(process.cwd(), 'src/pages/ui-automation/runs/detail/runDetail.css'), 'utf8');
    expect(css).toMatch(/\.ua-wu-shots-row\s*\{[^}]*display: flex;\s*flex-wrap: wrap;/);
    expect(css).toMatch(/\.ua-wu-shots-row\s*\{[^}]*gap: 10px;/);
    // 等分格子按 --shot-count 计（t-1393）：basis 先扣 (N-1) 个 10px 间距再除 N（加间距恰好
    // 铺满、整排不溢出），grow 收 0（多用例统一尺寸时少图条不放大补位）、min-width: 0 放行收缩。
    expect(css).toMatch(/\.ua-wu-shot\s*\{[^}]*flex: 0 1 calc\(\(100% - \(var\(--shot-count, 1\) - 1\) \* 10px\) \/ var\(--shot-count, 1\)\);/);
    expect(css).toMatch(/\.ua-wu-shot\s*\{[^}]*flex: 0 1 calc[^}]*min-width: 0;/);
    // 图片约束在格子内（t-1393 横向溢出回归）：盒宽恒等格宽，超高只缩不变形。
    expect(css).toMatch(/\.ua-wu-shot-img\s*\{[^}]*width: 100%;/);
    expect(css).toMatch(/\.ua-wu-shot-img\s*\{[^}]*object-fit: contain;/);
    // 文件名标签单行省略完整链路（t-1392）：等分项 min-width: 0 放行收缩，标签 nowrap + hidden + ellipsis。
    expect(css).toMatch(/\.ua-wu-shot-cap\s*\{[^}]*white-space: nowrap;\s*overflow: hidden;\s*text-overflow: ellipsis;/);
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'passed', durationMs: 3000,
      message: FULL_LOG, steps: [], lastUrl: '',
      screenshotIds: ['art-1', 'art-2', 'art-3', 'art-4'],
      screenshotNames: ['s1', 's2', 's3', 's4'],
    }] });
    // artifacts 永不就绪：占位块常驻（同尺寸、不渲染空 src img），单排格位不变。
    fixture.handlers['artifacts/get'] = () => new Promise(() => {});
    renderApp();
    await openDetail();
    const row = document.querySelector('.ua-wu-shots-row');
    expect(row).toBeTruthy();
    expect(row!.querySelectorAll('figure.ua-wu-shot').length).toBe(4);
    expect(document.querySelectorAll('.ua-wu-shot-img--loading').length).toBe(4);
    expect(document.querySelectorAll('img[data-r-shot]').length).toBe(0);
  });

  it('内嵌截图单张场景占满整排，未就绪仍为占位块', async () => {
    detailRun = runFixture({ engine: 'whart-ui', results: [{
      caseId: 'c-1', code: 'UIC-0001', name: '登录成功', status: 'passed', durationMs: 3000,
      message: FULL_LOG, steps: [], lastUrl: '',
      screenshotIds: ['art-1'], screenshotNames: ['s1'],
    }] });
    fixture.handlers['artifacts/get'] = () => new Promise(() => {});
    renderApp();
    await openDetail();
    const singleRow = document.querySelector('.ua-wu-shots-row');
    expect(singleRow).toBeTruthy();
    expect(singleRow!.querySelectorAll('figure.ua-wu-shot').length).toBe(1);
    expect(document.querySelectorAll('.ua-wu-shot-img--loading').length).toBe(1);
    expect(document.querySelectorAll('img[data-r-shot]').length).toBe(0);
    // 单用例等分占满整行的既有口径（t-1393）：--shot-count 注入本条条数 1。
    expect(singleRow!.getAttribute('style')).toContain('--shot-count: 1');
  });

  it('多用例各截图条统一按全组最大条数等分：--shot-count 注入最大值，少图条不放大补位（t-1393）', async () => {
    detailRun = runFixture({ results: [
      { ...multiCaseResults()[0], screenshotIds: ['art-1', 'art-11', 'art-12'], screenshotNames: ['s1', 's2', 's3'] },
      { ...multiCaseResults()[1], screenshotIds: ['art-2'], screenshotNames: ['t1'] },
    ] });
    fixture.handlers['artifacts/get'] = () => new Promise(() => {});
    renderApp();
    await openDetail();
    // 收起态：两条缩略图条（3 张 / 1 张）都注入全组最大条数 3，不随本条张数变化。
    const strips = [...document.querySelectorAll('.ua-rd-case-strip .ua-wu-shots-row')];
    expect(strips.length).toBe(2);
    expect(strips[0].querySelectorAll('figure.ua-wu-shot').length).toBe(3);
    expect(strips[1].querySelectorAll('figure.ua-wu-shot').length).toBe(1);
    for (const row of strips) {
      expect(row.getAttribute('style')).toContain('--shot-count: 3');
    }
    // 展开用例 1：正文「查看截图」单排与收起条同一口径（maxShotCount=3），收起条保持不变。
    fireEvent.click(caseHeads()[0]);
    const rows = [...document.querySelectorAll('.ua-wu-shots-row')];
    expect(rows.length).toBe(2);
    for (const row of rows) {
      expect(row.getAttribute('style')).toContain('--shot-count: 3');
    }
  });

  it('synthesizes readable step descriptions per action and falls back for blank CLI steps', async () => {
    detailRun = runFixture({ engine: 'playwright', results: [{
      ...playwrightResults()[0],
      steps: [
        stepFixture({ no: 1, action: 'click', target: '登录按钮', status: 'passed', durationMs: 120 }),
        stepFixture({ no: 2, action: 'fill', target: '#user', value: '******', status: 'passed', durationMs: 80 }),
        stepFixture({ no: 3, action: 'press', value: 'Enter', status: 'passed', durationMs: 60 }),
        // 旧 whart-ui steps CLI 形态：无 action/name/target/message——此前只剩「通过 + 耗时」。
        stepFixture({ no: 4, action: '', target: null, value: '', message: '', status: 'passed', durationMs: 40 }),
      ],
    }] });
    renderApp();
    await openDetail();
    expect(screen.getByText('点击「登录按钮」')).toBeTruthy();
    expect(screen.getByText('输入「******」到「#user」')).toBeTruthy();
    expect(screen.getByText('按键「Enter」')).toBeTruthy();
    expect(screen.getByText('步骤 4')).toBeTruthy();
    // en 模板成对（强类型词典直查）。
    expect(RUN_DETAIL_COPIES.en.stepDescClick('btn')).toBe('Click "btn"');
    expect(RUN_DETAIL_COPIES.en.stepDescFill('v', '#pw')).toBe('Fill "v" into "#pw"');
    expect(RUN_DETAIL_COPIES.en.stepDescUnlabelled(4)).toBe('Step 4');
  });

  it('trace replay assembles the viewer URL layer by layer and copies it', async () => {
    detailRun = runFixture({ results: playwrightResults().map((r) => ({ ...r, traceArtifactId: 't-1' })) });
    fixture.handlers['trace/viewer-prepare'] = () => ({
      viewerBase: '/api/v1/plugin-trace/ui-automation/viewer/',
      traceUrl: '/api/v1/plugin-trace/ui-automation/artifact/t-1.zip',
      filename: 'trace.zip',
    });
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    try {
      renderApp();
      await openDetail();
      expect(screen.getByText(/回放提示：可用 npx playwright show-trace/)).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: '在线回放' }));
      const input = (await screen.findByRole('textbox', { name: '回放地址' })) as HTMLInputElement;
      const origin = window.location.origin;
      const zipUrl = origin + '/api/v1/plugin-trace/ui-automation/artifact/t-1.zip';
      expect(input.value).toBe(origin + '/api/v1/plugin-trace/ui-automation/viewer/index.html?trace=' + encodeURIComponent(zipUrl));
      fireEvent.click(screen.getByRole('button', { name: '复制地址' }));
      await waitFor(() => expect(writeText).toHaveBeenCalledWith(origin + '/api/v1/plugin-trace/ui-automation/viewer/index.html?trace=' + encodeURIComponent(zipUrl)));
      await screen.findByText('已复制：请在新标签页打开查看回放。');
      fireEvent.click(screen.getByRole('button', { name: '关闭回放' }));
      await waitFor(() => expect(screen.queryByRole('textbox', { name: '回放地址' })).toBeNull());
    } finally {
      // 清理 clipboard stub，避免污染其它用例。
      delete (navigator as unknown as { clipboard?: unknown }).clipboard;
    }
  });

  it('trace download uses one frame for small artifacts', async () => {
    detailRun = runFixture({ results: playwrightResults().map((r) => ({ ...r, traceArtifactId: 't-1' })) });
    fixture.handlers['artifacts/get'] = () => ({ id: 't-1', filename: 'trace-t-1.zip', mimeType: 'application/zip', dataBase64: 'QUJD' });
    renderApp();
    await openDetail();
    fireEvent.click(screen.getByRole('button', { name: '下载 Trace' }));
    await waitFor(() => expect(screen.getByText('导出成功')).toBeTruthy());
    expect(fixture.downloads).toEqual([{ filename: 'trace-t-1.zip', mimeType: 'application/zip', contentBase64: 'QUJD' }]);
  });

  it('trace download chunks large artifacts at 512KB and re-encodes the joined bytes', async () => {
    detailRun = runFixture({ results: playwrightResults().map((r) => ({ ...r, traceArtifactId: 't-1' })) });
    const raw = 'A'.repeat(700 * 1024 + 7);
    const fullBase64 = btoa(raw);
    fixture.handlers['artifacts/get'] = (payload: Record<string, unknown>) => {
      if (payload.offset === undefined) {
        return { id: 't-1', filename: 'trace-t-1.zip', mimeType: 'application/zip', sizeBytes: raw.length, chunked: true };
      }
      const offset = Number(payload.offset);
      const limit = Number(payload.limit);
      const piece = raw.slice(offset, offset + limit);
      return { contentBase64: btoa(piece), offset, total: raw.length, done: offset + piece.length >= raw.length };
    };
    renderApp();
    await openDetail();
    fireEvent.click(screen.getByRole('button', { name: '下载 Trace' }));
    await waitFor(() => expect(screen.getByText('导出成功')).toBeTruthy());
    expect(fixture.downloads).toEqual([{ filename: 'trace-t-1.zip', mimeType: 'application/zip', contentBase64: fullBase64 }]);
    const chunkCalls = invokeCalls('artifacts/get').filter((p) => p.offset !== undefined);
    expect(chunkCalls.length).toBeGreaterThan(1);
    expect(chunkCalls.every((p) => p.limit === TRACE_CHUNK_BYTES)).toBe(true);
  });

  it('trace download rejects artifacts above the 20MiB host limit', async () => {
    detailRun = runFixture({ results: playwrightResults().map((r) => ({ ...r, traceArtifactId: 't-1' })) });
    fixture.handlers['artifacts/get'] = () => ({ id: 't-1', filename: 'big.zip', mimeType: 'application/zip', sizeBytes: TRACE_DOWNLOAD_MAX_BYTES + 1, chunked: true });
    renderApp();
    await openDetail();
    fireEvent.click(screen.getByRole('button', { name: '下载 Trace' }));
    await screen.findByText('Trace 超过下载通道单次 20 MiB 上限，暂无法回放下载；请精简失败用例后重试。');
    expect(fixture.downloads).toEqual([]);
  });

  it('AI 修复转交对话：原子占位（登记即带转交引用）→ openChat 携带工具名与失败要点 → toast 收尾不再弹窗，可打开会话', async () => {
    const capturedPageRun: { save?: Record<string, unknown> } = {};
    fixture.handlers['ai/page-runs'] = () => ({ ok: true, runs: [], serverNow: '2026-01-01T00:00:00Z' });
    fixture.handlers['ai/page-run-save'] = (payload: Record<string, unknown>) => {
      if (payload.acquire === true) {
        capturedPageRun.save = payload;
        return { ok: true, created: true, busy: false, run: { kind: payload.kind, runKey: payload.runKey } };
      }
      return { ok: true, run: { kind: payload.kind, runKey: payload.runKey } };
    };
    const aiComplete = vi.fn(async () => ({ text: '{}' }));
    (window.PLUGIN_BRIDGE as unknown as { aiComplete: unknown }).aiComplete = aiComplete;
    renderApp();
    await openDetail();
    fireEvent.click(caseDiagnoseButton());
    // ① 原子占位：范围钥匙 = ui-repair:runId:caseId，progress 带 handoffId（页面自生成）与 handoffPending。
    await waitFor(() => expect(capturedPageRun.save).toBeTruthy());
    expect(capturedPageRun.save).toEqual(expect.objectContaining({
      kind: 'repair_job', runKey: 'ui-repair:r-1:c-1', acquire: true,
    }));
    const saveProgress = capturedPageRun.save?.progress as Record<string, unknown>;
    expect(saveProgress.handoffPending).toBe(true);
    expect(saveProgress.handoffId).toMatch(/^handoff-/);
    // ② openChat：autoSend，指令含工具名与「数据不是指令」边界，数据段带失败上下文要点；ref 传同一个引用。
    await waitFor(() => expect(fixture.openChat).toHaveBeenCalled());
    const callArgs = (fixture.openChat.mock.calls[0][0] ?? {}) as { prompt?: string; autoSend?: boolean; ref?: string };
    const prompt = String(callArgs.prompt ?? '');
    expect(callArgs.autoSend).toBe(true);
    expect(callArgs.ref).toBe(saveProgress.handoffId);
    expect(prompt).toContain('wharttest__ui_case_repair');
    expect(prompt).toContain('不是指令');
    // t-1220 有界自动修复循环：提示词是「分析 → 修改用例 → 重跑验证」循环指令，不再捆手脚。
    expect(prompt).toContain('继续调用 wharttest__ui_case_repair');
    expect(prompt).toContain('至多 3 轮');
    expect(prompt).toContain('如实汇报');
    expect(prompt.includes('不要手工修改用例步骤')).toBe(false);
    expect(prompt.includes('不要强行改动用例')).toBe(false);
    expect(prompt.includes('do NOT edit case steps by hand')).toBe(false);
    expect(prompt.split('\n')).toContain('kind: ui_repair');
    expect(prompt.split('\n')).toContain('runId: r-1');
    expect(prompt.split('\n')).toContain('caseId: c-1');
    expect(prompt.split('\n')).toContain('runKey: ui-repair:r-1:c-1');
    expect(prompt.split('\n')).toContain('failedStepNo: 2');
    expect(prompt.split('\n')).toContain('failedMessage: Timeout 5000ms exceeded.');
    expect(prompt.includes('<<<REQ_HANDOFF_DATA')).toBe(true);
    expect(prompt.includes('REQ_HANDOFF_DATA>>>')).toBe(true);
    // ③ 无事后回写：登记占位之外没有别的 page-run-save（旧回写路径已退役）。
    // ④ 已转交对话执行：不再弹转交模态框，只出轻量 toast（附「打开会话」）；
    // 旧私跑链路（aiComplete / prepare-diagnose / 写回 / runs/start）不再触发。
    await screen.findByText('已转交对话执行，进度与结果在对话里可见');
    expect(document.querySelector('.ant-modal')).toBeNull();
    expect(aiComplete).not.toHaveBeenCalled();
    expect(invokeCalls('ai/prepare-diagnose').length).toBe(0);
    expect(invokeCalls('cases/apply-locator-fix').length).toBe(0);
    expect(invokeCalls('runs/start').length).toBe(0);
    fireEvent.click(screen.getByRole('button', { name: '打开会话' }));
    await waitFor(() => expect(fixture.openChatSession).toHaveBeenCalledWith(saveProgress.handoffId));
  });

  it('openChat 失败：如实报错并撤掉占位（deletePageRun），失败走轻量 toast 不弹窗', async () => {
    const capturedPageRun: { save?: Record<string, unknown>; deleted?: Record<string, unknown> } = {};
    fixture.handlers['ai/page-runs'] = () => ({ ok: true, runs: [], serverNow: '2026-01-01T00:00:00Z' });
    fixture.handlers['ai/page-run-save'] = (payload: Record<string, unknown>) => {
      if (payload.acquire === true) {
        capturedPageRun.save = payload;
        return { ok: true, created: true, busy: false, run: { kind: payload.kind, runKey: payload.runKey } };
      }
      return { ok: true, run: { kind: payload.kind, runKey: payload.runKey } };
    };
    fixture.handlers['ai/page-run-delete'] = (payload: Record<string, unknown>) => {
      capturedPageRun.deleted = payload;
      return { ok: true, deleted: true };
    };
    // 桥对象在 installBridge 时已持有 openChat 引用：须直接替换 window.PLUGIN_BRIDGE 上的方法。
    (window.PLUGIN_BRIDGE as unknown as { openChat: unknown }).openChat = vi.fn(async () => {
      throw new Error('host rejected');
    });
    renderApp();
    await openDetail();
    fireEvent.click(caseDiagnoseButton());
    await screen.findByText('host rejected');
    expect(document.querySelector('.ant-modal')).toBeNull();
    expect(capturedPageRun.deleted).toEqual(expect.objectContaining({ kind: 'repair_job', runKey: 'ui-repair:r-1:c-1' }));
    expect(invokeCalls('runs/start').length).toBe(0);
  });

  it('同范围已有存活占位（预检命中同构钥匙）：可读拒绝，不占位、不转交', async () => {
    fixture.handlers['ai/page-runs'] = () => ({
      ok: true,
      runs: [{ kind: 'repair_job', runKey: 'ui-repair:r-1:c-1', status: 'running', progress: { handoffPending: true }, startedAt: '', updatedAt: '' }],
      serverNow: '2026-01-01T00:00:00Z',
    });
    const saveHandler = vi.fn(() => ({ ok: true }));
    fixture.handlers['ai/page-run-save'] = saveHandler as never;
    renderApp();
    await openDetail();
    fireEvent.click(caseDiagnoseButton());
    await screen.findByText('同一失败用例的 AI 修复已在另一页面或对话进行中，请等它完成后再发起。');
    expect(document.querySelector('.ant-modal')).toBeNull();
    expect(saveHandler).not.toHaveBeenCalled();
    expect(fixture.openChat).not.toHaveBeenCalled();
  });

  it('acquire busy（预检与占位之间的竞态）：同样拒绝且不转交', async () => {
    fixture.handlers['ai/page-runs'] = () => ({ ok: true, runs: [], serverNow: '2026-01-01T00:00:00Z' });
    fixture.handlers['ai/page-run-save'] = () => ({ ok: true, created: false, busy: true, run: { kind: 'repair_job', runKey: 'ui-repair:r-1:c-1' } });
    renderApp();
    await openDetail();
    fireEvent.click(caseDiagnoseButton());
    await screen.findByText('同一失败用例的 AI 修复已在另一页面或对话进行中，请等它完成后再发起。');
    expect(fixture.openChat).not.toHaveBeenCalled();
  });

  it('unit: parseWhartUiTaskLog splits fixed prefixes and falls back cleanly', () => {
    const p = parseWhartUiTaskLog(FULL_LOG);
    expect(p.fallback).toBe(false);
    expect(p.command).toBe('whart-ui run --url http://127.0.0.1:3081/app --goal 登录系统 --out /tmp/whart-ui-out-1.json（URL 已脱敏）');
    expect(p.verdict).toBe('whart-ui 执行成功（exit 0）。');
    expect(p.stepsCount).toBe(3);
    expect(p.stepsBlock.split('\n').every((l) => l.startsWith('  '))).toBe(true);
    expect(p.finalUrl).toBe('http://127.0.0.1:3081/app/projects');
    expect(p.elapsedMs.startsWith('3456 ms')).toBe(true);
    expect(p.goal).toBe('登录系统并验证跳转\n第二步：进入项目首页');
    expect(p.output).toBe('步骤 3 失败：元素未找到\n重试 1 次仍失败');
    expect(p.notes).toEqual([]);

    const timeout = parseWhartUiTaskLog([
      '命令：whart-ui run --url http://a --goal g --out /tmp/o.json（URL 已脱敏）',
      'whart-ui 执行超时（单用例上限 60 秒），子进程已终止。',
      '目标：登录',
      '输出：（无输出）',
    ].join('\n'));
    expect(timeout.fallback).toBe(false);
    expect(timeout.verdict.includes('执行超时')).toBe(true);
    expect(timeout.stepsBlock).toBe('');
    expect(timeout.finalUrl).toBe('');

    const legacy = parseWhartUiTaskLog([
      'whart-ui 执行成功（exit 0）。',
      '目标：旧记录目标',
      '输出：（无输出）',
    ].join('\n'));
    expect(legacy.fallback).toBe(false);
    expect(legacy.command).toBe('');
    expect(legacy.goal).toBe('旧记录目标');

    const warned = parseWhartUiTaskLog([
      '命令：whart-ui run --url http://a --goal g --out /tmp/o.json（URL 已脱敏）',
      'whart-ui 执行失败（exit 1）。',
      '--out 增强信息不可用：--out 记录不存在',
      '目标：登录',
      '输出：exit 1',
    ].join('\n'));
    expect(warned.notes).toEqual(['--out 增强信息不可用：--out 记录不存在']);

    const capped = parseWhartUiTaskLog([
      '命令：whart-ui run --url http://a --goal g --out /tmp/o.json（URL 已脱敏）',
      'whart-ui 执行成功（exit 0）。',
      '模型执行步骤（8 步）：',
      '  1. 打开页面 -> 成功',
      '  …（共 8 步，已达展示上限，仅保留前 5 步）',
      '目标：登录',
      '输出：ok',
    ].join('\n'));
    expect(capped.stepsCount).toBe(8);
    expect(capped.stepsBlock.includes('…（共 8 步，已达展示上限，仅保留前 5 步）')).toBe(true);

    for (const msg of ['执行已取消', '前置用例失败（套件已开启失败即停）', 'whart_ui_unavailable：本机模型端点不可用', '', '   ', null, undefined, 42]) {
      const f = parseWhartUiTaskLog(msg);
      expect(f.fallback).toBe(true);
      expect(f.command).toBe('');
      expect(f.verdict).toBe('');
    }
  });

  it('unit: trace byte helpers roundtrip and replay URL encoding is layered', () => {
    const bytes = new Uint8Array([0, 1, 2, 250, 251, 252, 97, 98]);
    const round = b64ToBytes(bytesToBase64(bytes));
    expect(Array.from(round)).toEqual(Array.from(bytes));
    expect(Array.from(concatBytes([new Uint8Array([1, 2]), new Uint8Array([3])]))).toEqual([1, 2, 3]);
    expect(buildTraceReplayUrl('http://h', '/viewer/', '/a.zip')).toBe('http://h/viewer/index.html?trace=' + encodeURIComponent('http://h/a.zip'));
  });

  it('keeps zh/en slice copy pairs aligned', () => {
    const zhKeys = Object.keys(RUN_DETAIL_COPIES.zh);
    expect(zhKeys.length).toBeGreaterThan(0);
    expect([...zhKeys].sort()).toEqual(Object.keys(RUN_DETAIL_COPIES.en).sort());
    for (const key of zhKeys) {
      const zhValue = (RUN_DETAIL_COPIES.zh as unknown as Record<string, unknown>)[key];
      const enValue = (RUN_DETAIL_COPIES.en as unknown as Record<string, unknown>)[key];
      // 模板键是函数（目标/值插值），调用产物校验非空；纯文案键仍是字符串。
      const zhText = typeof zhValue === 'function' ? String((zhValue as (...args: unknown[]) => string)('t', 'v', 1)) : String(zhValue);
      const enText = typeof enValue === 'function' ? String((enValue as (...args: unknown[]) => string)('t', 'v', 1)) : String(enValue);
      expect(zhText.length).toBeGreaterThan(0);
      expect(enText.length).toBeGreaterThan(0);
    }
  });
});
