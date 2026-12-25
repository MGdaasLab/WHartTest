import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  createSopNameResolver,
  guideFootLabel,
  hasWorkflowSopWriteChange,
  resolveGuideName,
  visibleToolCalls,
} from '../src/pages/chat/chatSopGuide.ts';
import {
  END_NODE_ID,
  MAX_ZOOM,
  MIN_ZOOM,
  START_NODE_ID,
  STEP_NODE_SIZE,
  TERMINAL_NODE_SIZE,
  buildEdgeGeometry,
  clampZoom,
  computeCanvasAutoLayout,
  computeFitViewport,
} from '../src/pages/settings/panes/sops/WorkflowSopsCanvas.model.ts';

const WEB_SRC = path.resolve(import.meta.dirname, '..', 'src');

/** 流程 SOP「参考 / 地图」改造涉及的前端文件（片 B 写域 + 组长扩展的接线文件）。 */
const GUIDE_SCOPE = [
  'pages/settings/panes/sops/WorkflowSopsPane.tsx',
  'pages/settings/panes/sops/WorkflowSopsCanvas.tsx',
  'pages/settings/panes/sops/WorkflowSopsCanvas.model.ts',
  'pages/settings/panes/sops/WorkflowSopsPane.css',
  'pages/settings/panes/sops/WorkflowSops.api.ts',
  'pages/chat/chatSopGuide.ts',
  'pages/chat/ChatConfigPopover.tsx',
  'pages/chat/ChatConfigPopover.css',
  'pages/chat/ChatPage.tsx',
  'pages/chat/ChatPage.composer.tsx',
  'pages/chat/ChatPage.messages.tsx',
  'pages/chat/ChatPage.types.ts',
  'pages/chat/ChatPage.api.ts',
  'pages/security/LlmLogs.model.ts',
  'host/quickchat/QuickChatWidget.tsx',
  'host/quickchat/QuickChatWidget.copy.ts',
  'host/quickchat/QuickChatWidget.composer.tsx',
  'host/quickchat/QuickChatWidget.messages.tsx',
];

function read(rel: string): string {
  return fs.readFileSync(path.join(WEB_SRC, rel), 'utf8');
}

test('routes, i18n, and NavIcon replace settings-teams with settings-sops cleanly', () => {
  const routes = read('routes.ts');
  const i18n = read('host/i18n.ts');
  const navIcon = read('host/NavIcon.tsx');

  assert.ok(routes.includes("id: 'settings-sops'"));
  assert.ok(routes.includes("path: '/settings/sops'"));
  assert.ok(routes.includes("contract: 'settings.sops@1'"));
  assert.ok(!routes.includes('settings-teams'));

  assert.ok(i18n.includes("'settings-sops': 'Workflows'"));
  assert.ok(!i18n.includes('settings-teams'));

  assert.ok(navIcon.includes("'settings-sops':"));
  assert.ok(!navIcon.includes('settings-teams'));
});

test('WorkflowSopsPane presents SOP as a guide: suggested tools + optional self-check, no model / gate / attempts', () => {
  const pane = read('pages/settings/panes/sops/WorkflowSopsPane.tsx');
  const canvas = read('pages/settings/panes/sops/WorkflowSopsCanvas.tsx');
  const api = read('pages/settings/panes/sops/WorkflowSops.api.ts');
  const css = read('pages/settings/panes/sops/WorkflowSopsPane.css');

  // 语义表单与单选分组保留
  // search 地标：过滤栏用统一的 AppSearch——组件外层渲染语义 <search> 元素（隐式 search 地标，输入框带 aria-label）。
  // 不把外层 div 再换成 <search>：会与 AppSearch 内部的 <search> 嵌套（嵌套地标有害），改为锁定组件契约。
  assert.ok(pane.includes('<AppSearch'), 'Filter bar should use the semantic <search> landmark via AppSearch');
  assert.ok(
    read('components/search/Search.tsx').includes('<search'),
    'AppSearch must render a semantic <search> landmark',
  );
  assert.ok(pane.includes('id="sop-detail-form"'), 'Detail editor should use semantic <form>');
  assert.ok(pane.includes('id="sop-step-form"'), 'Step modal should use semantic <form>');
  assert.ok(pane.includes('<fieldset'), 'Mutually exclusive toolAccess choices should group in <fieldset>');
  assert.ok(pane.includes('<legend'), 'Fieldset must include <legend>');
  assert.ok(pane.includes('<Radio'), '3-option toolAccess should render visible AntD radios');
  assert.ok(pane.includes('<AppDialog'), 'Dialogs must reuse AppDialog');
  // WHTEST-1493：prettier 双引号后改引号无关的匹配（插槽仍必须暴露 sops scope）。
  assert.match(pane, /contextData=\{\{\s*scope:\s*['"]sops['"]\s*\}\}/, 'Settings plugin slot must expose sops scope');

  // 步骤弹窗：「工具权限」→「建议工具」三档；「验收标准」→ 可选「自检要点」
  // WHTEST-1493：prettier 双引号后以下文案断言统一改引号无关。
  assert.match(pane, /toolAccessLegend:\s*['"]建议工具['"]/);
  assert.match(pane, /toolAccessLegend:\s*['"]Suggested tools['"]/);
  for (const [key, label] of [["none", "仅文本"], ["readonly", "只读工具"], ["full", "全部工具"]]) {
    assert.match(pane, new RegExp(`${key}:\\s*['"]${label}['"]`), `missing zh tool label ${key}`);
  }
  for (const [key, label] of [["none", "Text only"], ["readonly", "Read-only tools"], ["full", "All tools"]]) {
    assert.match(pane, new RegExp(`${key}:\\s*['"]${label}['"]`), `missing en tool label ${key}`);
  }
  assert.match(pane, /selfCheckLabel:\s*['"]自检要点['"]/);
  assert.match(pane, /selfCheckPlaceholder:\s*['"]这一步完成后自查什么['"]/);
  assert.match(pane, /selfCheckLabel:\s*['"]Self-check['"]/);
  assert.ok(pane.includes('id="sop-self-check"'));

  // 硬流程残留全部移除：步骤专用模型 / 自动验收门禁 / 验收标准 / 最大尝试次数 / 默认执行模型
  for (const legacy of [
    '专用模型',
    '验收门禁',
    '验收标准',
    '尝试次数',
    '默认执行模型',
    'sop-default-model',
    'sop-step-model',
    'role="switch"',
    'ATTEMPT_OPTIONS',
  ]) {
    assert.ok(!pane.includes(legacy), `WorkflowSopsPane should not contain "${legacy}"`);
  }
  assert.ok(!api.includes('fetchChatModelsForSops'), 'SOP pane no longer needs the model pool');
  assert.ok(!css.includes('.sops-switch-btn') && !css.includes('.sops-verify-box'));

  // 步骤节点：有自检要点才显示「含自检」徽标（不再是「验收 · 最多 N 次」）
  assert.match(pane, /selfCheckBadge:\s*['"]含自检['"]/);
  assert.ok(pane.includes('hasSelfCheck={hasSelfCheck}'));
  assert.ok(canvas.includes('hasSelfCheck(step)'));
  assert.ok(canvas.includes('{selfChecked ? ('));
  assert.ok(!pane.includes('verifyBadge'));
  assert.ok(!canvas.includes('verifyBadge'));

  // 接口字段不变：modelId / maxAttempts / verifyEnabled 仍在类型里，只是后端不再读取
  assert.ok(api.includes('modelId: string | null;'));
  assert.ok(api.includes('verifyEnabled: boolean;'));
  assert.ok(api.includes('maxAttempts: number;'));

  // Strict theme token check
  assert.doesNotMatch(
    css,
    /#[0-9a-fA-F]{3,8}\b/,
    'WorkflowSopsPane.css must use _theme.scss design tokens instead of hardcoded hex colors',
  );
});

test('ChatConfigPopover removes SOP switch and workflow picker so config stays minimal (model + reasoning)', () => {
  const popover = read('pages/chat/ChatConfigPopover.tsx');
  const css = read('pages/chat/ChatConfigPopover.css');

  assert.ok(!popover.includes('role="switch"'), 'sopMode switch must be removed');
  assert.ok(!popover.includes('onSopModeChange'), 'onSopModeChange prop must be removed');
  assert.ok(!popover.includes('onSopIdChange'), 'workflow picker must be removed');
  assert.ok(!popover.includes('指定流程'), 'workflow picker label must be removed');
  assert.ok(!popover.includes('自动匹配（推荐）'), 'auto-match row must be removed');
  assert.ok(!popover.includes('qc-config-hint'), 'workflow hint must be removed');
  assert.ok(!css.includes('.qc-config-switch'), 'dead switch styles must be removed');
  assert.ok(!css.includes('.qc-config-hint'), 'dead hint styles must be removed');

  // 旧「按流程 SOP 执行 / 执行流程」文案已从组件契约与调用方彻底移除
  assert.doesNotMatch(popover, /labels\.(sopMode|sop|selectSop)\b/);
  assert.ok(!popover.includes('teamMode'));
});

test('CommandPalette shows no SOP badge on session rows (WHTEST-2575)', () => {
  const palette = read('host/CommandPalette.tsx');

  // 普通会话一律开启流程参考，按 sopMode 挂的「SOP」徽标每行都亮、没有区分度：会话条目不再读它
  assert.ok(!palette.includes('sess.sopMode'), 'session hits must not drive a SOP badge');

  // 「AI 资源」节里的流程条目仍按资源类型挂徽标（与模型 / MCP / Skill 同一套）
  assert.ok(palette.includes('badge: sop.isDefault ? t.defaultBadge : t.sopBadge'));
});

test('ChatPage and QuickChatWidget always enable SOP auto-match on all normal sessions', () => {
  const chatPage = read('pages/chat/ChatPage.tsx');
  const chatComposer = read('pages/chat/ChatPage.composer.tsx');
  const messages = read('pages/chat/ChatPage.messages.tsx');
  const chatApi = read('pages/chat/ChatPage.api.ts');
  const quickChat = read('host/quickchat/QuickChatWidget.tsx');
  const quickCopy = read('host/quickchat/QuickChatWidget.copy.ts');
  const quickComposer = read('host/quickchat/QuickChatWidget.composer.tsx');

  for (const [name, src] of [
    ['ChatPage.tsx', chatPage],
    ['QuickChatWidget.tsx', quickChat],
  ] as const) {
    // ① 不再有 sopMode 开关与手动指定 sopId，所有非插件开发会话默认开启并自动匹配
    assert.ok(!src.includes('setSopMode('), `${name}: sopMode toggle state must be removed`);
    assert.ok(!src.includes('selectedSopId'), `${name}: manual sopId state must be removed`);
    assert.ok(
      src.includes('sopMode: !effectiveBuilderMode') || src.includes('sopMode: !builderActive'),
      `${name}: all normal sessions must send sopMode: true`,
    );
    assert.ok(!src.includes('defaultSopId'), `${name}: must not fall back to the default SOP`);
    assert.ok(!src.includes('sops[0]?.id'), `${name}: must not fall back to the first SOP`);
    assert.ok(!src.includes('teamMode'));
  }

  // ③ 旧 labels（sopMode / sop / selectSop）从调用方清理
  for (const [name, src] of [
    ['ChatPage.composer.tsx', chatComposer],
    ['QuickChatWidget.copy.ts', quickCopy],
    ['QuickChatWidget.tsx', quickChat],
  ] as const) {
    assert.doesNotMatch(src, /^\s*sop(Mode)?: '/m, `${name}: stale SOP label copy`);
    assert.doesNotMatch(src, /selectSop/, `${name}: stale selectSop label`);
  }
  assert.ok(!quickCopy.includes('sopLabel'), 'QuickChatWidget.copy: stale sopLabel');
  assert.ok(chatApi.includes('useChatSops'));
  assert.ok(!chatApi.includes('defaultSopId'), 'useChatSops no longer ships a default SOP');

  // ⑤ 消息区不再自己拉流程列表：ChatPage 把 sops 作为 prop 传入
  assert.ok(chatPage.includes('<ChatMessages'));
  assert.match(chatPage, /<ChatMessages[\s\S]*?\bsops=\{sops\}/);
  assert.ok(!messages.includes('useChatSops('), 'ChatPage.messages must not refetch the SOP list');
  assert.ok(quickComposer.includes('<ChatConfigPopover'));
});

test('chatSopGuide: guide foot resolves sopId / usedSopId and drops sop_step cards', () => {
  const messages = read('pages/chat/ChatPage.messages.tsx');
  const types = read('pages/chat/ChatPage.types.ts');
  const quickMessages = read('host/quickchat/QuickChatWidget.messages.tsx');
  const leaf = read('pages/chat/chatSopGuide.ts');
  const llmLogs = read('pages/security/LlmLogs.model.ts');

  // 两处消息区共用同一叶子模块，不复制解析逻辑
  for (const [name, src] of [
    ['ChatPage.messages.tsx', messages],
    ['QuickChatWidget.messages.tsx', quickMessages],
  ] as const) {
    assert.ok(src.includes("from '../../pages/chat/chatSopGuide'") || src.includes("from './chatSopGuide'"), `${name}: should import the shared leaf`);
    assert.ok(src.includes('visibleToolCalls('), `${name}: should filter sop_step cards via the leaf`);
    assert.ok(src.includes('resolveGuideName('), `${name}: should resolve the guide foot via the leaf`);
    assert.ok(src.includes('guideFootLabel('), `${name}: should label the foot via the leaf`);
    assert.ok(!src.includes('sopLabel'), `${name}: old "流程 SOP" foot fallback must be gone`);
  }
  assert.ok(leaf.includes("call.kind !== 'sop_step'"));
  assert.ok(types.includes('usedSopId?: string;'));

  // 纯函数口径
  const resolve = createSopNameResolver(
    [
      { id: 'builtin-default', name: '内置默认流程', nameEn: 'Built-in Default', builtin: true },
      { id: 'review', name: '评审流程', nameEn: 'Review', builtin: false },
    ],
    'en',
  );
  assert.equal(resolve('builtin-default'), 'Built-in Default', 'en builtin prefers nameEn');
  assert.equal(resolve('review'), '评审流程', 'non-builtin keeps name');
  assert.equal(resolve('gone'), 'gone', 'unknown id falls back to the id itself');

  assert.equal(resolveGuideName({ sopMode: false, sopId: 'review' }, resolve), null);
  assert.equal(resolveGuideName({ sopMode: true }, resolve), null);
  assert.equal(resolveGuideName({ sopMode: true, sopId: 'review', sopName: '评审流程' }, resolve), '评审流程');
  assert.equal(resolveGuideName({ sopMode: true, sopId: 'review' }, resolve), '评审流程');
  assert.equal(resolveGuideName({ sopMode: true, usedSopId: 'builtin-default' }, resolve), 'Built-in Default');
  assert.equal(
    resolveGuideName({ sopMode: true, sopId: 'review', usedSopId: 'builtin-default' }, resolve),
    '评审流程',
    'explicit sopId wins over auto-matched usedSopId',
  );

  assert.deepEqual(
    visibleToolCalls([
      { name: 'SopStep', kind: 'sop_step' },
      { name: 'wharttest__sop_lookup', kind: 'tool' },
      { name: 'delegate', kind: 'subagent' },
      { name: 'plain' },
    ]).map((call) => call.name),
    ['wharttest__sop_lookup', 'delegate', 'plain'],
  );
  assert.deepEqual(visibleToolCalls(undefined), []);

  assert.equal(guideFootLabel('评审流程', 'zh'), '参考：评审流程');
  assert.equal(guideFootLabel('Review', 'en'), 'Guide: Review');

  // LLM 日志来源：历史 sop_step 保留，新增 sop_reference
  assert.ok(llmLogs.includes("sop_step: { zh: '流程步骤', en: 'SOP Step' }"));
  assert.ok(llmLogs.includes("sop_reference: { zh: '流程参考', en: 'Workflow guide' }"));
});

test('WorkflowSopsCanvas renders right-hand flow canvas and computes clean layout & edges', () => {
  const pane = read('pages/settings/panes/sops/WorkflowSopsPane.tsx');
  const canvas = read('pages/settings/panes/sops/WorkflowSopsCanvas.tsx');
  const css = read('pages/settings/panes/sops/WorkflowSopsPane.css');

  // 详情页右侧采用紧凑元信息栏 + 可折叠全局规范 + 交互画布
  assert.ok(pane.includes('<WorkflowSopsCanvas'));
  assert.ok(pane.includes('onAddStep={openCreateStep}'));
  assert.ok(pane.includes('nextSteps.splice(insertAt, 0, normalized)'));
  assert.ok(pane.includes('id="sop-instructions-drawer"'));

  // 画布包含起止节点、缩放/适应/整理工具条与连线 + 插入按钮
  for (const token of [
    'sops-canvas-shell',
    'sops-canvas-viewport',
    'sops-canvas-edges',
    'sops-edge-add',
    'sops-canvas-controls',
    'onWheel',
  ]) {
    assert.ok(canvas.includes(token), `WorkflowSopsCanvas should include ${token}`);
  }
  assert.ok(css.includes('.sops-canvas-viewport'));
  assert.ok(css.includes('.sops-edge-add'));

  // 单行布局（<= 4 步）与折行布局（> 4 步，每行 3 步）
  const rowLayout = computeCanvasAutoLayout(['s1', 's2', 's3']);
  assert.equal(rowLayout.s1.y, rowLayout.s2.y);
  assert.equal(rowLayout.s2.y, rowLayout.s3.y);
  assert.ok(rowLayout[START_NODE_ID].x < rowLayout.s1.x);
  assert.ok(rowLayout.s3.x < rowLayout[END_NODE_ID].x);

  const wrappedLayout = computeCanvasAutoLayout(['s1', 's2', 's3', 's4', 's5']);
  assert.equal(wrappedLayout.s4.x, wrappedLayout.s1.x, 'step 4 should wrap to col 0');
  assert.ok(wrappedLayout.s4.y > wrappedLayout.s1.y, 'step 4 should wrap to row 1');
  assert.ok(wrappedLayout[END_NODE_ID].x > wrappedLayout.s5.x);

  // 正向单段贝塞尔与折行 S 形贝塞尔连线
  const boxFrom = { id: 's1', ...rowLayout.s1, ...STEP_NODE_SIZE };
  const boxNext = { id: 's2', ...rowLayout.s2, ...STEP_NODE_SIZE };
  const forwardEdge = buildEdgeGeometry('s1->s2', boxFrom, boxNext, 1);
  assert.equal((forwardEdge.path.match(/C /g) ?? []).length, 1);
  assert.equal(forwardEdge.insertIndex, 1);

  const wrapFrom = { id: 's3', ...wrappedLayout.s3, ...STEP_NODE_SIZE };
  const wrapTo = { id: 's4', ...wrappedLayout.s4, ...STEP_NODE_SIZE };
  const wrapEdge = buildEdgeGeometry('s3->s4', wrapFrom, wrapTo, 3);
  assert.equal((wrapEdge.path.match(/C /g) ?? []).length, 2);
  assert.ok(wrapEdge.midY > wrapFrom.y + wrapFrom.height);

  // 视口适配与缩放边界
  assert.equal(clampZoom(0.1), MIN_ZOOM);
  assert.equal(clampZoom(3), MAX_ZOOM);
  assert.deepEqual(computeFitViewport([], 800, 600), { panX: 0, panY: 0, zoom: 1 });
  const fit = computeFitViewport(
    [
      { id: START_NODE_ID, ...rowLayout[START_NODE_ID], ...TERMINAL_NODE_SIZE },
      { id: END_NODE_ID, ...rowLayout[END_NODE_ID], ...TERMINAL_NODE_SIZE },
    ],
    900,
    520,
  );
  assert.ok(fit.zoom >= MIN_ZOOM && fit.zoom <= MAX_ZOOM);
});

test('hasWorkflowSopWriteChange detects completed sop_save and ChatStreamStore broadcasts refresh', () => {
  assert.equal(hasWorkflowSopWriteChange(undefined), false);
  assert.equal(hasWorkflowSopWriteChange([{ tool: 'wharttest__sop_lookup', status: 'done' }]), false);
  assert.equal(
    hasWorkflowSopWriteChange([{ tool: 'wharttest__sop_save', status: 'pending_approval' }]),
    false,
  );
  assert.equal(
    hasWorkflowSopWriteChange([
      { tool: 'wharttest__sop_save', status: 'done', output: '{"ok":false}' },
    ]),
    false,
  );
  assert.equal(
    hasWorkflowSopWriteChange([
      { tool: 'wharttest__sop_save', status: 'done', output: '{"ok":true}' },
    ]),
    true,
  );
  const store = read('pages/chat/ChatStreamStore.ts');
  assert.ok(store.includes('hasWorkflowSopWriteChange('));
  assert.ok(store.includes('notifySopsChanged()'));
});

test('step modal blocks duplicate step titles inline before submit (WHTEST-1617)', () => {
  const pane = read('pages/settings/panes/sops/WorkflowSopsPane.tsx');
  const api = read('pages/settings/panes/sops/WorkflowSops.api.ts');

  // 步骤弹窗就地判重：错误文案双语 + 提交前与既有步骤比对（去首尾空白、不分大小写，编辑态排除自身）
  assert.ok(pane.includes('validationStepSubjectDup'), 'step modal should surface the duplicate-title error inline');
  assert.match(pane, /validationStepSubjectDup:\s*['"]步骤名称与其他步骤重复/);
  assert.match(pane, /validationStepSubjectDup:\s*['"]This step title duplicates another step/);
  assert.match(pane, /s\.subject\.trim\(\)\.toLowerCase\(\) === subjectKey/);
  assert.match(pane, /editingStep\.mode === "edit" && i === editingStep\.index/, 'edit mode must exclude the step being edited');

  // 服务端 409/400 兜底码同样有词典映射（zh + en）
  assert.match(api, /duplicate_step_subject:\s*['"]步骤名称重复/);
  assert.match(api, /duplicate_step_subject:\s*['"]Step titles must be unique/);
});

test('guide-scope sources stay strict: no any / ts-ignore / teamMode residue', () => {
  const unsafe = /\bas any\b|:\s*any\b|<any>|@ts-ignore|@ts-expect-error|teamMode/;
  for (const rel of GUIDE_SCOPE) {
    assert.doesNotMatch(read(rel), unsafe, `${rel} must not use any / ts-ignore / teamMode`);
  }
});
