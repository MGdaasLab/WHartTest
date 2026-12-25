/**
 * WHTEST-1235 回归：对话输入区的选模型浮层要列出当前项目可用的全部模型，按服务商分节平铺
 * （服务商只是浅灰小节标题行，不再是嵌套子级），顶部搜索框按模型名过滤。
 *
 * 根因：选模型浮层调的是 GET /api/v1/ai/models?project_scope=true，服务端按项目策略的大模型白名单
 * （mode = custom）过滤后只回放行的模型，其余被静默丢掉——浮层里看不出「少了几项、为什么少」。
 * 修法：可用与否仍由服务端判定并下发（前端不判权）；列表带服务商归属并按服务商分组（分组键是服务商 id，
 * 同名服务商不并组）；服务端随列表下发 projectPolicy（被策略挡在外面的模型摘要），浮层给一句说明和
 * 去「策略配置」的入口。浮层本身是滚动列表，不裁条目。
 *
 * 分组规则在零依赖叶子 chatModelGroups.ts，直接驱动；接线按本目录惯例对源码做守卫。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  chatModelSubtitle,
  filterChatModelGroups,
  groupChatModelsByProvider,
  type ChatPickerModelFields,
} from '../src/pages/chat/chatModelGroups.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

function model(id: string, overrides: Partial<ChatPickerModelFields> = {}): ChatPickerModelFields {
  return { id, name: id, modelId: id, provider: 'custom', ...overrides };
}

const labelFor = (key: string): string => (key === 'custom' ? '自定义' : key);

test('WHTEST-1235：按服务商分组，六个服务商八个模型一个不少，组内保持原顺序', () => {
  const groups = groupChatModelsByProvider(
    [
      model('llm-a17a4e', { name: 'llm-a17a4e', modelId: 'deepseek-chat', provider: 'DeepSeek', providerId: 'p1', providerName: 'DeepSeek' }),
      model('glm-5-3-flash', { name: 'glm-5.3-flash', providerId: 'p2', providerName: 'GLM' }),
      model('glm-5-2', { name: 'glm-5.2', providerId: 'p4', providerName: 'GLM · aigw.example.com' }),
      model('glm-5-3', { name: 'glm-5.3', providerId: 'p6', providerName: 'zw' }),
      model('glm-5-3-flashx', { name: 'glm-5.3-flashx', providerId: 'p6', providerName: 'zw' }),
      model('glm-5-3-flashx-legal', { name: 'glm-5.3-flashx-legal', providerId: 'p6', providerName: 'zw' }),
      model('glm-5-4', { name: 'glm-5.4', providerId: 'p6', providerName: 'zw' }),
      model('qwen4-35b1', { name: 'qwen4-35b1', providerId: 'p5', providerName: 'Qwen' }),
    ],
    labelFor,
    '项目私有模型',
  );
  const ids = groups.flatMap((group) => group.models.map((item) => item.id));
  assert.equal(ids.length, 8, '八个模型全部在列，一个不少');
  assert.deepEqual(
    groups.map((group) => [group.label, group.models.length]),
    [
      ['DeepSeek', 1],
      ['GLM', 1],
      ['GLM · aigw.example.com', 1],
      ['zw', 4],
      ['Qwen', 1],
    ],
  );
  assert.deepEqual(
    groups[3].models.map((item) => item.id),
    ['glm-5-3', 'glm-5-3-flashx', 'glm-5-3-flashx-legal', 'glm-5-4'],
  );
});

test('WHTEST-1235：几个服务商都叫 GLM 时不并成一组，各自的模型都在，组名用序号区分', () => {
  const groups = groupChatModelsByProvider(
    [
      model('glm-a', { providerId: 'p1', providerName: 'GLM' }),
      model('glm-b', { providerId: 'p2', providerName: 'GLM' }),
      model('glm-c', { providerId: 'p3', providerName: 'GLM' }),
      model('glm-d', { providerId: 'p1', providerName: 'GLM' }),
    ],
    labelFor,
    '项目私有模型',
  );
  assert.equal(groups.length, 3, '三个同名服务商是三个不同的服务商');
  assert.deepEqual(
    groups.map((group) => group.label),
    ['GLM', 'GLM · 2', 'GLM · 3'],
  );
  assert.deepEqual(
    groups.map((group) => group.models.map((item) => item.id)),
    [['glm-a', 'glm-d'], ['glm-b'], ['glm-c']],
  );
  assert.equal(new Set(groups.map((group) => group.key)).size, 3, '分组键互不相同');
});

test('WHTEST-1235：没有服务商 id 的历史记录按名称回落，项目私有模型归到「项目私有」一组', () => {
  const groups = groupChatModelsByProvider(
    [
      model('legacy-1', { provider: 'custom', providerName: '' }),
      model('legacy-2', { provider: 'custom', providerName: '' }),
      model('pmdl-1', { scope: 'project', provider: 'My Gateway' }),
      model('pmdl-2', { scope: 'project', provider: 'My Gateway' }),
    ],
    labelFor,
    '项目私有模型',
  );
  assert.deepEqual(
    groups.map((group) => [group.label, group.models.map((item) => item.id)]),
    [
      ['自定义', ['legacy-1', 'legacy-2']],
      ['My Gateway', ['pmdl-1', 'pmdl-2']],
    ],
  );
  // 名称与标识都缺的项目私有模型仍有组名。
  const fallback = groupChatModelsByProvider(
    [model('pmdl-3', { scope: 'project', provider: '' })],
    labelFor,
    '项目私有模型',
  );
  assert.equal(fallback[0].label, '项目私有模型');
});

test('WHTEST-1235：模型行副标题只在上游模型 id 与展示名不同时出现', () => {
  assert.equal(chatModelSubtitle(model('glm-5.3-flash')), '');
  assert.equal(chatModelSubtitle(model('llm-a17a4e', { modelId: 'deepseek-chat' })), 'deepseek-chat');
  assert.equal(chatModelSubtitle(model('x', { modelId: '  ' })), '');
});

test('搜索词按模型名过滤：大小写不敏感、无命中的分组整组隐藏、清空恢复全量', () => {
  const groups = groupChatModelsByProvider(
    [
      model('glm-5-3', { providerId: 'p6', providerName: 'zw' }),
      model('GLM-Flash-X', { providerId: 'p6', providerName: 'zw' }),
      model('qwen4-35b1', { providerId: 'p5', providerName: 'Qwen' }),
    ],
    labelFor,
    '项目私有模型',
  );
  assert.deepEqual(filterChatModelGroups(groups, ''), groups, '空词返回全量分组');
  assert.deepEqual(filterChatModelGroups(groups, '   '), groups, '纯空白等同空词');
  assert.deepEqual(
    filterChatModelGroups(groups, 'GLM').map((group) => group.models.map((item) => item.id)),
    [['glm-5-3', 'GLM-Flash-X']],
    '大小写不敏感；Qwen 分组无命中整组隐藏',
  );
  assert.deepEqual(
    filterChatModelGroups(groups, 'FLASH').map((group) => group.models.map((item) => item.id)),
    [['GLM-Flash-X']],
  );
  assert.deepEqual(
    filterChatModelGroups(groups, 'qwen').map((group) => group.models.map((item) => item.id)),
    [['qwen4-35b1']],
  );
  assert.deepEqual(filterChatModelGroups(groups, '不存在的模型'), []);
});

test('WHTEST-1235：浮层单层平铺渲染（服务商小节标题行 + 模型行）+ 顶部搜索，策略限制时给说明与「去策略配置」入口', () => {
  const popover = read('pages/chat/ChatConfigPopover.tsx');
  assert.match(
    popover,
    /import \{ chatModelSubtitle, filterChatModelGroups, groupChatModelsByProvider \} from '\.\/chatModelGroups';/,
  );
  assert.match(
    popover,
    /groupChatModelsByProvider\(models, \(key\) => providerKeyLabel\(key, language\), pickerText\.projectGroup\)/,
  );
  // 单层平铺：服务商只是小节标题行（qc-config-group-label），模型直接平铺其下；两级视图整体移除。
  assert.match(popover, /filterChatModelGroups\(modelGroups, modelQuery\)/);
  assert.match(popover, /visibleGroups\.map\(\(group\) => \(/);
  assert.match(popover, /className="qc-config-group-label"/);
  assert.match(popover, /group\.models\.map\(\(model\) => \{/);
  assert.doesNotMatch(popover, /providerModels/, '两级视图已移除，不得回退成服务商子级');
  assert.doesNotMatch(popover, /setProviderKey/, '两级视图已移除，不得再按服务商进入子级');
  // 顶部搜索框：输入即按模型名过滤（大小写不敏感），无结果给 EmptyData 空态提示。
  assert.match(popover, /<AppSearch\s+block\s+type="search"/);
  assert.match(popover, /value=\{modelQuery\}/);
  assert.match(popover, /onChange=\{\(event\) => setModelQuery\(event\.target\.value\)\}/);
  assert.match(popover, /<EmptyData\s+variant="plain"/);
  // t-1440：「选择模型」标题行已整块移除——子视图不再渲染可见标题，搜索框直接在弹窗顶部；
  // 上下文改由列表容器的 aria-label（subviewAria）继续提供。
  assert.doesNotMatch(popover, /qc-config-menu-title/, '不再渲染可见标题行');
  assert.doesNotMatch(popover, /subviewTitle/, '标题派生量一并清理');
  assert.match(popover, /aria-label=\{subviewAria\}/, '屏幕阅读器上下文保留在列表容器上');
  // 模型行保持真按钮形态（键盘可达，t-1185 口径平移到平铺视图）；选中保留 ✓ 并回焦触发器。
  assert.match(popover, /group\.models\.map\(\(model\) => \{[\s\S]*?<Button\s+className=\{`qc-config-option/);
  assert.match(popover, /onModelChange\(model\.id\);\s*close\(true\);/);
  assert.match(popover, /chatModelSubtitle\(model\)/);
  assert.match(popover, /className="qc-config-scope-tag"/);
  // 策略限制：一句说明 + 入口；入口由调用方按能力位提供，浮层自己不判权。
  assert.match(popover, /policy\?\.mode === 'custom' && restrictedNames\.length > 0/);
  assert.match(popover, /className="qc-config-policy-note" role="note"/);
  assert.match(popover, /\{onOpenPolicy \? \(/);
  // 中英文案成对。
  const zh = popover.slice(popover.indexOf('  zh: {'), popover.indexOf('  en: {'));
  const en = popover.slice(popover.indexOf('  en: {'));
  assert.match(zh, /projectGroup: '项目私有模型',/);
  assert.match(en, /projectGroup: 'Project models',/);
  assert.match(zh, /searchModels: '搜索模型…',/);
  assert.match(en, /searchModels: 'Search models…',/);
  assert.match(zh, /noModels: '没有匹配的模型',/);
  assert.match(en, /noModels: 'No matching models',/);
  assert.match(zh, /policyOpen: '去策略配置',/);
  assert.match(en, /policyOpen: 'Open policy settings',/);
  assert.match(zh, /项目策略只开放了部分模型/);
  assert.match(en, /The project policy allows only some models/);

  const css = read('pages/chat/ChatConfigPopover.css');
  const ruleOf = (selector: string) => {
    const start = css.indexOf(selector + ' {');
    assert.ok(start >= 0, 'css rule must exist: ' + selector);
    return css.slice(start, css.indexOf('}', start));
  };
  assert.match(ruleOf('.qc-config-menu-list'), /overflow-y: auto;/, '列表滚动，不裁条目');
  // 小节标题行：浅灰细字占一行，只引用语义 Token，不硬编码颜色。
  const groupRule = ruleOf('.qc-config-group-label');
  assert.match(groupRule, /color: var\(--text-5\);/);
  assert.match(groupRule, /font-size: var\(--fs-xs\);/);
  assert.match(groupRule, /white-space: nowrap;/);
  assert.doesNotMatch(groupRule, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/);
  // 模型行常态文字：主文本色 + 正文档字号（比次要信息档更大更黑；hover/选中态仍走既有规则）。
  const optionRule = ruleOf('.qc-config-option');
  assert.match(optionRule, /color: var\(--text-1\);/);
  assert.match(optionRule, /font-size: var\(--fs-md\);/);
  assert.match(optionRule, /line-height: var\(--lh-md\);/);
  assert.doesNotMatch(optionRule, /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/);
  // 返回按钮（t-1436）与「选择模型」标题行（t-1440）均已整块移除，收起仍走 Esc / 点外部。
  assert.doesNotMatch(popover, /qc-config-back/, '弹窗顶部无返回按钮');
  assert.doesNotMatch(css, /qc-config-back/, '返回按钮样式一并清理');
  const searchAt = popover.indexOf('className="qc-config-search"');
  const listAt = popover.indexOf('className="qc-config-menu-list"');
  assert.ok(searchAt >= 0 && searchAt < listAt, '搜索框在子视图顶部、列表之上');
  assert.doesNotMatch(ruleOf('.qc-config-policy-note'), /#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/);
  assert.doesNotMatch(css, /--wt-|--brand-/, 'no design-package tokens');
});

test('WHTEST-1235：可用与否由服务端判定并下发，前端只装配；页面按能力位给策略配置入口', () => {
  const api = read('pages/chat/ChatPage.api.ts');
  // 浮层调的是项目范围口径的模型列表接口。
  const listModels = api.slice(api.indexOf('  listModels(projectId?: string | null) {'), api.indexOf('  async sendMessage('));
  assert.match(listModels, /\/api\/v1\/ai\/models/);
  assert.match(listModels, /project_scope=true&project_id=/);
  // 前端只按 enabled / 模型类型 / 项目私有范围装配，不自己按服务商或名称去重、不判项目策略。
  const hook = api.slice(api.indexOf('export function useChatModels('));
  assert.match(hook, /item\.enabled &&/);
  assert.match(hook, /item\.modelType !== 'embedding'/);
  assert.doesNotMatch(hook, /providerName|new Set\(/);
  assert.match(hook, /policy: data\?\.projectPolicy \?\? null/);

  const page = read('pages/chat/ChatPage.tsx');
  assert.match(page, /modelPolicy=\{modelPolicy\}/);
  assert.match(
    page,
    /can\('project\.policy\.manage'\) \|\| can\('project\.policy\.view'\) \? openModelPolicy : undefined/,
  );
});

test('模型配置浮层展开时 caret 翻转，收起后还原', () => {
  const css = read('pages/chat/ChatConfigPopover.css');
  assert.match(css, /\.qc-config-caret \{[\s\S]*?transition: transform 0\.14s ease;/);
  assert.match(
    css,
    /\.qc-config-trigger\[aria-expanded="true"\] \.qc-config-caret \{\s*transform: rotate\(0deg\);\s*\}/,
  );
});

test('推理等级行左右布局：直接子元素 label 由 flex 撑开、✓ 落最右，模型行 copy 结构不回退', () => {
  const popover = read('pages/chat/ChatConfigPopover.tsx');
  const css = read('pages/chat/ChatConfigPopover.css');
  // 推理等级行：label 是 .qc-config-option 的直接子元素（模型行的 label 在 copy 层内），后跟选中 ✓。
  assert.match(
    popover,
    /className="qc-config-option-label">\{levelLabel\(level\)\}<\/span>\s*\{selected \? \(\s*<span className="qc-config-check"/,
  );
  // 直接子元素 label 撑满剩余宽度（antd Button 默认内容居中），等级名居左、✓ 推到最右，与模型行同款；
  // 截断行为沿用基础 .qc-config-option-label 规则，不重复声明。
  const ruleStart = css.indexOf('.qc-config-option > .qc-config-option-label {');
  assert.ok(ruleStart >= 0, '推理等级行左右布局规则必须存在');
  const rule = css.slice(ruleStart, css.indexOf('}', ruleStart));
  assert.match(rule, /flex: 1 1 auto;/);
  assert.match(rule, /min-width: 0;/);
  // 基础 label 规则保持不撑开（ChatNodePicker 的 label 包在 .chat-node-option-main 内，不得被连带改布局）。
  const baseStart = css.indexOf('\n.qc-config-option-label {');
  assert.ok(baseStart >= 0, '基础 .qc-config-option-label 规则必须存在');
  const baseRule = css.slice(baseStart, css.indexOf('}', baseStart));
  assert.match(baseRule, /text-overflow: ellipsis;/);
  assert.doesNotMatch(css, /(^|\n)\.qc-config-option-label \{[^}]*flex: 1 1 auto;/);
  // 模型行 copy 结构不回退：copy 仍以 flex 撑开行宽、label 仍在 copy 内，项目私有 Tag 与 ✓ 排其后。
  const copyStart = css.indexOf('.qc-config-option-copy {');
  assert.ok(copyStart >= 0, '模型行 copy 规则必须存在');
  const copyRule = css.slice(copyStart, css.indexOf('}', copyStart));
  assert.match(copyRule, /flex: 1 1 auto;/);
  assert.match(copyRule, /min-width: 0;/);
  assert.match(popover, /className="qc-config-option-copy">/);
});
