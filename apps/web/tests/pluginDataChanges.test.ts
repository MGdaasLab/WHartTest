/**
 * t-1174 / WHTEST-2274：AI 工具写插件数据 → 插件页自动刷新的宿主侧钉住。
 *
 * 叶子模块 pluginDataChanges：各插件写工具名单（正反例判定，含 output ok:false 不触发）、
 * pluginIdsChangedByTools 的工具→pluginId 映射（含需求工具对测试用例 / 接口测试两个坐标
 * 消费方的跨通知）、dispatch/订阅的 pluginId 过滤与退订、无 window 时 fail-quiet；各名单与
 * packages/ai/src/wharttest_ai/{requirement,test_case,api_testing,ui_automation}_tools.py 的
 * *_WRITE_TOOL_NAMES 逐名比对（漂移即测试失败）；ChatStreamStore 两处触发与 PluginIframe
 * 的桥转发用源码断言钉住（仓库惯例）。
 *
 * 行为用例装假 window（Node 自带 EventTarget / CustomEvent，派发是同步真实现）。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('.') && !/\.[cm]?[jt]s$/.test(specifier)) {
      return nextResolve(specifier + '.ts', context);
    }
    return nextResolve(specifier, context);
  },
});

const {
  PLUGIN_DATA_CHANGED_EVENT,
  PLUGIN_DATA_CHANGED_COALESCE_MS,
  REQUIREMENTS_PLUGIN_ID,
  REQUIREMENT_WRITE_TOOL_NAMES,
  TEST_CASES_PLUGIN_ID,
  TEST_CASE_WRITE_TOOL_NAMES,
  API_TESTING_PLUGIN_ID,
  API_TESTING_WRITE_TOOL_NAMES,
  UI_AUTOMATION_PLUGIN_ID,
  UI_AUTOMATION_WRITE_TOOL_NAMES,
  dispatchPluginDataChanged,
  hasRequirementDataChange,
  onPluginDataChanged,
  pluginIdsChangedByTools,
  pluginIdsTouchedByTools,
  schedulePluginDataChanged,
} = await import('../src/host/pluginDataChanges');
const { pluginDataChangedTarget } = await import('../src/pages/chat/chatLiveEvents');

const dir = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(dir, '../src');
const storePath = path.join(webSrc, 'pages/chat/ChatStreamStore.ts');
const liveStreamPath = path.join(webSrc, 'pages/chat/chatEventStream.ts');
const iframePath = path.join(webSrc, 'host/PluginIframe.tsx');
const pythonPath = path.resolve(dir, '../../../packages/ai/src/wharttest_ai/requirement_tools.py');

/** 假 window：事件走真 EventTarget（Node 内建），派发与退订都是同步真实现。 */
function installWindow(): EventTarget {
  const target = new EventTarget();
  Object.defineProperty(globalThis, 'window', {
    value: {
      addEventListener: (type: string, fn: unknown) => target.addEventListener(type, fn as EventListener),
      removeEventListener: (type: string, fn: unknown) => target.removeEventListener(type, fn as EventListener),
      dispatchEvent: (event: Event) => target.dispatchEvent(event),
    },
    configurable: true,
    writable: true,
  });
  return target;
}

function removeWindow(): void {
  Reflect.deleteProperty(globalThis, 'window');
}

/** 带（真）定时器的假 window：合并窗口走真实的 setTimeout / clearTimeout。 */
function installWindowWithTimers(): EventTarget {
  const target = installWindow();
  const win = globalThis.window as unknown as Record<string, unknown>;
  win.setTimeout = (fn: () => void, ms?: number) => setTimeout(fn, ms);
  win.clearTimeout = (handle: unknown) => clearTimeout(handle as NodeJS.Timeout);
  return target;
}

const sleep = (ms: number): Promise<void> => new Promise((resolve) => setTimeout(resolve, ms));

const WRITE = 'wharttest__requirement_generate';
const READ = 'wharttest__requirement_view';
const OTHER = 'wharttest__plugin_install_draft';

test('event name and plugin id match the documented channel', () => {
  assert.equal(PLUGIN_DATA_CHANGED_EVENT, 'wh:plugin-data-changed');
  assert.equal(REQUIREMENTS_PLUGIN_ID, 'com.wharttest.requirements');
});

test('write tools that finished successfully trigger a data change; others do not', () => {
  // 命中名单（name 或 tool 键都认）+ 无输出 / 成功输出 → 触发
  assert.equal(hasRequirementDataChange([{ name: WRITE }]), true, '无输出视为完成');
  assert.equal(hasRequirementDataChange([{ tool: WRITE }]), true, 'tool 键优先于 name');
  assert.equal(hasRequirementDataChange([{ tool: WRITE, output: JSON.stringify({ ok: true }) }]), true);
  assert.equal(hasRequirementDataChange([{ name: WRITE, output: '非 JSON 输出' }]), true, '非 JSON 输出不挡触发');
  assert.equal(hasRequirementDataChange([{ tool: WRITE, output: JSON.stringify({ ok: false, message: 'x' }) }]), false, 'output ok:false 是失败，不触发');
  assert.equal(hasRequirementDataChange([{ name: WRITE, status: 'done' }]), true, 'status=done 触发');
  assert.equal(hasRequirementDataChange([{ name: WRITE, status: 'running' }]), false, '未完成不触发');
  assert.equal(hasRequirementDataChange([{ name: WRITE, status: 'error' }]), false, '失败不触发');
  // 只读需求工具 / 非需求工具 / 空列表都不触发
  assert.equal(hasRequirementDataChange([{ name: READ, status: 'done' }]), false, '只读工具不触发');
  assert.equal(hasRequirementDataChange([{ name: 'wharttest__requirement_review_view', status: 'done' }]), false);
  assert.equal(hasRequirementDataChange([{ name: OTHER, status: 'done' }]), false, '非需求工具不触发');
  assert.equal(hasRequirementDataChange([]), false);
  assert.equal(hasRequirementDataChange(undefined), false);
});

test('dispatch + subscription filter by pluginId, unsubscribe stops callbacks, no window is quiet', () => {
  // 无 window（node 测试环境默认）：派发安全返回 false，订阅安全返回空退订
  assert.equal(dispatchPluginDataChanged(REQUIREMENTS_PLUGIN_ID, "ai_tool"), false);
  const noop = onPluginDataChanged(REQUIREMENTS_PLUGIN_ID, () => {});
  assert.equal(typeof noop, "function");
  noop();
  // 没有 window 时实时通道的合并入口同样安静（不抛、不派发）。
  schedulePluginDataChanged(REQUIREMENTS_PLUGIN_ID, 'ai_job_tool');
  schedulePluginDataChanged('', 'ai_job_tool');

  const target = installWindow();
  try {
    const seen: Array<{ pluginId: string; reason: string }> = [];
    const otherSeen: Array<{ pluginId: string; reason: string }> = [];
    const off = onPluginDataChanged(REQUIREMENTS_PLUGIN_ID, (p) => seen.push(p));
    const offOther = onPluginDataChanged("com.wharttest.other", (p) => otherSeen.push(p));
    assert.equal(dispatchPluginDataChanged(REQUIREMENTS_PLUGIN_ID, "ai_tool"), true, "派发成功返回 true");
    assert.deepEqual(seen, [{ pluginId: REQUIREMENTS_PLUGIN_ID, reason: "ai_tool" }]);
    assert.deepEqual(otherSeen, [], "不匹配 pluginId 的事件不回调");
    // 非本通道的事件（同属窗口事件面）不进来
    target.dispatchEvent(new Event("wh:pluginschange"));
    assert.equal(seen.length, 1);
    off();
    dispatchPluginDataChanged(REQUIREMENTS_PLUGIN_ID, "ai_tool");
    assert.equal(seen.length, 1, "退订后不再回调");
    offOther();
  } finally {
    removeWindow();
  }
});

test('host wiring: ChatStreamStore dispatches the unified mapping on tool done and settle, PluginIframe forwards via bridge', () => {
  const store = fs.readFileSync(storePath, 'utf8');
  // onToolCall 的 done 分支与 settle 收尾各挂一处（与插件装卸同构的两组触发点），
  // 都走 pluginIdsChangedByTools 统一判定后逐 id 派发（WHTEST-2274 起覆盖四个插件域）。
  assert.match(store, /toolCall\.status === 'done' && hasWorkflowSopWriteChange\(\[toolCall\]\)/, 'onToolCall 的 done 分支存在');
  const hits = store.match(/pluginIdsChangedByTools\(/g) || [];
  assert.equal(hits.length, 2, 'settle 收尾与 onToolCall 两处都要走统一判定');
  assert.match(store, /dispatchPluginDataChanged\(changedPluginId, 'ai_tool'\)/, '派发固定 reason=ai_tool');
  // 没成功落定的写工具在回合收尾补一次唤醒（WHTEST-2396/2399/2403）：插件页立刻对账占位行终态。
  assert.match(store, /pluginIdsTouchedByTools\(/, 'settle 收尾走触达判定');
  assert.match(store, /dispatchPluginDataChanged\(touchedId, 'ai_tool_interrupted'\)/, '触达未成功的派发 reason=ai_tool_interrupted');
  assert.match(store, /seenWriteToolCalls\.push\(/, 'onToolCall 逐个记录触达过的写工具（含未完成的）');
  const iframe = fs.readFileSync(iframePath, "utf8");
  assert.match(iframe, /onPluginDataChanged\(pluginId/, 'PluginIframe 只订阅自己 pluginId 的事件');
  assert.match(iframe, /topic: 'host.dataChanged'/, '经桥推 host.dataChanged 事件');
  assert.match(iframe, /kind: 'evt'/, '单向事件不是 RPC');
});

test('pluginIdsTouchedByTools ignores status and output: interrupted write tools still wake their plugin', () => {
  // 与 pluginIdsChangedByTools 同一张映射，但不问成功与否——回合被停止 / 出错时在途的
  // 写工具没有任何落定记录，页面占位行的终态收敛靠这次唤醒 + 工具侧终态回写。
  assert.deepEqual(
    pluginIdsTouchedByTools([{ name: 'wharttest__requirement_code_compare', status: 'running' }]),
    [REQUIREMENTS_PLUGIN_ID, TEST_CASES_PLUGIN_ID, API_TESTING_PLUGIN_ID],
  );
  assert.deepEqual(
    pluginIdsTouchedByTools([{ name: 'wharttest__requirement_diff_analysis', status: 'error' }]),
    [REQUIREMENTS_PLUGIN_ID, TEST_CASES_PLUGIN_ID, API_TESTING_PLUGIN_ID],
  );
  assert.deepEqual(
    pluginIdsTouchedByTools([{ tool: 'wharttest__ui_case_generate', output: JSON.stringify({ ok: false }) }]),
    [UI_AUTOMATION_PLUGIN_ID],
  );
  // 非插件写工具不触发；空列表 / 缺参安全
  assert.deepEqual(pluginIdsTouchedByTools([{ name: 'wharttest__requirement_view', status: 'running' }]), []);
  assert.deepEqual(pluginIdsTouchedByTools([{ name: OTHER, status: 'running' }]), []);
  assert.deepEqual(pluginIdsTouchedByTools([]), []);
  assert.deepEqual(pluginIdsTouchedByTools(undefined), []);
  // 混合批次去重且顺序稳定
  assert.deepEqual(
    pluginIdsTouchedByTools([
      { name: 'wharttest__test_case_update', status: 'done' },
      { name: 'wharttest__requirement_generate', status: 'running' },
      { name: 'wharttest__requirement_generate', status: 'done' },
    ]),
    [TEST_CASES_PLUGIN_ID, REQUIREMENTS_PLUGIN_ID, API_TESTING_PLUGIN_ID],
  );
});

test('pluginIdsChangedByTools maps each domain write tool to its plugin', () => {
  // 测试用例：生成（轮询编排，done 即整单落库）与更新
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__test_case_generate', status: 'done' }]),
    [TEST_CASES_PLUGIN_ID],
  );
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__test_case_update', status: 'done' }]),
    [TEST_CASES_PLUGIN_ID],
  );
  // 接口测试与 UI 自动化的生成 / 执行编排
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__api_testing_generate', status: 'done' }]),
    [API_TESTING_PLUGIN_ID],
  );
  // 接口测试批量导入接口定义：阻塞到落库才 done，同样要唤醒接口测试页重拉；失败（ok:false）不触发。
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__api_testing_import_apis', status: 'done' }]),
    [API_TESTING_PLUGIN_ID],
  );
  assert.deepEqual(
    pluginIdsChangedByTools([
      { name: 'wharttest__api_testing_import_apis', status: 'done', output: JSON.stringify({ ok: false }) },
    ]),
    [],
  );
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__ui_case_generate', status: 'done' }]),
    [UI_AUTOMATION_PLUGIN_ID],
  );
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__ui_run_start', status: 'done' }]),
    [UI_AUTOMATION_PLUGIN_ID],
  );
  // UI 自动化里不落数据的工具不触发（t-1209 纯生成 / 浏览器探索会话）
  assert.deepEqual(pluginIdsChangedByTools([{ name: 'wharttest__ui_goal_suggest', status: 'done' }]), []);
  assert.deepEqual(pluginIdsChangedByTools([{ name: 'wharttest__ui_locator_suggest', status: 'done' }]), []);
  assert.deepEqual(pluginIdsChangedByTools([{ name: 'wharttest__ui_browser_open', status: 'done' }]), []);
  // 失败 / 未完成不触发；混合批次去重且按固定顺序
  assert.deepEqual(pluginIdsChangedByTools([{ name: 'wharttest__ui_case_edit', status: 'running' }]), []);
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__ui_case_edit', status: 'done', output: JSON.stringify({ ok: false }) }]),
    [],
  );
  assert.deepEqual(
    pluginIdsChangedByTools([
      { name: 'wharttest__ui_case_generate', status: 'done' },
      { name: 'wharttest__requirement_edit', status: 'done' },
      { name: 'wharttest__requirement_edit', status: 'done' },
      { name: 'wharttest__test_case_update', status: 'done' },
    ]),
    [UI_AUTOMATION_PLUGIN_ID, REQUIREMENTS_PLUGIN_ID, TEST_CASES_PLUGIN_ID, API_TESTING_PLUGIN_ID],
    '混合批次按调用顺序首次出现去重派发（同一工具的多个消费方保持映射内顺序）',
  );
  assert.deepEqual(pluginIdsChangedByTools([]), []);
  assert.deepEqual(pluginIdsChangedByTools(undefined), []);
});

test('requirement writes notify the requirement plugin plus both coords consumers (test-cases, api-testing)', () => {
  assert.equal(TEST_CASES_PLUGIN_ID, 'com.wharttest.test-cases');
  assert.equal(API_TESTING_PLUGIN_ID, 'com.wharttest.api-testing');
  // 需求写工具落库后，需求插件与两个把需求坐标带页内缓存的消费方都要收到通知
  // （测试用例需求树、接口测试的需求坐标）。
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__requirement_generate', status: 'done' }]),
    [REQUIREMENTS_PLUGIN_ID, TEST_CASES_PLUGIN_ID, API_TESTING_PLUGIN_ID],
  );
  // 删除（WHTEST-2503）同在名单：被删需求要从消费方的需求树 / 坐标里消失；失败（ok:false）不触发。
  assert.deepEqual(
    pluginIdsChangedByTools([{ name: 'wharttest__requirement_delete', status: 'done' }]),
    [REQUIREMENTS_PLUGIN_ID, TEST_CASES_PLUGIN_ID, API_TESTING_PLUGIN_ID],
  );
  assert.deepEqual(
    pluginIdsChangedByTools([
      { name: 'wharttest__requirement_delete', status: 'done', output: JSON.stringify({ ok: false }) },
    ]),
    [],
  );
});

test('server job write tools reach the plugin page through the live channel (no stream subscriber needed)', () => {
  // 服务端 AI 任务回合里的写工具（create_test_case 等）不在上面的名单里，任务回合也没有浏览器
  // 订阅那条流：服务端经 /api/v1/chat/events 投 plugin_data_changed，实时通道在这里转派。
  assert.equal(
    pluginDataChangedTarget({ type: 'plugin_data_changed', pluginId: ` ${TEST_CASES_PLUGIN_ID} ` }),
    TEST_CASES_PLUGIN_ID,
    '只认 plugin_data_changed，插件 id 去空白',
  );
  assert.equal(pluginDataChangedTarget({ type: 'unread_updated', pluginId: TEST_CASES_PLUGIN_ID }), null);
  assert.equal(pluginDataChangedTarget({ type: 'plugin_data_changed' }), null, '没带插件 id 的事件丢弃');
  assert.equal(pluginDataChangedTarget({ type: 'plugin_data_changed', pluginId: '  ' }), null);

  const live = fs.readFileSync(liveStreamPath, 'utf8');
  assert.match(live, /pluginDataChangedTarget\(evt\)/, '实时通道按事件类型取目标插件');
  assert.match(live, /schedulePluginDataChanged\(changedPlugin, 'ai_job_tool'\)/, '经合并入口派发，reason=ai_job_tool');

  const iframe = fs.readFileSync(iframePath, 'utf8');
  assert.match(iframe, /params\.drawerOnly === true/, 'host.openChatSession 支持 drawerOnly：抽屉不可用时不跳页');
});

test('schedulePluginDataChanged: the first event fires at once, the rest of a burst collapse into one trailing dispatch', async () => {
  // 任务回合里模型常常一两秒内连着写好几条：逐条唤醒会让插件页连着重拉好几遍。
  installWindowWithTimers();
  try {
    const seen: string[] = [];
    const other: string[] = [];
    const off = onPluginDataChanged(TEST_CASES_PLUGIN_ID, (p) => seen.push(p.reason));
    const offOther = onPluginDataChanged(API_TESTING_PLUGIN_ID, (p) => other.push(p.reason));
    schedulePluginDataChanged(TEST_CASES_PLUGIN_ID, 'r1');
    schedulePluginDataChanged(TEST_CASES_PLUGIN_ID, 'r2');
    schedulePluginDataChanged(TEST_CASES_PLUGIN_ID, 'r3');
    schedulePluginDataChanged('', 'ignored');
    schedulePluginDataChanged(API_TESTING_PLUGIN_ID, 'o1');
    assert.deepEqual(seen, ['r1'], '窗口内第一条立即派发，其后的先合并');
    assert.deepEqual(other, ['o1'], '不同插件各走各的窗口');

    await sleep(PLUGIN_DATA_CHANGED_COALESCE_MS + 80);
    assert.deepEqual(seen, ['r1', 'r3'], '窗口结束时补派这一串里的最后一次');
    assert.deepEqual(other, ['o1'], '窗口内没有后续就不补派');

    // 窗口已过：下一条重新立即派发。
    schedulePluginDataChanged(TEST_CASES_PLUGIN_ID, 'r4');
    assert.deepEqual(seen, ['r1', 'r3', 'r4']);
    await sleep(PLUGIN_DATA_CHANGED_COALESCE_MS + 80);
    assert.deepEqual(seen, ['r1', 'r3', 'r4']);
    off();
    offOther();
  } finally {
    removeWindow();
  }
});

test('write tool list matches requirement_tools.py REQUIREMENT_WRITE_TOOL_NAMES exactly', () => {
  const py = fs.readFileSync(pythonPath, "utf8");
  const literals = new Map<string, string>();
  for (const m of py.matchAll(/^\s*(REQUIREMENT_[A-Z_]+_TOOL_NAME)\s*=\s*"([^"]+)"/gm)) {
    literals.set(m[1], m[2]);
  }
  assert.ok(literals.size > 0, 'python 常量解析非空');
  const block = py.match(/REQUIREMENT_WRITE_TOOL_NAMES:\s*frozenset\[str\]\s*=\s*frozenset\(\s*\{([^}]*)\}/s);
  assert.ok(block, 'python 侧写工具集合存在');
  const pyNames = [...block![1].matchAll(/(REQUIREMENT_[A-Z_]+_TOOL_NAME)/g)]
    .map((m) => literals.get(m[1]))
    .filter((n): n is string => Boolean(n));
  assert.deepEqual(
    [...REQUIREMENT_WRITE_TOOL_NAMES].sort(),
    [...new Set(pyNames)].sort(),
    "宿主名单必须与 python REQUIREMENT_WRITE_TOOL_NAMES 完全一致",
  );
});

test('write tool list matches test_case_tools.py TEST_CASE_WRITE_TOOL_NAMES exactly', () => {
  const py = fs.readFileSync(
    path.resolve(dir, '../../../packages/ai/src/wharttest_ai/test_case_tools.py'),
    'utf8',
  );
  const literals = new Map<string, string>();
  for (const m of py.matchAll(/^\s*(TEST_CASE_[A-Z_]+_TOOL_NAME)\s*=\s*"([^"]+)"/gm)) {
    literals.set(m[1], m[2]);
  }
  assert.ok(literals.size > 0, 'python 常量解析非空');
  const block = py.match(/TEST_CASE_WRITE_TOOL_NAMES:\s*frozenset\[str\]\s*=\s*frozenset\(\s*\{([^}]*)\}/s);
  assert.ok(block, 'python 侧写工具集合存在');
  const pyNames = [...block![1].matchAll(/(TEST_CASE_[A-Z_]+_TOOL_NAME)/g)]
    .map((m) => literals.get(m[1]))
    .filter((n): n is string => Boolean(n));
  assert.deepEqual(
    [...TEST_CASE_WRITE_TOOL_NAMES].sort(),
    [...new Set(pyNames)].sort(),
    '宿主名单必须与 python TEST_CASE_WRITE_TOOL_NAMES 完全一致',
  );
});

test('write tool list matches api_testing_tools.py API_TESTING_WRITE_TOOL_NAMES exactly', () => {
  const py = fs.readFileSync(
    path.resolve(dir, '../../../packages/ai/src/wharttest_ai/api_testing_tools.py'),
    'utf8',
  );
  const literals = new Map<string, string>();
  for (const m of py.matchAll(/^\s*(API_TESTING_[A-Z_]+_TOOL_NAME)\s*=\s*"([^"]+)"/gm)) {
    literals.set(m[1], m[2]);
  }
  assert.ok(literals.size > 0, 'python 常量解析非空');
  const block = py.match(/API_TESTING_WRITE_TOOL_NAMES:\s*frozenset\[str\]\s*=\s*frozenset\(\s*\{([^}]*)\}/s);
  assert.ok(block, 'python 侧写工具集合存在');
  const pyNames = [...block![1].matchAll(/(API_TESTING_[A-Z_]+_TOOL_NAME)/g)]
    .map((m) => literals.get(m[1]))
    .filter((n): n is string => Boolean(n));
  assert.deepEqual(
    [...API_TESTING_WRITE_TOOL_NAMES].sort(),
    [...new Set(pyNames)].sort(),
    '宿主名单必须与 python API_TESTING_WRITE_TOOL_NAMES 完全一致',
  );
});

test('write tool list is the data-landing subset of ui_automation_tools.py UI_AUTOMATION_WRITE_TOOL_NAMES', () => {
  // 写集里混着从 ui_browser_tools.py import 的 UI_BROWSER_* 常量，字面量要从两个文件解析。
  const pyFiles = [
    path.resolve(dir, '../../../packages/ai/src/wharttest_ai/ui_automation_tools.py'),
    path.resolve(dir, '../../../packages/ai/src/wharttest_ai/ui_browser_tools.py'),
  ];
  const literals = new Map<string, string>();
  for (const file of pyFiles) {
    const py = fs.readFileSync(file, 'utf8');
    for (const m of py.matchAll(/^\s*(UI_[A-Z_]+_TOOL_NAME)\s*=\s*"([^"]+)"/gm)) {
      literals.set(m[1], m[2]);
    }
  }
  assert.ok(literals.size > 0, 'python 常量解析非空');
  const py = fs.readFileSync(pyFiles[0], 'utf8');
  const block = py.match(/UI_AUTOMATION_WRITE_TOOL_NAMES:\s*frozenset\[str\]\s*=\s*frozenset\(\s*\{([^}]*)\}/s);
  assert.ok(block, 'python 侧写工具集合存在');
  const pyNames = new Set(
    [...block![1].matchAll(/(UI_[A-Z_]+_TOOL_NAME)/g)]
      .map((m) => literals.get(m[1]))
      .filter((n): n is string => Boolean(n)),
  );
  // 宿主名单 = python 审批写集 − 不落页面数据的三个工具（t-1209 纯生成 / 浏览器探索会话）。
  // 排除名单若在 python 侧改名或移出写集，这里立即失败提醒同步。
  const excluded = ['wharttest__ui_goal_suggest', 'wharttest__ui_locator_suggest', 'wharttest__ui_browser_open'];
  for (const name of excluded) {
    assert.ok(pyNames.has(name), `排除名单里的 ${name} 应仍在 python 审批写集中（改名了就同步本测试与名单注释）`);
  }
  const expected = [...pyNames].filter((name) => !excluded.includes(name));
  assert.deepEqual(
    [...UI_AUTOMATION_WRITE_TOOL_NAMES].sort(),
    expected.sort(),
    '宿主名单必须等于 python UI_AUTOMATION_WRITE_TOOL_NAMES 去掉三个不落数据的工具',
  );
});