/**
 * AI 生成弹窗的行为钉子，迁移自两个驱动原生 `ui/ai.js` 的 node 桩桥套件：
 *
 * - tests/test_api_testing_ai_discard_whtest1342_1343.py（WHTEST-1342 / WHTEST-1343）：
 *   结果页展示过的「全成功且已保存」任务在弹窗关闭或范围切换时静默丢弃 —— 请求按视图捕获的
 *   任务版本走、换项目够不着就不发、失败不留标记、在途集合落定即清，重开时先等在途的丢弃
 *   再取任务；不是全成功的任务（部分失败 / 保存失败 / 结果被裁）关闭与切换都不丢；
 *   已取消的任务不进结果页——轮询或重开一观察到就丢弃并回选择步（取消即终局）。
 * - tests/test_api_testing_ai_tools.py 的结果页渲染桩（WHTEST-1472 等）：汇总、拒绝清单、
 *   模型说明按纯文本显示、以及「重试收尾」只在还有批次可重跑时出现。
 * - WHTEST-2297 起的「开始生成」走系统执行：页面直接创建服务端任务（ai/job-create，
 *   driver=server），不经宿主主对话框转交（不产生额外用户会话、不触发 SOP 前置核查）；
 *   执行环境 id 随任务落库；重开弹窗收养在途任务的监视行为照旧（restoreJob 相关用例见上方
 *   丢弃 / 取消块）。
 * - 任务发起即离场（统一其他插件口径）：建任务成功立刻关掉弹窗并转入后台收尾观察，首个系统
 *   会话一出现就把过程交给宿主的 AI 对话面板（host.openChatSession，弹出并聚焦）；面板打不开
 *   时经 onHandoffFailed 请宿主把监视弹窗带回来（见下方 handoff 块）。
 *
 * 服务端用桩模拟：任务按「项目 / 版本」各存一条，ai/job-discard 可拒绝或挂起。
 */
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { App as AntdApp } from 'antd';
import { resetInteropSession } from '../../../api';
import { HostProvider } from '../../../hooks/useHost';
import { EnvsProvider } from '../../../hooks/useEnvs';
import { AiDialog } from './AiDialog';

type Job = Record<string, unknown>;

/** 全成功且已保存的任务：结果页展示过即可丢弃。 */
function doneJob(id: string, over: Job = {}): Job {
  return {
    id,
    status: 'done',
    applied: true,
    appliedCount: 3,
    applyError: '',
    truncated: false,
    createdAt: '2026-12-11T00:00:00.000Z',
    items: [],
    rejected: [],
    warnings: [],
    progress: { batchCount: 2, doneBatches: 2, failedBatches: 0, scenarioCount: 2, testItemCount: 3, rejectedCount: 0 },
    ...over,
  };
}

interface Server {
  jobs: Record<string, Job>;
  discardMode: 'ok' | 'reject' | 'hold';
  release: null | (() => void);
}

/** 目录默认收起（WHTEST-2383）：按目录名找行内切换箭头，展开后叶子行才可见。 */
function switcherOf(label: string): HTMLElement {
  const node = screen.getByText(label).closest('.ant-tree-treenode') as HTMLElement;
  const sw = node.querySelector('.ant-tree-switcher') as HTMLElement;
  expect(sw, `${label} 行应有展开箭头`).toBeTruthy();
  return sw;
}

function expandDir(label: string): void {
  fireEvent.click(switcherOf(label));
}

const BASE_CTX = {
  surface: 'page',
  mode: 'light',
  language: 'zh',
  canWrite: true,
  project: { id: 'p1', name: '项目一' },
  versions: [{ id: 'A', name: 'A', status: 'in_progress' }],
  version: { id: 'A', name: 'A' },
  versionScope: 'all',
};

/** A host context pointing at another version: both the version object and the flat id move. */
function ctxAt(versionId: string): Record<string, unknown> {
  return { ...BASE_CTX, version: { id: versionId, name: versionId }, versionId, versionName: versionId };
}

function ctxAtProject(projectId: string, versionId: string): Record<string, unknown> {
  return {
    ...ctxAt(versionId),
    project: { id: projectId, name: projectId === 'p1' ? '项目一' : '项目二' },
  };
}

let server: Server = { jobs: {}, discardMode: 'ok', release: null };
let calls: { action: string; payload: Record<string, unknown> }[] = [];
let currentCtx: Record<string, unknown> = { ...BASE_CTX };
/** apis/list 桩：默认空库，树选择用例按需注入接口与目录注册表。 */
let apisList: { items: unknown[]; modules?: string[]; total?: number } = { items: [], total: 0 };
/** host.project.environments 桩：执行环境选择用例按需注入项目环境选项。 */
let envOptions: Record<string, unknown>[] = [];
const ctxListeners: Array<(ctx: Record<string, unknown>) => void> = [];

const bridge = {
  startHandshake: vi.fn(),
  rpc: vi.fn((method: string) => {
    if (method === 'host.context') return Promise.resolve(currentCtx);
    if (method === 'host.project.environments') return Promise.resolve({ items: envOptions });
    return Promise.resolve({});
  }),
  invoke: vi.fn(async (action: string, method: 'GET' | 'POST', payload: Record<string, unknown> = {}) => {
    calls.push({ action, payload });
    const version = String(payload.projectVersionId ?? '');
    const project = String((currentCtx.project as { id?: string } | undefined)?.id ?? '');
    const key = `${project}/${version}`;
    if (action === 'tests/linked-case-ids') return Promise.resolve({ ids: [] });
    if (action === 'apis/list') return Promise.resolve(apisList);
    if (action === 'ai/job-create') {
      const job = {
        id: 'job-new',
        status: 'running',
        applied: false,
        applyError: '',
        createdAt: new Date().toISOString(),
        progress: { batchCount: 1, doneBatches: 0, failedBatches: 0 },
      };
      server.jobs[key] = job;
      return Promise.resolve({ ok: true, job: JSON.parse(JSON.stringify(job)) });
    }
    if (action === 'ai/job-get') {
      const job = server.jobs[key];
      return Promise.resolve({ job: job ? JSON.parse(JSON.stringify(job)) : null });
    }
    if (action === 'ai/job-cancel') {
      // 取消即终局：桩按服务端真实行为把任务落成 cancelled + applied。
      const job = server.jobs[key];
      if (job && job.id === payload.jobId) {
        const next = { ...job, status: 'cancelled', applied: true, applyError: '' };
        server.jobs[key] = next;
        return Promise.resolve({ job: JSON.parse(JSON.stringify(next)) });
      }
      return Promise.reject(Object.assign(new Error('job not found'), { code: 'job_not_found' }));
    }
    if (action === 'ai/job-discard') {
      if (server.discardMode === 'reject') {
        return Promise.reject(Object.assign(new Error('RPC timeout: plugin.invoke'), { code: 'timeout' }));
      }
      if (server.discardMode === 'hold') {
        // The held request lands after release and deletes the row, like the stub server did.
        const result = await new Promise<{ ok: boolean }>((resolve) => {
          server.release = () => resolve({ ok: true });
        });
        if (server.jobs[key] && server.jobs[key].id === payload.jobId) delete server.jobs[key];
        return result;
      }
      if (server.jobs[key] && server.jobs[key].id === payload.jobId) delete server.jobs[key];
      return Promise.resolve({ ok: true });
    }
    return Promise.reject(new Error(`unexpected action ${action}`));
  }),
  download: vi.fn(),
  listAvailable: vi.fn(() => Promise.resolve([])),
  pluginCall: vi.fn(() => Promise.resolve({})),
  onTheme: vi.fn(() => () => undefined),
  onContextChanged: vi.fn((cb: (ctx: Record<string, unknown>) => void) => {
    ctxListeners.push(cb);
    return () => undefined;
  }),
  onSlot: vi.fn(() => () => undefined),
  getContext: vi.fn(() => null),
  utf8ToBase64: vi.fn(),
};

window.PLUGIN_BRIDGE = bridge as unknown as typeof window.PLUGIN_BRIDGE;

/** 换版本 / 换项目：宿主上下文经 onContextChanged 推给 HostProvider（AiDialog 据此自关弹窗）。 */
async function pushContext(next: Record<string, unknown>): Promise<void> {
  currentCtx = next;
  await act(async () => {
    for (const cb of ctxListeners) cb(next);
    await Promise.resolve();
  });
}

const harness: { setOpen: (open: boolean) => void; isOpen: boolean } = {
  setOpen: () => undefined,
  isOpen: false,
};

function Harness({
  initialOpen = true,
  mode = 'cases',
  onDone,
}: {
  initialOpen?: boolean;
  mode?: 'apis' | 'cases';
  onDone?: () => void;
}) {
  const [open, setOpen] = useState(initialOpen);
  harness.setOpen = setOpen;
  harness.isOpen = open;
  return (
    <HostProvider>
      <EnvsProvider>
        <AntdApp>
          <AiDialog
            open={open}
            mode={mode}
            onClose={() => setOpen(false)}
            onDone={onDone}
            onHandoffFailed={() => setOpen(true)}
          />
        </AntdApp>
      </EnvsProvider>
    </HostProvider>
  );
}

const flush = async (times = 2) => {
  for (let i = 0; i < times; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
};

const discards = () => calls
  .filter((call) => call.action === 'ai/job-discard')
  .map((call) => `${call.payload.jobId}@${call.payload.projectVersionId}`);

const jobGets = () => calls.filter((call) => call.action === 'ai/job-get').length;

const openDialog = async () => {
  act(() => {
    harness.setOpen(true);
  });
  await screen.findByText('生成完毕');
};

const closeDialog = async () => {
  act(() => {
    harness.setOpen(false);
  });
  await flush();
};

beforeEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetInteropSession();
  server = { jobs: {}, discardMode: 'ok', release: null };
  calls = [];
  currentCtx = { ...BASE_CTX };
  apisList = { items: [], total: 0 };
  envOptions = [];
  ctxListeners.length = 0;
  // 默认宿主没有 host.openChatSession（老宿主）：弹窗留在监视步；handoff 用例按需注入。
  delete (bridge as Record<string, unknown>).openChatSession;
  harness.isOpen = false;
});

describe('closing discards the fully successful result (WHTEST-1342)', () => {
  it('a manual close silently discards the shown job with its own version id', async () => {
    server.jobs['p1/A'] = doneJob('job-A');
    render(<Harness />);
    await screen.findByText('生成完毕');
    await closeDialog();
    expect(discards()).toEqual(['job-A@A']);
    expect(server.jobs['p1/A']).toBeUndefined();
    // The settled request leaves the in-flight set: the next open reads the job again at once.
    const getsBefore = jobGets();
    act(() => {
      harness.setOpen(true);
    });
    await flush();
    expect(jobGets()).toBeGreaterThan(getsBefore);
    // The discarded result is not replayed: the next open starts over at the select step.
    await screen.findByText('开始生成');
    expect(screen.queryByText('生成完毕')).toBeNull();
  });

  it('a version switch consumes the shown job once, with the job version', async () => {
    server.jobs['p1/A'] = doneJob('job-A');
    render(<Harness />);
    await screen.findByText('生成完毕');
    // The scope switch closes the dialog while the view still holds version A.
    await pushContext(ctxAt('B'));
    await flush();
    expect(discards()).toEqual(['job-A@A']);
    expect(server.jobs['p1/A']).toBeUndefined();
    // Back on A the shown result is not replayed, and the late close does not discard twice.
    await pushContext(ctxAt('A'));
    act(() => {
      harness.setOpen(true);
    });
    await flush(3);
    await screen.findByText('开始生成');
    expect(discards()).toEqual(['job-A@A']);
  });

  it('a rejected discard leaves no marker, the result page returns', async () => {
    server.jobs['p1/A'] = doneJob('job-A');
    server.discardMode = 'reject';
    render(<Harness />);
    await screen.findByText('生成完毕');
    await closeDialog();
    expect(discards()).toEqual(['job-A@A']);
    expect(server.jobs['p1/A']).toBeTruthy();
    // Reopen: the job stays reachable instead of being hidden for the session, and the result
    // page offers 重新开始 — it can be discarded from there.
    act(() => {
      harness.setOpen(true);
    });
    await screen.findByText('生成完毕');
    expect(screen.getByRole('button', { name: '重新开始' })).toBeTruthy();
    // Closing again now that the bridge answers: the job goes for real.
    server.discardMode = 'ok';
    await closeDialog();
    expect(discards()).toEqual(['job-A@A', 'job-A@A']);
    expect(server.jobs['p1/A']).toBeUndefined();
    act(() => {
      harness.setOpen(true);
    });
    await screen.findByText('开始生成');
  });

  it('a project switch sends no discard the request could not reach', async () => {
    server.jobs['p1/A'] = doneJob('job-A');
    render(<Harness />);
    await screen.findByText('生成完毕');
    await pushContext(ctxAtProject('p2', 'B'));
    await flush();
    expect(discards()).toEqual([]);
    expect(server.jobs['p1/A']).toBeTruthy();
    // Back in its own project the job is still there to view and discard.
    await pushContext(ctxAt('A'));
    act(() => {
      harness.setOpen(true);
    });
    await screen.findByText('生成完毕');
  });

  it('results that are not fully successful are never discarded on close or switch', async () => {
    const cases: [string, Job][] = [
      ['partial', doneJob('job-P', { status: 'partial', progress: { batchCount: 2, doneBatches: 1, failedBatches: 1 } })],
      ['apply error', doneJob('job-E', { applied: false, applyError: 'boom' })],
      ['truncated', doneJob('job-T', { truncated: true })],
    ];
    render(<Harness />);
    for (const [name, job] of cases) {
      server.jobs['p1/A'] = job;
      await openDialog();
      await closeDialog();
      act(() => {
        harness.setOpen(true);
      });
      await screen.findByText('生成完毕');
      // A scope switch discards nothing either.
      await pushContext(ctxAt('B'));
      await flush();
      expect(discards(), name).toEqual([]);
      expect(server.jobs['p1/A'], name).toBeTruthy();
      await pushContext(ctxAt('A'));
    }
  });
});

describe('in-flight discards never pile up (WHTEST-1343)', () => {
  it('the in-flight set drains after every discard over a long session', async () => {
    render(<Harness />);
    const ROUNDS = 12;
    for (let i = 0; i < ROUNDS; i += 1) {
      server.jobs['p1/A'] = doneJob(`job-${i}`);
      // Every other discard fails: neither outcome may keep an entry.
      server.discardMode = i % 2 ? 'reject' : 'ok';
      await openDialog();
      await closeDialog();
      expect(discards()).toHaveLength(i + 1);
    }
    // The last round failed on purpose: its job is still reachable on the result page.
    expect((server.jobs['p1/A'] as Job | undefined)?.id).toBe(`job-${ROUNDS - 1}`);
    server.discardMode = 'ok';
    await openDialog();
    expect(screen.getByRole('button', { name: '重新开始' })).toBeTruthy();
    // Closing now discards it for real and the next open starts over.
    await closeDialog();
    expect(server.jobs['p1/A']).toBeUndefined();
    act(() => {
      harness.setOpen(true);
    });
    await screen.findByText('开始生成');
  });

  it('reopening while a discard is in flight waits for it', async () => {
    server.jobs['p1/A'] = doneJob('job-A');
    server.discardMode = 'hold';
    render(<Harness />);
    await screen.findByText('生成完毕');
    const getsBefore = jobGets();
    await closeDialog();
    expect(discards()).toEqual(['job-A@A']);
    // Reopen right away, before the server has deleted the row: no job-get goes out while the
    // discard is still pending.
    act(() => {
      harness.setOpen(true);
    });
    await flush();
    expect(jobGets()).toBe(getsBefore);
    expect(screen.queryByText('生成完毕')).toBeNull();
    // The discard lands: the job is fetched exactly once and the discarded result is not shown.
    server.release?.();
    server.discardMode = 'ok';
    await flush(2);
    await screen.findByText('开始生成');
    expect(jobGets()).toBe(getsBefore + 1);
    expect(server.jobs['p1/A']).toBeUndefined();
  });
});

describe('the API picker is a module tree (WHTEST-2156)', () => {
  it('renders the directory hierarchy with names only — no code, method or path', async () => {
    apisList = {
      items: [
        { id: 'a1', code: 'API-001', method: 'GET', path: '/users/login', name: '登录', module: '用户/认证' },
        { id: 'a2', code: 'API-002', method: 'POST', path: '/orders', name: '下单', module: '' },
      ],
      modules: ['用户/认证'],
      total: 2,
    };
    render(<Harness mode="apis" />);
    // 目录默认收起（WHTEST-2383）：逐级展开后叶子才可见。
    await screen.findByText('用户');
    expandDir('用户');
    await screen.findByText('认证');
    expandDir('认证');
    expandDir('无目录');
    await screen.findByText('登录');
    // 目录按层级分组：用户 → 认证；无目录接口整组排在目录后。
    expect(screen.getByText('用户')).toBeTruthy();
    expect(screen.getByText('认证')).toBeTruthy();
    expect(screen.getByText('无目录')).toBeTruthy();
    expect(screen.getByText('下单')).toBeTruthy();
    // 只展示接口名：编号 / 方法 / 路径不再出现在选择列表里。
    expect(screen.queryByText('API-001')).toBeNull();
    expect(screen.queryByText('/users/login')).toBeNull();
    expect(screen.queryByText('GET')).toBeNull();
  });

  it('clicking an API row picks it', async () => {
    apisList = {
      items: [{ id: 'a1', name: '登录', module: '用户' }],
      modules: ['用户'],
      total: 1,
    };
    render(<Harness mode="apis" />);
    await screen.findByText('用户');
    expandDir('用户');
    await screen.findByText('登录');
    fireEvent.click(screen.getByText('登录'));
    await screen.findByText('已选 1 个接口');
  });

  const dirCheckboxOf = (label: string): HTMLElement => {
    const node = screen.getByText(label).closest('.ant-tree-treenode') as HTMLElement;
    return node.querySelector('[role=checkbox]') as HTMLElement;
  };

  it('checking a directory picks the whole subtree, unchecking reverts', async () => {
    apisList = {
      items: [
        { id: 'a1', name: '登录', module: '用户' },
        { id: 'a2', name: '登出', module: '用户' },
      ],
      modules: ['用户'],
      total: 2,
    };
    render(<Harness mode="apis" />);
    await screen.findByText('用户');
    expandDir('用户');
    await screen.findByText('登录');
    fireEvent.click(dirCheckboxOf('用户'));
    await screen.findByText('已选 2 个接口');
    fireEvent.click(dirCheckboxOf('用户'));
    await screen.findByText('未选择接口');
  });

  it('a directory pick selects the whole subtree with no cap', async () => {
    apisList = {
      items: Array.from({ length: 25 }, (_, i) => ({ id: `a${i}`, name: `接口${i}`, module: '大批量' })),
      modules: ['大批量'],
      total: 25,
    };
    render(<Harness mode="apis" />);
    await screen.findByText('大批量');
    // 目录勾选级联整棵子树，子树收起时同样生效。
    fireEvent.click(dirCheckboxOf('大批量'));
    await flush();
    // 选择不限量：整目录 25 个接口全部选入，仅更新计数。
    expect(screen.getByText('已选 25 个接口')).toBeTruthy();
  });
});

describe('the result step (migrated from the ai_tools node harness)', () => {
  async function mountResult(job: Job) {
    server.jobs['p1/A'] = job;
    render(<Harness mode="apis" />);
    await screen.findByText('生成完毕');
  }

  it('shows what was saved and keeps the model notes as text', async () => {
    await mountResult(doneJob('j1', {
      appliedCount: 2,
      progress: { batchCount: 1, doneBatches: 1, failedBatches: 0, scenarioCount: 1, testItemCount: 3, reusedCount: 1, rejectedCount: 2 },
      summary: '已生成 SC-0001 <img src=x onerror=1>\n第二行',
      rejected: [
        { name: '登录成功', reason: 'duplicate_scenario' },
        { name: '缺少密码', reason: 'other' },
      ],
    }));
    expect(screen.getByText('生成 1 个场景用例、3 个接口用例')).toBeTruthy();
    expect(screen.getByText('另有 1 步复用了已有的接口用例')).toBeTruthy();
    expect(screen.getByText('2 条已存在，未重复生成')).toBeTruthy();
    expect(screen.getByText('登录成功')).toBeTruthy();
    expect(screen.getByText('已有相同的场景用例')).toBeTruthy();
    expect(screen.getByText('缺少密码')).toBeTruthy();
    expect(screen.getByText('已存在')).toBeTruthy();
    expect(screen.getByText('模型说明')).toBeTruthy();
    // The model's closing notes are data: rendered as text (line breaks kept by CSS), never
    // parsed as HTML.
    const notes = document.querySelector('.at-ai-model-notes');
    expect(notes?.textContent).toContain('<img src=x onerror=1>');
    expect(notes?.textContent).toContain('第二行');
    expect(notes?.querySelector('img')).toBeNull();
    expect(document.body.textContent).toContain('AI 对话');
    // done + applied shows no extra status line, and the buttons match the job.
    expect(document.body.textContent).not.toContain('这次没有新建场景用例或接口用例');
    expect(document.body.textContent).not.toContain('保存失败');
    expect(document.body.textContent).not.toContain('任务已取消');
    expect(screen.queryByRole('button', { name: '重试失败批次' })).toBeNull();
    expect(screen.queryByRole('button', { name: '重试收尾' })).toBeNull();
    expect(screen.getByRole('button', { name: '重新开始' })).toBeTruthy();
    cleanup();
  });

  it('says when nothing was created or failed to save (WHTEST-1472)', async () => {
    const baseProgress = { batchCount: 1, doneBatches: 1, failedBatches: 0, scenarioCount: 1, testItemCount: 1 };

    await mountResult(doneJob('j-nothing', {
      progress: { ...baseProgress, scenarioCount: 0, testItemCount: 0, reusedCount: 0, rejectedCount: 0 },
      summary: '',
      rejected: [],
    }));
    expect(screen.getByText('这次没有新建场景用例或接口用例')).toBeTruthy();
    expect(screen.queryByText(/另有/)).toBeNull();
    expect(document.querySelector('.at-ai-model-notes')).toBeNull();
    cleanup();

    await mountResult(doneJob('j-apply-error', {
      applyError: 'boom',
      progress: { ...baseProgress, doneBatches: 1 },
    }));
    expect(screen.getByText('保存失败：boom')).toBeTruthy();
    // An all-done legacy job has no batch to re-run: 「重试收尾」 is not offered, nor is
    // 「重试失败批次」.
    expect(screen.queryByRole('button', { name: '重试收尾' })).toBeNull();
    expect(screen.queryByRole('button', { name: '重试失败批次' })).toBeNull();
    cleanup();

    await mountResult(doneJob('j-rerunnable', {
      applyError: 'boom',
      progress: { ...baseProgress, doneBatches: 0, pendingBatches: 1 },
    }));
    expect(screen.getByRole('button', { name: '重试收尾' })).toBeTruthy();
    cleanup();

    await mountResult(doneJob('j-failed-only', {
      applyError: 'boom',
      progress: { ...baseProgress, doneBatches: 0, failedBatches: 1 },
    }));
    expect(screen.getByRole('button', { name: '重试失败批次' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '重试收尾' })).toBeNull();
    cleanup();
  });
});

describe('a cancelled job is terminal (no result page, back to select)', () => {
  it('reopening a cancelled job discards it and lands on the select step', async () => {
    server.jobs['p1/A'] = doneJob('job-C', { status: 'cancelled' });
    render(<Harness />);
    // 不进结果页：直接回选择步，任务已被丢弃（取消即终局，不必再点一次「重新开始」）。
    await screen.findByText('开始生成');
    expect(screen.queryByText('生成完毕')).toBeNull();
    expect(discards()).toEqual(['job-C@A']);
    expect(server.jobs['p1/A']).toBeUndefined();
  });

  it('cancelling a running job returns to the select step once the job settles', async () => {
    // jsdom 默认 document.hidden = true：轮询会走 10s 慢档，钉成可见按 2s 档走。
    Object.defineProperty(document, 'hidden', { value: false, configurable: true });
    server.jobs['p1/A'] = {
      id: 'job-R',
      status: 'running',
      applied: false,
      applyError: '',
      createdAt: new Date().toISOString(),
      progress: { batchCount: 2, doneBatches: 0, failedBatches: 0 },
    };
    render(<Harness />);
    await screen.findByText('已完成 0/2 批 · 已生成 0 条');
    fireEvent.click(screen.getByRole('button', { name: '取消生成' }));
    await flush();
    // 轮询（2s）观察到 cancelled + applied 后翻回选择步：等待期间不能持有 act 窗口——
    // 显式 act(async) 期间定时器驱动的更新会一直压到窗口关闭才渲染，waitFor 永远等不到。
    await waitFor(() => expect(screen.queryByText('开始生成')).toBeTruthy(), { timeout: 8000 });
    expect(screen.queryByText('生成完毕')).toBeNull();
    expect(discards()).toEqual(['job-R@A']);
    expect(server.jobs['p1/A']).toBeUndefined();
  }, 15000);
});

describe('开始生成 creates the server generation job directly (no chat handoff)', () => {
  // 目录默认收起（WHTEST-2383）：展开「无目录」组后接口行才可见。
  const showApiRow = async () => {
    await screen.findByText('无目录');
    expandDir('无目录');
    await screen.findByText('登录');
  };

  const pickFirstApi = async () => {
    fireEvent.click(screen.getByText('登录'));
    await screen.findByText('已选 1 个接口');
  };

  const startButton = () => screen.getByRole('button', { name: '开始生成' });

  const createdPayload = (): Record<string, unknown> => {
    const createCalls = calls.filter((call) => call.action === 'ai/job-create');
    expect(createCalls.length, 'ai/job-create 应恰好被调用一次').toBe(1);
    return createCalls[0].payload;
  };

  it('creates the job itself and closes right away (发起即离场，统一其他插件口径)', async () => {
    apisList = { items: [{ id: 'a1', code: 'API-001', name: '登录', module: '' }], total: 1 };
    render(<Harness mode="apis" />);
    await showApiRow();
    await pickFirstApi();
    fireEvent.click(startButton());
    await flush();
    const payload = createdPayload();
    expect(payload.driver).toBe('server');
    expect(payload.mode).toBe('apis');
    expect(payload.apiIds).toEqual(['a1']);
    expect(payload.projectVersionId).toBe('A');
    expect(payload.language).toBe('zh');
    // 发起即离场：建任务即关弹窗，不再展示「生成中」阶段（面板在首个系统会话出现时弹出）。
    await waitFor(() => expect(harness.isOpen).toBe(false));
    expect(screen.queryByText('取消生成')).toBeNull();
  });

  it('a rejected job-create surfaces the error and stays on the select step', async () => {
    apisList = { items: [{ id: 'a1', name: '登录', module: '' }], total: 1 };
    const impl = bridge.invoke.getMockImplementation();
    bridge.invoke.mockImplementation(async (action, method, payload = {}) => {
      if (action === 'ai/job-create') throw new Error('denied');
      return impl!(action, method, payload);
    });
    try {
      render(<Harness mode="apis" />);
      await showApiRow();
      await pickFirstApi();
      fireEvent.click(startButton());
      await screen.findAllByText('denied');
      await new Promise((resolve) => setTimeout(resolve, 100));
      const btn = Array.from(document.querySelectorAll('button')).find(
        (el) => el.textContent === '开始生成',
      ) as HTMLButtonElement | undefined;
      expect(btn, '开始生成按钮应留在选择步').toBeTruthy();
      expect(btn?.hasAttribute('disabled')).toBe(false);
    } finally {
      if (impl) bridge.invoke.mockImplementation(impl);
    }
  });
});

describe('开始生成 hands the running job to the chat drawer on its first system session', () => {
  // jsdom 默认 document.hidden = true：轮询会走 10s 慢档，钉成可见按 2s 档走。
  beforeAll(() => {
    Object.defineProperty(document, 'hidden', { value: false, configurable: true });
  });

  /** 建一个带系统会话的运行中任务并点「开始生成」；drawer 决定宿主面板是否打得开。 */
  const startWithSession = async (drawer: boolean) => {
    const openChatSession = vi.fn(
      async (_params: { sessionId: string; drawerOnly?: boolean }) => ({
        ok: drawer,
        sessionId: 'sess-1',
        drawer,
      }),
    );
    (bridge as Record<string, unknown>).openChatSession = openChatSession;
    apisList = { items: [{ id: 'a1', code: 'API-001', name: '登录', module: '' }], total: 1 };
    const impl = bridge.invoke.getMockImplementation();
    bridge.invoke.mockImplementation(async (action, method, payload = {}) => {
      const res = await impl!(action, method, payload);
      // 服务端在批次开跑后才随任务视图带上系统会话：建任务后的第一次观察就能看到。
      if (action === 'ai/job-create') {
        server.jobs['p1/A'] = {
          ...server.jobs['p1/A'],
          chatSessions: [{ batchIndex: 0, sessionId: ' sess-1 ' }, { batchIndex: 1 }],
        };
      }
      return res;
    });
    const onDone = vi.fn();
    render(<Harness mode="apis" onDone={onDone} />);
    await screen.findByText('无目录');
    expandDir('无目录');
    await screen.findByText('登录');
    fireEvent.click(screen.getByText('登录'));
    await screen.findByText('已选 1 个接口');
    fireEvent.click(screen.getByRole('button', { name: '开始生成' }));
    return { openChatSession, onDone, impl };
  };

  it('opens the drawer on the first session, closes itself and keeps settling the job in the background', async () => {
    const { openChatSession, onDone, impl } = await startWithSession(true);
    try {
      // 首个系统会话出现：宿主面板弹出并聚焦它（批次序第一条、去空白），弹窗自动关闭。
      await waitFor(() => expect(openChatSession).toHaveBeenCalledTimes(1), { timeout: 8000 });
      expect(openChatSession.mock.calls[0][0]).toEqual({
        sessionId: 'sess-1',
        drawerOnly: true,
      });
      await waitFor(() => expect(harness.isOpen).toBe(false));

      // 弹窗已关，任务在后台被盯着：全成功 → 刷新页面、丢弃任务，下次打开回到选择步。
      server.jobs['p1/A'] = doneJob('job-new');
      await waitFor(() => expect(onDone).toHaveBeenCalled(), { timeout: 8000 });
      await waitFor(() => expect(discards()).toEqual(['job-new@A']), { timeout: 8000 });
      expect(server.jobs['p1/A']).toBeUndefined();
      act(() => {
        harness.setOpen(true);
      });
      await screen.findByText('开始生成');
      expect(screen.queryByText('生成完毕')).toBeNull();
      expect(openChatSession).toHaveBeenCalledTimes(1);
    } finally {
      if (impl) bridge.invoke.mockImplementation(impl);
    }
  }, 30000);

  it('keeps a not-fully-successful job for the result page and still refreshes the page', async () => {
    const { openChatSession, onDone, impl } = await startWithSession(true);
    try {
      await waitFor(() => expect(openChatSession).toHaveBeenCalledTimes(1), { timeout: 8000 });
      await waitFor(() => expect(harness.isOpen).toBe(false));

      // 部分失败：页面照常刷新，但任务留着——重开弹窗看到的是结果页明细（可重试 / 重新开始）。
      server.jobs['p1/A'] = doneJob('job-new', {
        status: 'partial',
        progress: { batchCount: 2, doneBatches: 1, failedBatches: 1 },
      });
      await waitFor(() => expect(onDone).toHaveBeenCalled(), { timeout: 8000 });
      expect(discards()).toEqual([]);
      act(() => {
        harness.setOpen(true);
      });
      await screen.findByText('生成完毕');
      expect(server.jobs['p1/A']).toBeTruthy();
    } finally {
      if (impl) bridge.invoke.mockImplementation(impl);
    }
  }, 30000);

  it('brings the monitor dialog back when the drawer is unavailable', async () => {
    const { openChatSession, impl } = await startWithSession(false);
    try {
      // 发起即离场：弹窗先关；面板打不开（没有对话权限 / 旧宿主 / 正在完整对话页）→
      // 经 onHandoffFailed 请宿主把监视弹窗带回来——重开的弹窗收养在途任务当监视器
      //（后台观察停止，取消按钮照旧在场）。
      await waitFor(() => expect(openChatSession).toHaveBeenCalled(), { timeout: 8000 });
      await waitFor(() => expect(harness.isOpen).toBe(true), { timeout: 8000 });
      await screen.findAllByText('取消生成');
      expect(discards()).toEqual([]);
    } finally {
      if (impl) bridge.invoke.mockImplementation(impl);
    }
  }, 30000);

  it('refreshes the page as soon as a poll sees more generated rows (fallback for a missed live push)', async () => {
    // 写工具落库的即时刷新走宿主实时通道；通道没接上时，后台观察看到已落库条数变多就刷新
    // 页面——条数没变不重复刷新。（发起即离场：弹窗已关，后台观察按 2s 轮询。）
    apisList = { items: [{ id: 'a1', code: 'API-001', name: '登录', module: '' }], total: 1 };
    const onDone = vi.fn();
    render(<Harness mode="apis" onDone={onDone} />);
    await screen.findByText('无目录');
    expandDir('无目录');
    await screen.findByText('登录');
    fireEvent.click(screen.getByText('登录'));
    await screen.findByText('已选 1 个接口');
    fireEvent.click(screen.getByRole('button', { name: '开始生成' }));
    await waitFor(() => expect(harness.isOpen).toBe(false));

    // 模型写出第一条：下一次观察（2s）看到条数变化即刷新页面；条数没变不重复刷新。
    server.jobs['p1/A'] = {
      ...server.jobs['p1/A'],
      progress: { batchCount: 1, doneBatches: 0, failedBatches: 0, testItemCount: 1 },
    };
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1), { timeout: 8000 });
    await new Promise((resolve) => setTimeout(resolve, 2600));
    expect(onDone).toHaveBeenCalledTimes(1);
  }, 20000);

  it('does not strand at generating when the settle-time full view cannot be fetched', async () => {
    // 发起即离场后落定走后台观察（只读摘要，取不到整份视图也不影响收尾）；重开收养时整份
    // 视图取不到也不卡死——回到选择步仍可重新发起，绝不留在「生成中」。
    apisList = { items: [{ id: 'a1', code: 'API-001', name: '登录', module: '' }], total: 1 };
    const impl = bridge.invoke.getMockImplementation();
    bridge.invoke.mockImplementation(async (action, method, payload = {}) => {
      if (action === 'ai/job-get' && payload.summary === false) {
        return Promise.reject(Object.assign(new Error('RPC timeout: plugin.invoke'), { code: 'timeout' }));
      }
      return impl!(action, method, payload);
    });
    const onDone = vi.fn();
    render(<Harness mode="apis" onDone={onDone} />);
    await screen.findByText('无目录');
    expandDir('无目录');
    await screen.findByText('登录');
    fireEvent.click(screen.getByText('登录'));
    await screen.findByText('已选 1 个接口');
    fireEvent.click(screen.getByRole('button', { name: '开始生成' }));
    // 发起即离场：弹窗先关，任务由后台观察到落定。
    await waitFor(() => expect(harness.isOpen).toBe(false));

    server.jobs['p1/A'] = doneJob('job-new', {
      status: 'partial',
      progress: { batchCount: 2, doneBatches: 1, failedBatches: 1 },
    });
    try {
      await waitFor(() => expect(onDone).toHaveBeenCalled(), { timeout: 8000 });
      // 重开弹窗：收养时整份视图取不到 → 回选择步（不卡「生成中」，可重新发起）。
      act(() => {
        harness.setOpen(true);
      });
      await waitFor(() => expect(screen.getByText('开始生成')).toBeTruthy(), { timeout: 8000 });
      expect(screen.queryByText('生成中…')).toBeNull();
      expect(onDone).toHaveBeenCalled();
    } finally {
      if (impl) bridge.invoke.mockImplementation(impl);
    }
  }, 20000);
});

describe('the environment selector rides with the job', () => {
  // 目录默认收起（WHTEST-2383）：展开「无目录」组后接口行才可见。
  const showApiRow = async () => {
    await screen.findByText('无目录');
    expandDir('无目录');
    await screen.findByText('登录');
  };

  const pickFirstApi = async () => {
    fireEvent.click(screen.getByText('登录'));
    await screen.findByText('已选 1 个接口');
  };

  const startButton = () => screen.getByRole('button', { name: '开始生成' });

  const createdPayload = (): Record<string, unknown> => {
    const createCalls = calls.filter((call) => call.action === 'ai/job-create');
    expect(createCalls.length, 'ai/job-create 应恰好被调用一次').toBe(1);
    return createCalls[0].payload;
  };

  /** 执行环境下拉：mousedown 挂在 .ant-select 根元素上（与 ApiDialog 目录下拉同口径）。 */
  async function openEnvDropdown() {
    const root = document.querySelector('.at-ai-env-select');
    expect(root).toBeTruthy();
    fireEvent.mouseDown(root as HTMLElement);
    await waitFor(() => expect(document.querySelectorAll('.ant-select-item-option').length).toBeGreaterThan(0));
  }

  function envOption(label: string): HTMLElement {
    const rows = Array.from(document.querySelectorAll('.ant-select-item-option'));
    const hit = rows.find((row) => row.querySelector('.ant-select-item-option-content')?.textContent === label);
    expect(hit, label).toBeTruthy();
    return hit as HTMLElement;
  }

  it('defaults to the page environment and sends its id with the job-create payload', async () => {
    envOptions = [
      { id: 'env-1', name: '开发环境', baseUrl: 'http://dev.example', isDefault: true },
      { id: 'env-2', name: '测试环境', baseUrl: 'http://test.example', isDefault: false },
    ];
    apisList = { items: [{ id: 'a1', name: '登录', module: '' }], total: 1 };
    render(<Harness mode="apis" />);
    await showApiRow();
    // 没动过选择时跟随页面当前环境（默认环境）：下拉显示「开发环境」。
    expect(document.querySelector('.at-ai-env-select')?.textContent).toContain('开发环境');
    await pickFirstApi();
    fireEvent.click(startButton());
    await flush();
    expect(createdPayload().environmentId).toBe('env-1');
  });

  it('a user-picked environment wins over the page default', async () => {
    envOptions = [
      { id: 'env-1', name: '开发环境', baseUrl: 'http://dev.example', isDefault: true },
      { id: 'env-2', name: '测试环境', baseUrl: 'http://test.example', isDefault: false },
    ];
    apisList = { items: [{ id: 'a1', name: '登录', module: '' }], total: 1 };
    render(<Harness mode="apis" />);
    await showApiRow();
    await pickFirstApi();
    await openEnvDropdown();
    fireEvent.click(envOption('测试环境'));
    await flush();
    expect(document.querySelector('.at-ai-env-select')?.textContent).toContain('测试环境');
    fireEvent.click(startButton());
    await flush();
    expect(createdPayload().environmentId).toBe('env-2');
  });

  it('with no project environments the placeholder shows and no id is sent', async () => {
    apisList = { items: [{ id: 'a1', name: '登录', module: '' }], total: 1 };
    render(<Harness mode="apis" />);
    await showApiRow();
    // 项目没有环境：占位提示回退行为，任务载荷不带 environmentId。
    expect(screen.getByText('跟随默认环境')).toBeTruthy();
    await pickFirstApi();
    fireEvent.click(startButton());
    await flush();
    expect(createdPayload()).not.toHaveProperty('environmentId');
  });
});

describe('scenario generation picks every case (WHTEST-2408)', () => {
  it('the case picker sends no review-status filter and does not exclude linked cases', async () => {
    const listAvailableMock = bridge.listAvailable as unknown as {
      mockImplementation: (fn: () => Promise<unknown>) => void;
    };
    const pluginCallMock = bridge.pluginCall as unknown as {
      mockImplementation: (fn: (...args: unknown[]) => Promise<unknown>) => void;
    };
    const caseListPayloads: Record<string, unknown>[] = [];
    listAvailableMock.mockImplementation(async () => [
      { pluginId: 'com.wharttest.test-cases', export: 'cases.list@1', available: true },
      { pluginId: 'com.wharttest.test-cases', export: 'cases.get@1', available: true },
    ]);
    pluginCallMock.mockImplementation(async (...args: unknown[]) => {
      if (args[1] === 'cases.list@1') {
        const payload = (args[2] ?? {}) as Record<string, unknown>;
        caseListPayloads.push({ ...payload });
        return {
          items: [
            {
              id: 'c1',
              code: 'TC-0001',
              title: '待评审用例',
              module: '',
              priority: 'P1',
              status: 'pending',
              requirements: [],
            },
          ],
          total: 1,
          page: 1,
          pageSize: 200,
        };
      }
      return {};
    });
    try {
      render(<Harness mode="cases" />);
      fireEvent.click(await screen.findByRole('button', { name: '选择用例' }));
      await screen.findByText('待评审用例');
      expect(calls.some((call) => call.action === 'tests/linked-case-ids')).toBe(false);
      expect(caseListPayloads.length).toBeGreaterThan(0);
      for (const payload of caseListPayloads) expect(payload).not.toHaveProperty('statuses');
      // 已关联用例不再被禁用：勾选后可直接确认。
      fireEvent.click(screen.getByRole('checkbox', { name: 'TC-0001', hidden: true }));
      const confirm = screen.getByRole('button', { name: '选择 1 条' }) as HTMLButtonElement;
      expect(confirm.disabled).toBe(false);
    } finally {
      listAvailableMock.mockImplementation(async () => []);
      pluginCallMock.mockImplementation(async () => ({}));
    }
  });
});
