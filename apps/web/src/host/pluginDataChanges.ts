/**
 * AI 工具写插件数据 → 插件页自动刷新（t-1174 / WHTEST-2274，零依赖叶子模块）。
 *
 * AI 对话里的插件域写工具把数据落库后，ChatStreamStore 在窗口上派 `wh:plugin-data-changed`
 * （detail `{ pluginId, reason }`）；PluginIframe 订到属于自己 pluginId 的事件后经 T2 桥推
 * `host.dataChanged` 给插件，插件收到后静默重拉自己的列表（不打扰、不弹消息）。触发套路与
 * 插件装卸的 `wh:pluginschange`（tool done → document 事件 → composition 刷新）同构，只是
 * 目标从宿主 composition 换成了单个插件的 iframe。
 *
 * 覆盖面：需求、测试用例、接口测试、UI 自动化四个插件的对话写工具（生成编排工具落定即
 * 派发；轮询型生成工具自身等到落库完成才 done，一次派发就是正确时机）。跨插件数据源按
 * 消费方缓存补通知：需求是测试用例与接口测试的关联数据源（两边的需求坐标都带页内缓存），
 * 需求写工具同时通知这两个消费方丢缓存重拉。
 *
 * 全部 fail-quiet：没有 window（SSR / node 测试环境）时派发返回 false、订阅返回空退订函数。
 */

export const PLUGIN_DATA_CHANGED_EVENT = 'wh:plugin-data-changed';
/** 需求管理插件的固定 id（bundled-plugins/requirements 的清单 pluginId）。 */
export const REQUIREMENTS_PLUGIN_ID = 'com.wharttest.requirements';
/**
 * 测试用例插件的固定 id（bundled-plugins/test-cases 的清单 pluginId）。
 *
 * 需求写工具落库后，除了通知需求插件本身，还要通知把它当数据源的测试用例插件：
 * 它左侧需求树的需求坐标（changeTag / 归档态 / 文档模块归属）经 requirements.coords@1
 * 解析后带页内缓存，不刷新就一直显示旧值。消费方收到事件后自行静默重拉。
 */
export const TEST_CASES_PLUGIN_ID = 'com.wharttest.test-cases';
/** 接口测试插件的固定 id（bundled-plugins/api-testing 的清单 pluginId）。 */
export const API_TESTING_PLUGIN_ID = 'com.wharttest.api-testing';
/** UI 自动化插件的固定 id（bundled-plugins/ui-automation 的清单 pluginId）。 */
export const UI_AUTOMATION_PLUGIN_ID = 'com.wharttest.ui-automation';

/**
 * 会改动需求插件数据的写工具名单。
 *
 * 必须与 packages/ai/src/wharttest_ai/requirement_tools.py 的 REQUIREMENT_WRITE_TOOL_NAMES
 * 保持完全一致（十一个需求工具里的九个写工具；view / review_view 只读，不触发刷新）。
 * 两侧漂移的后果：AI 落库后需求插件页不再自动刷新，用户必须手动刷新才能看到新需求；
 * 改动名单时两侧必须同步改。
 *
 * 命中后派发给三个 pluginId：需求插件本身，加上两个把需求当数据源、坐标带页内缓存的消费方
 * （测试用例插件的需求树、接口测试插件的需求坐标）。
 */
export const REQUIREMENT_WRITE_TOOL_NAMES: ReadonlySet<string> = new Set([
  'wharttest__requirement_generate',
  'wharttest__requirement_edit',
  'wharttest__requirement_delete',
  'wharttest__requirement_review_generate',
  'wharttest__requirement_code_compare',
  'wharttest__requirement_diff_analysis',
  'wharttest__requirement_commit_impact',
  'wharttest__requirement_doc_dedupe',
  'wharttest__requirement_code_doc',
]);

/**
 * 测试用例插件自己的写工具名单。
 *
 * 必须与 packages/ai/src/wharttest_ai/test_case_tools.py 的 TEST_CASE_WRITE_TOOL_NAMES
 * 保持完全一致（generate 是轮询型生成编排工具、落库完成才 done；update 改单条用例）。
 * 两侧漂移的后果同上：对话生成完用例，测试用例列表不刷新（WHTEST-2274）。
 */
export const TEST_CASE_WRITE_TOOL_NAMES: ReadonlySet<string> = new Set([
  'wharttest__test_case_generate',
  'wharttest__test_case_update',
]);

/**
 * 接口测试插件的写工具名单。
 *
 * 必须与 packages/ai/src/wharttest_ai/api_testing_tools.py 的 API_TESTING_WRITE_TOOL_NAMES
 * 保持完全一致（api_testing_generate 创建 aiJobs 任务并轮询至全部批次落库才 done，
 * 一次派发覆盖整单生成；api_testing_import_apis 阻塞到批量导入落库才返回）。
 * 两侧漂移的后果同上：对话里导入完接口，接口测试列表不刷新。
 */
export const API_TESTING_WRITE_TOOL_NAMES: ReadonlySet<string> = new Set([
  'wharttest__api_testing_generate',
  'wharttest__api_testing_import_apis',
]);

/**
 * UI 自动化插件的写工具名单（数据落库子集）。
 *
 * 取自 packages/ai/src/wharttest_ai/ui_automation_tools.py 的 UI_AUTOMATION_WRITE_TOOL_NAMES
 * 并去掉三个不落页面数据的工具：ui_goal_suggest / ui_locator_suggest 是 t-1209 的纯生成
 * 工具（生成文本回填页面占位，不落库）、ui_browser_open 只开浏览器探索会话；ui_browser_save_case
 * 会把探索成果落成用例，保留。审批写集与落库集的口径差异见 ui_automation_tools.py 注释。
 * 两侧漂移的后果同上。
 */
export const UI_AUTOMATION_WRITE_TOOL_NAMES: ReadonlySet<string> = new Set([
  'wharttest__ui_case_generate',
  'wharttest__ui_case_repair',
  'wharttest__ui_locator_fix',
  'wharttest__ui_case_edit',
  'wharttest__ui_run_start',
  'wharttest__ui_run_cancel',
  'wharttest__ui_goal_run',
  'wharttest__ui_goal_generate',
  'wharttest__ui_suite_save',
  'wharttest__ui_case_duplicate',
  'wharttest__ui_browser_save_case',
]);

/**
 * 工具名 → 应通知的 pluginId 列表（派发方按调用顺序首次出现去重）。
 * 名单改动必须与 packages/ai 对应 *_WRITE_TOOL_NAMES 同步（各名单注释里的纪律）。
 */
const TOOL_PLUGIN_TARGETS: ReadonlyMap<string, readonly string[]> = new Map([
  ...[...REQUIREMENT_WRITE_TOOL_NAMES].map(
    (name): readonly [string, readonly string[]] => [
      name,
      [REQUIREMENTS_PLUGIN_ID, TEST_CASES_PLUGIN_ID, API_TESTING_PLUGIN_ID],
    ],
  ),
  ...[...TEST_CASE_WRITE_TOOL_NAMES].map((name): readonly [string, readonly string[]] => [name, [TEST_CASES_PLUGIN_ID]]),
  ...[...API_TESTING_WRITE_TOOL_NAMES].map((name): readonly [string, readonly string[]] => [name, [API_TESTING_PLUGIN_ID]]),
  ...[...UI_AUTOMATION_WRITE_TOOL_NAMES].map((name): readonly [string, readonly string[]] => [name, [UI_AUTOMATION_PLUGIN_ID]]),
]);

/** 判定用的最小工具调用形状（ChatToolCall 的子集），避免依赖页面类型。 */
export interface PluginDataChangeToolCall {
  name?: string;
  tool?: string;
  status?: string;
  output?: string;
}

/**
 * 单个写工具调用是否按成功落定（写法对齐 hasPluginLifecycleChange）：
 * status 为空或 'done' + output 缺省视为成功 + output 能解析成 JSON 且 ok !== false。
 */
function isSettledSuccessfulCall(call: PluginDataChangeToolCall): boolean {
  if (call.status && call.status !== 'done') return false;
  if (!call.output) return true;
  try {
    const parsed = JSON.parse(call.output) as { ok?: boolean };
    return parsed.ok !== false;
  } catch {
    return true;
  }
}

/**
 * 工具调用列表里是否有成功完成的需求写工具（写法对齐 hasPluginLifecycleChange）：
 * 名单命中 + status 为空或 'done' + output 能解析成 JSON 且 ok !== false。
 */
export function hasRequirementDataChange(calls?: PluginDataChangeToolCall[]): boolean {
  if (!calls || calls.length === 0) return false;
  return calls.some(
    (call) =>
      Boolean(call.tool || call.name) &&
      REQUIREMENT_WRITE_TOOL_NAMES.has(String(call.tool || call.name)) &&
      isSettledSuccessfulCall(call),
  );
}

/**
 * 一批工具调用落定后应通知的插件 id（WHTEST-2274 统一派发入口）：
 * 名单（TOOL_PLUGIN_TARGETS）命中 + 调用成功落定才算，返回去重后的 pluginId，固定顺序。
 * 聊天流侧每轮工具落定调一次，对返回的每个 id 派发 PLUGIN_DATA_CHANGED_EVENT。
 */
export function pluginIdsChangedByTools(calls?: PluginDataChangeToolCall[]): string[] {
  const out: string[] = [];
  if (!calls || calls.length === 0) return out;
  for (const call of calls) {
    const key = call.tool || call.name;
    if (!key) continue;
    const targets = TOOL_PLUGIN_TARGETS.get(key);
    if (!targets || !isSettledSuccessfulCall(call)) continue;
    for (const id of targets) if (!out.includes(id)) out.push(id);
  }
  return out;
}

/**
 * 工具调用列表里触达过插件写工具的 pluginId（去重、固定顺序）：不问成功与否——
 * 失败 / 被中断的写工具同样要让插件页醒来对账（WHTEST-2396/2399/2403：对话被停止后，
 * 页面占位行的终态只有等一次唤醒信号 + 服务端工具回写才能及时收敛，不能干等 20 秒轮询）。
 */
export function pluginIdsTouchedByTools(calls?: PluginDataChangeToolCall[]): string[] {
  const out: string[] = [];
  if (!calls || calls.length === 0) return out;
  for (const call of calls) {
    const key = call.tool || call.name;
    if (!key) continue;
    const targets = TOOL_PLUGIN_TARGETS.get(key);
    if (!targets) continue;
    for (const id of targets) if (!out.includes(id)) out.push(id);
  }
  return out;
}

/** 派发宿主窗口事件（PluginIframe 订阅后经桥转发给对应插件）；没有 window 时返回 false。 */
export function dispatchPluginDataChanged(pluginId: string, reason: string): boolean {
  if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') return false;
  return window.dispatchEvent(new CustomEvent(PLUGIN_DATA_CHANGED_EVENT, {
    detail: { pluginId, reason },
  }));
}

/**
 * 服务端实时通道（`/api/v1/chat/events` 的 `plugin_data_changed`）的合并窗口（毫秒）。
 * 服务端 AI 任务回合里模型常常一两秒内连着写好几条，逐条唤醒会让插件页连着重拉好几遍。
 */
export const PLUGIN_DATA_CHANGED_COALESCE_MS = 400;
const coalescedDataChanges = new Map<string, { timer: number; trailingReason: string }>();

/**
 * 经服务端实时通道到达的数据变化：同一个插件可能连着来一串（任务回合逐条落库）——第一条立即
 * 派发，窗口内其后的合并成窗口结束时的一次：每个插件最多约每窗口重拉一次，又不丢最后一次。
 * 没有（完整的）window（SSR / Node 测试环境）时不合并，直接派发。
 */
export function schedulePluginDataChanged(pluginId: string, reason: string): void {
  const clean = String(pluginId || '').trim();
  if (!clean) return;
  if (typeof window === 'undefined' || typeof window.setTimeout !== 'function') {
    dispatchPluginDataChanged(clean, reason);
    return;
  }
  const open = coalescedDataChanges.get(clean);
  if (open) {
    open.trailingReason = reason;
    return;
  }
  const entry = { timer: 0, trailingReason: '' };
  // 先占位再派发：派发是同步的，监听方若在同一拍里又触发一条，要落进这个窗口而不是另开一个。
  coalescedDataChanges.set(clean, entry);
  dispatchPluginDataChanged(clean, reason);
  entry.timer = window.setTimeout(() => {
    coalescedDataChanges.delete(clean);
    if (entry.trailingReason) dispatchPluginDataChanged(clean, entry.trailingReason);
  }, PLUGIN_DATA_CHANGED_COALESCE_MS);
}

/** 订阅数据变化事件，只把匹配 pluginId 的回调出去；返回退订函数。 */
export function onPluginDataChanged(
  pluginId: string,
  cb: (payload: { pluginId: string; reason: string }) => void,
): () => void {
  if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
    return () => {};
  }
  const handler = (event: Event): void => {
    const detail = (event as CustomEvent<{ pluginId?: string; reason?: string }>).detail;
    if (!detail || detail.pluginId !== pluginId) return;
    cb({ pluginId: String(detail.pluginId || ''), reason: String(detail.reason || '') });
  };
  window.addEventListener(PLUGIN_DATA_CHANGED_EVENT, handler);
  return () => {
    window.removeEventListener(PLUGIN_DATA_CHANGED_EVENT, handler);
  };
}
