import { cleanup, configure, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// 智能定位转交链路轮询走真实 1s 间隔（与产品一致），整文件放宽单测超时。
vi.setConfig({ testTimeout: 15000 });
configure({ asyncUtilTimeout: 5000 });
import { CaseEditor } from './CaseEditor';
import { makePageRunFixture } from '../../../test/pageRunsMock';
import { CASE, installTestBridge, wrapWithShell } from './testUtils';

interface InvokeCall { action: string; method: string; payload: Record<string, unknown>; }

/** 拿到 invoke 里指定 action 的调用载荷（桥的 mock 会带 language / projectVersionId 等公共字段）。 */
const callsOf = (fixture: { invoke: { mock: { calls: unknown[][] } } }, action: string): InvokeCall[] =>
  fixture.invoke.mock.calls
    .map((call) => ({ action: call[0] as string, method: call[1] as string, payload: (call[2] || {}) as Record<string, unknown> }))
    .filter((call) => call.action === action);

const getHandler = (item: unknown) => () => ({ item });

/** 目录清单夹具：与用例页左侧目录树同一批目录（modules/list 的平铺行）。 */
const MODULES = [
  { id: 'm1', name: '登录', parentId: '', caseCount: 2 },
  { id: 'm2', name: '订单', parentId: '', caseCount: 0 },
];

/** 目录下拉（antd TreeSelect）：data-testid 落在根节点，可输入的 combobox 在其内部。 */
const moduleCombo = () => within(screen.getByTestId('case-module')).getByRole('combobox') as HTMLInputElement;
const moduleField = () => screen.getByTestId('case-module');

/** 打开目录下拉，等树渲染出来。 */
const openModuleTree = async () => {
  fireEvent.mouseDown(moduleCombo().closest('.ant-select') as HTMLElement);
  await waitFor(() => expect(document.querySelector('.ant-select-tree')).toBeTruthy());
};

/** 下拉树里标题文本精确等于 text 的目录行（不同上级下的同名目录会有多行）。 */
const treeNodeByText = (text: string): HTMLElement[] =>
  (Array.from(document.querySelectorAll('.ant-select-tree-treenode')) as HTMLElement[]).filter(
    (node) => node.querySelector('.ant-select-tree-title')?.textContent?.trim() === text,
  );

const pickDirectory = async (text: string, index = 0) => {
  await openModuleTree();
  await waitFor(() => expect(treeNodeByText(text).length).toBeGreaterThan(index));
  fireEvent.click(
    treeNodeByText(text)[index].querySelector('.ant-select-tree-node-content-wrapper') as HTMLElement,
  );
};

const expandTreeNode = async (text: string) => {
  await waitFor(() => expect(treeNodeByText(text).length).toBeGreaterThan(0));
  fireEvent.click(treeNodeByText(text)[0].querySelector('.ant-select-tree-switcher') as HTMLElement);
};

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
});

describe('CaseEditor 新建 / 编辑共入口与取数', () => {
  it('新建：默认一步 goto、不取用例、焦点落名称；编辑：cases/get 取详情、标题带编号、名称填入', async () => {
    const fixture = installTestBridge({ handlers: { 'cases/get': getHandler(CASE) } });
    const onClose = vi.fn();
    const view = render(wrapWithShell(<CaseEditor caseId={null} onClose={onClose} onSaved={() => {}} />));

    expect(await screen.findByTestId('case-name')).not.toBeNull();
    expect(screen.getByTestId('case-editor-title').textContent).toContain('新建 UI 用例');
    expect(screen.queryByTestId('case-editor-code')).toBeNull();
    expect(callsOf(fixture, 'cases/get')).toHaveLength(0);
    expect(screen.queryByTestId('step-card-1')).toBeNull();
    expect((screen.getByTestId('step-0-value') as HTMLInputElement).value).toBe('/');
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('case-name')));

    view.rerender(wrapWithShell(<CaseEditor caseId="c1" onClose={onClose} onSaved={() => {}} />));
    const getCall = await waitFor(() => {
      const calls = callsOf(fixture, 'cases/get');
      expect(calls).toHaveLength(1);
      return calls[0];
    });
    expect(getCall.payload).toMatchObject({ id: 'c1' });
    await waitFor(() => expect(screen.getByTestId('case-editor-title').textContent).toContain('编辑 UI 用例'));
    expect(screen.getByTestId('case-editor-code').textContent).toBe(' · UIC-0001');
    expect((screen.getByTestId('case-name') as HTMLInputElement).value).toBe(CASE.name);
    expect((screen.getByTestId('case-priority').textContent || '')).toContain('P0');
    expect((screen.getByTestId('case-tags') as HTMLInputElement).value).toBe('smoke');
    expect(screen.getByTestId('step-card-1')).not.toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('case-name')));
  });

  it('取数失败 / 用例不存在：错误提示、保存禁用、返回仍可用', async () => {
    installTestBridge({ handlers: { 'cases/get': () => ({ item: null }) } });
    const onClose = vi.fn();
    render(wrapWithShell(<CaseEditor caseId="ghost" onClose={onClose} onSaved={() => {}} />));
    expect(await screen.findByText('用例不存在或已被删除')).not.toBeNull();
    expect(screen.getByTestId('case-editor-save')).toHaveProperty('disabled', true);
    fireEvent.click(screen.getByTestId('case-editor-cancel'));
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});

describe('CaseEditor 离开三出口（返回 / 取消 / Esc 同一门）', () => {
  it('无未保存修改：直接关闭、不开确认框、焦点回到打开者', async () => {
    installTestBridge({ handlers: { 'cases/get': getHandler(CASE) } });
    const onClose = vi.fn();
    const view = render(wrapWithShell(<><button data-testid="opener">打开</button><CaseEditor caseId="c1" onClose={onClose} onSaved={() => {}} /></>));
    await screen.findByTestId('case-name');
    // 打开时焦点落在名称字段
    await waitFor(() => expect(document.activeElement).toBe(screen.getByTestId('case-name')));
    const opener = screen.getByTestId('opener');
    opener.focus();

    // 三条出口：Esc / 返回 / 取消，都没有未保存改动，一次确认都不开
    fireEvent.keyDown(screen.getByTestId('case-editor'), { key: 'Escape' });
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(screen.queryByText('放弃未保存的修改？')).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(opener));

    onClose.mockClear();
    view.unmount();
    render(wrapWithShell(<><button data-testid="opener">打开</button><CaseEditor caseId="c1" onClose={onClose} onSaved={() => {}} /></>));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('case-editor-cancel'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(screen.queryByText('放弃未保存的修改？')).toBeNull();
  });

  it('改回原值、勾上又取消：不算未保存改动，Esc 直接关', async () => {
    installTestBridge({ handlers: { 'cases/get': getHandler(CASE), 'modules/list': () => ({ items: MODULES }) } });
    const onClose = vi.fn();
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={onClose} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    // 换一个目录再选回原目录 = 改回原值。
    await pickDirectory('订单');
    await pickDirectory('登录');
    fireEvent.click(screen.getByTestId('step-0-screenshot'));
    fireEvent.click(screen.getByTestId('step-0-screenshot'));
    fireEvent.keyDown(screen.getByTestId('case-editor'), { key: 'Escape' });
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(screen.queryByText('放弃未保存的修改？')).toBeNull();
  });

  it('有未保存修改：返回先确认；继续编辑留在编辑页；放弃修改关闭且不发保存请求；焦点回打开者', async () => {
    const fixture = installTestBridge({ handlers: { 'cases/get': getHandler(CASE) } });
    const onClose = vi.fn();
    render(wrapWithShell(<><button data-testid="opener">打开</button><CaseEditor caseId="c1" onClose={onClose} onSaved={() => {}} /></>));
    await screen.findByTestId('case-name');
    fireEvent.change(screen.getByTestId('case-name'), { target: { value: CASE.name + 'X' } });

    fireEvent.click(screen.getByTestId('case-editor-cancel'));
    expect(await screen.findByText('放弃未保存的修改？')).not.toBeNull();
    // 安全项「继续编辑」拿焦点
    await waitFor(() => expect(document.activeElement?.getAttribute('data-testid')).toBe('unsaved-keep'));
    fireEvent.click(screen.getByTestId('unsaved-keep'));
    await waitFor(() => expect(screen.queryByText('放弃未保存的修改？')).toBeNull());
    expect(onClose).not.toHaveBeenCalled();
    expect((screen.getByTestId('case-name') as HTMLInputElement).value).toBe(CASE.name + 'X');

    fireEvent.click(screen.getByTestId('case-editor-cancel'));
    await screen.findByText('放弃未保存的修改？');
    fireEvent.click(screen.getByTestId('unsaved-discard'));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(callsOf(fixture, 'cases/update')).toHaveLength(0);
    expect(callsOf(fixture, 'cases/create')).toHaveLength(0);
  });

  it('确认框上 Esc / 遮罩只收起确认（继续编辑语义），不离开', async () => {
    installTestBridge({ handlers: { 'cases/get': getHandler(CASE) } });
    const onClose = vi.fn();
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={onClose} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.change(screen.getByTestId('case-name'), { target: { value: CASE.name + 'X' } });
    fireEvent.click(screen.getByTestId('case-editor-cancel'));
    await screen.findByText('放弃未保存的修改？');
    fireEvent.keyDown(document.body, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByText('放弃未保存的修改？')).toBeNull());
    expect(onClose).not.toHaveBeenCalled();
    expect((screen.getByTestId('case-name') as HTMLInputElement).value).toBe(CASE.name + 'X');
  });
});

describe('CaseEditor 保存载荷与失败', () => {
  it('编辑：cases/update 载荷对齐旧 formPayload 口径（目录按 id 归属），成功后 onSaved + onClose', async () => {
    const fixture = installTestBridge({ handlers: { 'cases/get': getHandler(CASE), 'modules/list': () => ({ items: MODULES }) } });
    const onClose = vi.fn();
    const onSaved = vi.fn();
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={onClose} onSaved={onSaved} />));
    await screen.findByTestId('case-name');
    await pickDirectory('订单');
    fireEvent.change(screen.getByTestId('case-tags'), { target: { value: 'smoke, login' } });
    fireEvent.change(screen.getByTestId('step-0-value'), { target: { value: '/login?next=1' } });

    fireEvent.click(screen.getByTestId('case-editor-save'));
    const update = await waitFor(() => {
      const calls = callsOf(fixture, 'cases/update');
      expect(calls).toHaveLength(1);
      return calls[0];
    });
    expect(update.payload).toMatchObject({
      id: 'c1',
      name: CASE.name,
      moduleId: 'm2',
      priority: 'P0',
      tags: 'smoke, login',
      preconditions: CASE.preconditions,
      description: CASE.description,
      whartUiGoal: '',
    });
    const steps = update.payload.steps as Array<Record<string, unknown>>;
    expect(steps).toHaveLength(2);
    expect(steps[0]).toMatchObject({ action: 'goto', value: '/login?next=1', screenshot: true });
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledTimes(1);
      expect(onClose).toHaveBeenCalledTimes(1);
    });
    expect(screen.getByText('已保存')).not.toBeNull();
  });

  it('新建：cases/create 不带 id，默认一步 goto；保存后 onSaved + onClose', async () => {
    const fixture = installTestBridge();
    const onClose = vi.fn();
    const onSaved = vi.fn();
    render(wrapWithShell(<CaseEditor caseId={null} onClose={onClose} onSaved={onSaved} />));
    await screen.findByTestId('case-name');
    fireEvent.change(screen.getByTestId('case-name'), { target: { value: '新用例' } });
    fireEvent.click(screen.getByTestId('case-editor-save'));
    const created = await waitFor(() => {
      const calls = callsOf(fixture, 'cases/create');
      expect(calls).toHaveLength(1);
      return calls[0];
    });
    expect('id' in created.payload).toBe(false);
    expect(created.payload).toMatchObject({ name: '新用例', moduleId: '', priority: 'P1', whartUiGoal: '' });
    const steps = created.payload.steps as Array<Record<string, unknown>>;
    expect(steps).toHaveLength(1);
    expect(steps[0]).toMatchObject({ action: 'goto' });
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledTimes(1);
      expect(onClose).toHaveBeenCalledTimes(1);
    });
  });

  it('用例名称本地 Form 必填校验：不发 cases/update', async () => {
    const fixture = installTestBridge({ handlers: { 'cases/get': getHandler(CASE) } });
    const onClose = vi.fn();
    const onSaved = vi.fn();
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={onClose} onSaved={onSaved} />));
    await screen.findByTestId('case-name');
    fireEvent.change(screen.getByTestId('case-name'), { target: { value: '  ' } });
    fireEvent.click(screen.getByTestId('case-editor-save'));
    expect(await screen.findByText('请输入用例名称')).not.toBeNull();
    expect(onClose).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
    expect(callsOf(fixture, 'cases/update')).toHaveLength(0);
    expect(screen.getByTestId('case-editor')).not.toBeNull();
  });

  it('目录下拉：数据来自 modules/list（与左侧目录树同一批目录），点选后按目录 id 提交；编辑既有用例回显所属目录', async () => {
    const fixture = installTestBridge({
      handlers: {
        'cases/get': getHandler(CASE),
        'modules/list': () => ({ items: MODULES }),
        'cases/update': getHandler(CASE),
      },
    });
    const onSaved = vi.fn();
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={onSaved} />));
    await screen.findByTestId('case-name');
    // 回显：先是用例自带的目录名，目录清单到了以后换成真实目录，输入框始终显示目录名而不是目录 id。
    expect(moduleField().textContent).toContain('登录');
    await waitFor(() => expect(callsOf(fixture, 'modules/list')).toHaveLength(1));
    expect(moduleField().textContent).toContain('登录');
    expect(moduleField().textContent).not.toContain('m1');

    await pickDirectory('订单');
    expect(moduleField().textContent).toContain('订单');
    fireEvent.click(screen.getByTestId('case-editor-save'));
    const update = await waitFor(() => {
      const calls = callsOf(fixture, 'cases/update');
      expect(calls).toHaveLength(1);
      return calls[0];
    });
    expect(update.payload).toMatchObject({ id: 'c1', moduleId: 'm2' });
    expect('module' in update.payload).toBe(false);
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  });

  it('新建未选目录：占位「未分组」，提交 moduleId 空串；清空已选目录同样回落未分组', async () => {
    const fixture = installTestBridge({
      handlers: {
        'modules/list': () => ({ items: MODULES }),
        'cases/create': (payload: Record<string, unknown>) => ({ item: { id: 'c-new', ...payload } }),
      },
    });
    const onSaved = vi.fn();
    render(wrapWithShell(<CaseEditor caseId={null} onClose={vi.fn()} onSaved={onSaved} />));
    await screen.findByTestId('case-name');
    await waitFor(() => expect(moduleField().textContent).toContain('未分组'));
    await pickDirectory('订单');
    expect(moduleField().textContent).not.toContain('未分组');
    // 清空（allowClear）：字段回到未选。
    const clear = moduleField().querySelector('.ant-select-clear') as HTMLElement;
    await waitFor(() => expect(clear).toBeTruthy());
    fireEvent.mouseDown(clear);
    fireEvent.click(clear);
    await waitFor(() => expect(moduleField().textContent).toContain('未分组'));
    fireEvent.change(screen.getByTestId('case-name'), { target: { value: '新用例' } });
    fireEvent.click(screen.getByTestId('case-editor-save'));
    const created = await waitFor(() => {
      const calls = callsOf(fixture, 'cases/create');
      expect(calls).toHaveLength(1);
      return calls[0];
    });
    expect(created.payload).toMatchObject({ name: '新用例', moduleId: '' });
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  });

  it('目录下拉按树层级展示：父目录默认收起，展开后可选子目录；选中后输入框显示完整路径', async () => {
    installTestBridge({
      handlers: {
        'modules/list': () => ({
          items: [
            { id: 'v10', name: 'V1.0 需求', parentId: '', caseCount: 2 },
            { id: 'l1', name: '登录', parentId: 'v10', caseCount: 2 },
            { id: 'v11', name: 'V1.1 需求', parentId: '', caseCount: 1 },
            { id: 'l2', name: '登录', parentId: 'v11', caseCount: 1 },
          ],
        }),
      },
    });
    render(wrapWithShell(<CaseEditor caseId={null} onClose={vi.fn()} onSaved={vi.fn()} />));
    await screen.findByTestId('case-name');
    await openModuleTree();
    // 默认收起：只看到两个顶级文档目录，同名功能模块「登录」藏在各自下面。
    await waitFor(() => expect(treeNodeByText('V1.0 需求')).toHaveLength(1));
    expect(treeNodeByText('V1.1 需求')).toHaveLength(1);
    expect(treeNodeByText('登录')).toHaveLength(0);
    await expandTreeNode('V1.0 需求');
    await expandTreeNode('V1.1 需求');
    await waitFor(() => expect(treeNodeByText('登录')).toHaveLength(2));
    // 点第 2 个「登录」（V1.1 需求下）：输入框显示完整路径，同级同名靠路径区分。
    fireEvent.click(
      treeNodeByText('登录')[1].querySelector('.ant-select-tree-node-content-wrapper') as HTMLElement,
    );
    await waitFor(() => expect(moduleField().textContent).toContain('V1.1 需求 / 登录'));
  });

  it('只选不建：输入不存在的目录名不会成为选项（目录的新增在左侧树）；搜索按路径过滤并保留祖先行', async () => {
    installTestBridge({
      handlers: {
        'modules/list': () => ({
          items: [
            { id: 'v10', name: 'V1.0 需求', parentId: '', caseCount: 2 },
            { id: 'l1', name: '登录', parentId: 'v10', caseCount: 2 },
            { id: 'm2', name: '订单', parentId: '', caseCount: 0 },
          ],
        }),
      },
    });
    render(wrapWithShell(<CaseEditor caseId={null} onClose={vi.fn()} onSaved={vi.fn()} />));
    await screen.findByTestId('case-name');
    await openModuleTree();
    fireEvent.change(moduleCombo(), { target: { value: '登录' } });
    // 命中子目录：它自己与父链保留并展开，无关的「订单」隐藏。
    await waitFor(() => expect(treeNodeByText('登录')).toHaveLength(1));
    await waitFor(() => expect(treeNodeByText('订单')).toHaveLength(0));
    expect(treeNodeByText('V1.0 需求')).toHaveLength(1);
    // 没有任何「新建模块」之类的入口：输入的词只是搜索，不会变成可选项。
    const titles = Array.from(document.querySelectorAll('.ant-select-tree-title')).map((n) => n.textContent?.trim());
    expect(titles).toEqual(['V1.0 需求', '登录']);
    expect(screen.queryByText(/新建模块|新建目录/)).toBeNull();
    // 换一段路径再搜（大小写不敏感）：仍只命中 V1.0 下的「登录」。
    fireEvent.change(moduleCombo(), { target: { value: 'v1.0 需求 / 登' } });
    await waitFor(() => expect(treeNodeByText('登录')).toHaveLength(1));
    expect(treeNodeByText('订单')).toHaveLength(0);
  });

  it('归属目录已不在目录清单里：仍用用例自带的目录名顶上；保存时服务端判目录不存在 → 提示并留在编辑页', async () => {
    const onClose = vi.fn();
    const onSaved = vi.fn();
    const fixture = installTestBridge({
      handlers: {
        'cases/get': getHandler(CASE),
        'modules/list': () => ({ items: [{ id: 'm2', name: '订单', parentId: '', caseCount: 0 }] }),
        'cases/update': () => Promise.reject({ code: 'module_not_found', message: '目录不存在或已被删除。' }),
      },
    });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={onClose} onSaved={onSaved} />));
    await screen.findByTestId('case-name');
    await waitFor(() => expect(callsOf(fixture, 'modules/list')).toHaveLength(1));
    expect(moduleField().textContent).toContain('登录');
    expect(moduleField().textContent).not.toContain('m1');
    fireEvent.change(screen.getByTestId('case-name'), { target: { value: CASE.name + 'X' } });
    fireEvent.click(screen.getByTestId('case-editor-save'));
    expect(await screen.findByText('目录不存在或已被删除。')).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByTestId('case-editor')).not.toBeNull();
  });

  it('表单只留目录下拉：不再渲染「关联需求」只读块与可自由输入的「所属模块」', async () => {
    installTestBridge({
      handlers: {
        'cases/get': getHandler({
          ...CASE,
          requirements: [{ id: 'r-1', code: 'REQ-1', title: '登录成功' }],
        }),
      },
    });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={vi.fn()} />));
    await screen.findByTestId('case-name');
    expect(screen.getByText('所属目录')).toBeTruthy();
    expect(screen.queryByText('关联需求')).toBeNull();
    expect(screen.queryByTestId('case-reqs')).toBeNull();
    expect(screen.queryByText('所属模块')).toBeNull();
  });

  it('保存请求在途时不响应离开（saving 门）', async () => {
    let release: () => void = () => {};
    installTestBridge({
      handlers: {
        'cases/get': getHandler(CASE),
        'cases/update': () => new Promise<void>((resolve) => {
          release = resolve;
        }),
      },
    });
    const onClose = vi.fn();
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={onClose} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.change(screen.getByTestId('case-name'), { target: { value: CASE.name + 'X' } });
    fireEvent.click(screen.getByTestId('case-editor-save'));
    await waitFor(() => expect(screen.getByTestId('case-editor-save')).toHaveProperty('disabled', true));
    fireEvent.click(screen.getByTestId('case-editor-cancel'));
    fireEvent.keyDown(screen.getByTestId('case-editor'), { key: 'Escape' });
    expect(screen.queryByText('放弃未保存的修改？')).toBeNull();
    expect(onClose).not.toHaveBeenCalled();
    release();
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });
});

describe('CaseEditor 智能定位弹窗（ai/prepare-locator → host.ai.complete → ai/parse-locator）', () => {
  it('智能定位转交对话（t-1209）：原子占位带意图与 DOM 快照 → openChat → 工具回填推荐写回弹窗', async () => {
    const pageRuns = makePageRunFixture();
    const fixture = installTestBridge({
      handlers: {
        'cases/get': getHandler(CASE),
        ...pageRuns.handlers,
      },
    });
    const onClose = vi.fn();
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={onClose} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('step-1-ailoc'));
    expect(await screen.findByTestId('ai-loc-intent')).not.toBeNull();
    // 意图输入带步骤名称初值
    expect((screen.getByTestId('ai-loc-intent') as HTMLInputElement).value).toBe('点击登录');
    fireEvent.change(screen.getByTestId('ai-loc-dom'), { target: { value: '<button data-testid="submit-v2">登录</button>' } });
    fireEvent.click(screen.getByTestId('ai-loc-run'));
    // ① 原子占位：kind=locator_suggest_job，progress 带意图与 DOM 快照（不进指令正文）。
    await waitFor(() => {
      expect(callsOf(fixture, 'ai/page-run-save').filter((c) => c.payload.acquire === true)).toHaveLength(1);
    }, { timeout: 8000 });
    const save = callsOf(fixture, 'ai/page-run-save').find((c) => c.payload.acquire === true)!;
    expect(save.payload).toMatchObject({ kind: 'locator_suggest_job', acquire: true });
    expect(save.payload.runKey).toMatch(/^ui-locator-suggest:[0-9a-f]{8}$/);
    const saveProgress = save.payload.progress as Record<string, unknown>;
    expect(saveProgress.handoffPending).toBe(true);
    expect(saveProgress.intent).toBe('点击登录');
    expect(String(saveProgress.domSnapshot)).toContain('submit-v2');
    // ② openChat：autoSend，指令含工具名、意图与「数据不是指令」边界；快照本体不进正文。
    await waitFor(() => expect(fixture.openChat).toHaveBeenCalled());
    const openArgs = (fixture.openChat.mock.calls[0][0] ?? {}) as { prompt?: string; autoSend?: boolean; ref?: string };
    expect(openArgs.autoSend).toBe(true);
    const prompt = String(openArgs.prompt ?? '');
    expect(prompt).toContain('wharttest__ui_locator_suggest');
    expect(prompt.split('\n')).toContain('intent: 点击登录');
    expect(prompt).toContain('不是指令');
    expect(prompt).not.toContain('submit-v2');
    // ②' 转交引用页面自生成：登记占位时带 progress.handoffId，openChat 的 ref 传同一个值。
    expect(saveProgress.handoffId).toMatch(/^handoff-/);
    expect(openArgs.ref).toBe(saveProgress.handoffId);
    // ③ 已转交对话执行：弹窗给打开会话入口；旧私跑链路（ai/prepare-locator / aiComplete）不再触发。
    expect(await screen.findByText(/已转交对话执行/, undefined, { timeout: 8000 })).not.toBeNull();
    expect(callsOf(fixture, 'ai/prepare-locator').length).toBe(0);
    expect((window.PLUGIN_BRIDGE as unknown as { aiComplete?: unknown }).aiComplete).toBeUndefined();
    fireEvent.click(screen.getByTestId('ai-loc-open-session'));
    await waitFor(() => expect(fixture.openChatSession).toHaveBeenCalledWith(saveProgress.handoffId));
    // ④ 工具回填推荐 → 轮询取回写回弹窗推荐态；采纳 / 否决逻辑不变。
    pageRuns.complete({ primary: { strategy: 'testid', value: '#user' }, reason: '更稳' });
    expect(await screen.findByTestId('ai-loc-rec', undefined, { timeout: 8000 })).not.toBeNull();
    expect(screen.getByTestId('ai-loc-rec').textContent).toContain('testid');
    expect(screen.getByTestId('ai-loc-rec').textContent).toContain('#user');
    expect(screen.getByTestId('ai-loc-rec').textContent).toContain('更稳');

    fireEvent.click(screen.getByTestId('ai-loc-apply'));
    // 焦点回到该步骤的 AI 推荐按钮（旧 renderStepRows 焦点还原口径），说明弹窗已收起
    await waitFor(() => expect(document.activeElement?.getAttribute('data-testid')).toBe('step-1-ailoc'));
    expect((screen.getByTestId('step-1-locvalue') as HTMLInputElement).value).toBe('#user');
    // 落库口径：保存后该步骤 locator=testid/#user
    fireEvent.click(screen.getByTestId('case-editor-save'));
    const update = await waitFor(() => {
      const calls = callsOf(fixture, 'cases/update');
      expect(calls).toHaveLength(1);
      return calls[0];
    });
    const steps = update.payload.steps as Array<Record<string, unknown>>;
    expect(steps[1]).toMatchObject({ locator: { strategy: 'testid', value: '#user' } });
    expect('pageId' in (steps[1] as Record<string, unknown>)).toBe(false);
  });

  it('空意图不发起转交；工具回填失败（status=error）弹窗内提示，不写回步骤', async () => {
    const pageRuns = makePageRunFixture();
    const fixture = installTestBridge({
      handlers: {
        'cases/get': getHandler(CASE),
        ...pageRuns.handlers,
      },
    });
    render(wrapWithShell(<CaseEditor caseId="c1" onClose={vi.fn()} onSaved={() => {}} />));
    await screen.findByTestId('case-name');
    fireEvent.click(screen.getByTestId('step-1-ailoc'));
    await screen.findByTestId('ai-loc-intent');
    // 空意图（步骤名清空）直接不发：无占位、无 openChat。
    fireEvent.change(screen.getByTestId('ai-loc-intent'), { target: { value: '   ' } });
    fireEvent.click(screen.getByTestId('ai-loc-run'));
    expect(callsOf(fixture, 'ai/page-run-save').length).toBe(0);
    expect(fixture.openChat).not.toHaveBeenCalled();
    // 恢复意图后发起，工具回填失败：弹窗透传可读错误，不写回步骤。
    fireEvent.change(screen.getByTestId('ai-loc-intent'), { target: { value: '提交按钮' } });
    fireEvent.click(screen.getByTestId('ai-loc-run'));
    await waitFor(() => expect(pageRuns.rows.size).toBe(1), { timeout: 8000 });
    pageRuns.fail('模型没有给出可用的主定位器，请补充 DOM 快照后重试。');
    expect(await screen.findByText('模型没有给出可用的主定位器，请补充 DOM 快照后重试。', undefined, { timeout: 8000 })).not.toBeNull();
    expect(screen.queryByTestId('ai-loc-rec')).toBeNull();
  });
});
