import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

// 需求管理插件 · 变更对照的成对下拉各有「源版本 / 目标版本」小标题：基线 = 源、被比较的版本 = 目标，
// 左源右目标（同 GitLab 比较页）。React 化后工具条的真身是 CompareWorkbench.tsx（antd Select + label 结构），
// 样式沿用 frontend/src/styles/requirements.css（styles.css 全局加载）。本文件改为静态守卫：
// 小标题排在各自下拉左侧的同一字段块里、htmlFor 关联、成对不拆行、分组具名、中英成对；
// 全量对照只留目标下拉时，源下拉连小标题一起收起；样式关系（间距 / 咬合 / 回退）不回退。

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '../../..');
const pluginRoot = path.join(repoRoot, 'bundled-plugins/requirements');
const workbenchFile = path.join(pluginRoot, 'frontend/src/pages/requirements/components/CompareWorkbench.tsx');
const copiesFile = path.join(pluginRoot, 'frontend/src/i18n/copies.js');
const stylesFile = path.join(pluginRoot, 'frontend/src/styles/requirements.css');

const cb: string = fs.readFileSync(workbenchFile, 'utf8');
const copiesSource: string = fs.readFileSync(copiesFile, 'utf8');

type Dict = Record<string, unknown>;

const sandbox: { REQ_I18N?: { zh: Dict; en: Dict } } = {};
new Function('window', copiesSource.replace(/export default COPIES;?/, 'window.REQ_I18N = COPIES;'))(sandbox);
assert.ok(sandbox.REQ_I18N, 'copies.js must expose REQ_I18N');
const zh = sandbox.REQ_I18N!.zh;
const en = sandbox.REQ_I18N!.en;

/** 成对比较的四个下拉：左边 = 源（基线 / 起始稿），右边 = 目标（被比较的版本 / 目标稿）。 */
const pairedSelects = [
  { id: 'cmp-doc-from', key: 'cmpSourceVersion' },
  { id: 'cmp-doc-to', key: 'cmpTargetVersion' },
  { id: 'cmp-base-pv', key: 'cmpSourceVersion' },
  { id: 'cmp-target-pv', key: 'cmpTargetVersion' },
] as const;

function count(text: string, needle: string): number {
  return text.split(needle).length - 1;
}

function position(text: string, needle: string): number {
  const at = text.indexOf(needle);
  assert.notEqual(at, -1, '找不到 ' + needle);
  return at;
}

/** 这些标记按给出的先后顺序出现在 CompareWorkbench.tsx 里（逐对比较）。 */
function assertInOrder(...needles: string[]): void {
  const ats = needles.map((needle) => position(cb, needle));
  for (let i = 1; i < ats.length; i += 1) {
    assert.ok(ats[i - 1] < ats[i], needles[i - 1] + ' 应排在 ' + needles[i] + ' 之前');
  }
}

/** 版本子栏的 JSX 段（小标题 / 下拉 / 箭头都在这里）：文案守卫按段检查，不误伤组件注释。 */
const subbar: string = cb.slice(cb.indexOf('className="compare-subbar"'), cb.indexOf('<DocDiffPanel'));

test('each paired compare select has its caption label to its left in the same field block', () => {
  assert.equal(zh.cmpSourceVersion, '源版本');
  assert.equal(zh.cmpTargetVersion, '目标版本');
  assert.equal(en.cmpSourceVersion, 'Source version');
  assert.equal(en.cmpTargetVersion, 'Target version');

  for (const { id, key } of pairedSelects) {
    // 小标题写在前、与下拉同一个字段块（左右排见样式守卫）；htmlFor 关联下拉；
    // accessible name 由 label 关联给出（antd Select 内部输入框带同一 id）。
    const pattern = new RegExp(
      '<div className="field compare-field">\\s*<label className="field-label" htmlFor="' + id + '">' +
        '\\s*\\{copy\\.' + key + '\\}\\s*</label>\\s*<Select\\s+id="' + id + '"',
    );
    assert.match(cb, pattern, id + ' 的左侧应有同块的小标题（写在下拉前）');
    assert.equal(count(cb, 'htmlFor="' + id + '"'), 1, id + ' 只应有一个关联的 label');
    assert.notEqual(zh[key], en[key], key + ' 中英文案不应相同');
  }

  // 旧的叫法（起始稿 / 目标稿 …）连同词典键一起退场：组件源码与词典都不留第二套说法
  for (const stale of ['起始稿', '目标稿', '起始修订', '目标修订', '基线代码版本', '目标代码版本']) {
    assert.ok(!subbar.includes(stale), '版本子栏不应再出现「' + stale + '」');
  }
  for (const key of ['cmpBaseVersion', 'cmpDocFromLabel', 'cmpDocToLabel']) {
    assert.ok(!(key in zh) && !(key in en), '废弃的词典键 ' + key + ' 应从中英词典一并删除');
  }
});

test('all three tabs read source → target and the base / target wiring is untouched', () => {
  // 需求变更：需求文档 → 源版本 → 方向箭头 → 目标版本；代码变更 / 需码对照：源版本（基线）→ 目标版本
  assertInOrder(
    'id="cmp-doc-select"',
    'htmlFor="cmp-doc-from"',
    'compare-pair-arrow',
    'htmlFor="cmp-doc-to"',
  );
  assertInOrder('htmlFor="cmp-base-pv"', 'htmlFor="cmp-target-pv"');

  // 基线、目标各由哪个下拉赋值、取数时谁作 base 谁作被比较的版本：一律照旧
  assert.match(
    cb,
    /const onBasePvChange = useCallback\(\s*\(value: string\) => \{\s*const next: Partial<CmpState> = \{ basePvId: value \};/,
  );
  assert.match(
    cb,
    /const onTargetPvChange = useCallback\(\s*\(value: string\) => \{\s*const next: Partial<CmpState> = \{ targetPvId: value \};/,
  );
  assert.match(cb, /\{ versionId: s\.targetPvId, base: s\.basePvId, refresh \}/);
  // 文档修订对：左右两个下拉各自回填 from / to 后按对重载差异
  assert.match(cb, /onDocRevisionChange\(String\(v\), stateRef\.current\.toVersionId\)/);
  assert.match(cb, /onDocRevisionChange\(stateRef\.current\.fromVersionId, String\(v\)\)/);

  // 行首说明各留一处（说明这一对是什么）；「需求文档」与它的文档下拉是一整块（小标题在左、下拉在右）
  assert.match(
    cb,
    /<label className="field-label compare-field-label" htmlFor="cmp-doc-select">\s*\{copy\.cmpDocLabel\}\s*<\/label>\s*<Select\s+id="cmp-doc-select"/,
  );
  // 「代码版本」说明与它的成对同在一个不折行的组里：行首说明不会单独落到成对的上一行
  assert.match(
    cb,
    /<span className="compare-field-label">\s*\{copy\.cmpPvPairLabel\}\s*<\/span>\s*<div className="compare-pair" role="group" aria-label=\{copy\.cmpPvPairLabel\}>/,
  );
  assert.equal(count(cb, 'htmlFor="cmp-doc-select"'), 1);
  assert.equal(count(cb, '{copy.cmpDocLabel}'), 2, '说明 + 分组可访问名称同文');
  assert.equal(count(cb, '{copy.cmpPvPairLabel}'), 2, '说明 + 分组可访问名称同文');
  assert.equal(count(cb, '{copy.cmpSourceVersion}'), 2);
  assert.equal(count(cb, '{copy.cmpTargetVersion}'), 2);
});

test('each pair is one named group, full compare collapses the source caption with its select, and every toolbar caption key exists in both languages', () => {
  // 成对下拉整对是一个具名分组：读屏进入时先报「需求文档 / 代码版本」，两组「源版本 / 目标版本」不会混
  assert.match(cb, /<div className="compare-pair" role="group" aria-label=\{copy\.cmpDocLabel\}>/);
  assert.match(cb, /<div className="compare-pair" role="group" aria-label=\{copy\.cmpPvPairLabel\}>/);
  // 箭头只表示方向：aria-hidden，读屏按「源版本 → 目标版本」的名称顺序理解，不多念一个箭头
  assert.equal(
    count(cb, '<span className="muted-sm compare-pair-arrow" aria-hidden="true">→</span>'),
    2,
  );

  // 全量对照（需码对照页签 + full 模式）只留目标下拉：源下拉连小标题整块收起
  assert.ok(
    cb.includes("const fullAlignActive = cmp.mode === 'full' && cmp.subView === 'align';"),
    'fullAlignActive 应由对照模式 × 需码对照子页签共同决定',
  );
  const segments = [...cb.matchAll(/\{!fullAlignActive \? \(([\s\S]*?)\) : null\}/g)].map((m) => m[1]);
  assert.equal(segments.length, 2, '只有两个「源版本」字段块随全量对照收起');
  for (const segment of segments) {
    assert.match(segment, /<label className="field-label" htmlFor="(cmp-doc-from|cmp-base-pv)">/);
    assert.ok(segment.includes('{copy.cmpSourceVersion}'), '收起的是「源版本」小标题');
    assert.ok(segment.includes('<Select'), '源下拉应连小标题一起收起');
  }
  assert.equal(
    count(
      cb,
      '{!fullAlignActive ? <span className="muted-sm compare-pair-arrow" aria-hidden="true">→</span> : null}',
    ),
    2,
    '方向箭头随源下拉一并收起',
  );
  // 目标下拉在全量对照下保留（值仍在 state：全量的代码变更集仍按 基线 → 目标 取数）
  assert.match(cb, /disabled=\{fullAlignActive \? !versionOptions\.length : versionOptions\.length < 2\}/);
  assert.match(cb, /disabled=\{fullAlignActive \? false : pvOptions\.length < 2\}/);
  assert.ok(cb.includes('value={cmp.basePvId || undefined}'));
  assert.ok(cb.includes('value={cmp.targetPvId || undefined}'));

  // 工具条（版本子栏）里用到的每个词典键 zh / en 都存在且为字符串
  assert.ok(subbar.includes('cmp-target-pv'), '应截到版本子栏的 JSX 段');
  const keys = new Set([...subbar.matchAll(/\bcopy\.([A-Za-z0-9_]+)/g)].map((m) => m[1]));
  for (const key of ['cmpDocLabel', 'cmpPvPairLabel', 'cmpSourceVersion', 'cmpTargetVersion']) {
    assert.ok(keys.has(key), '工具条应使用词典键 ' + key);
  }
  for (const key of keys) {
    assert.equal(typeof zh[key], 'string', 'zh 缺少 ' + key);
    assert.equal(typeof en[key], 'string', 'en 缺少 ' + key);
  }
});

test('compare captions sit left of their select on one row, pairs never split, and reuse existing tokens only', () => {
  // 样式已随 React 化迁到 frontend/src/styles/requirements.css（styles.css 全局加载）
  const css: string = fs.readFileSync(stylesFile, 'utf8');
  const rules = css.slice(css.indexOf('.compare-toolbar-group {'), css.indexOf('.compare-panel {'));
  assert.ok(rules.length > 0);
  assert.ok(rules.includes('.compare-subbar {'), '规则段应覆盖到 .compare-subbar 及其回退块');

  // 左右排：字段块覆盖 .field 的纵向排列，小标题在左、下拉在右，中线对齐；小标题不换行
  assert.match(rules, /\.compare-field \{[^}]*display: flex;[^}]*flex-direction: row;[^}]*align-items: center;/);
  assert.match(rules, /\.compare-field \.field-label \{[^}]*white-space: nowrap;/);
  // 行首说明、箭头与下拉同在 28px 的一行上：上下排时期的底对齐留白已退场
  assert.match(rules, /\.compare-toolbar-group \{[^}]*align-items: center;/);
  assert.match(rules, /\.compare-pair \{[^}]*align-items: center;/);
  assert.doesNotMatch(rules, /align-items: flex-end/);
  assert.doesNotMatch(rules, /padding-bottom: 5px/);
  // 小标题贴着自己的下拉（6px），比它与相邻单元之间（12px）近：一眼看得出哪个小标题配哪个下拉
  const fieldGap = Number(/\.compare-field \{[^}]*gap: (\d+)px/.exec(rules)?.[1]);
  const groupGap = Number(/\.compare-toolbar-group \{[^}]*gap: \d+px (\d+)px/.exec(rules)?.[1]);
  assert.ok(fieldGap > 0 && groupGap > fieldGap, '小标题到下拉 ' + fieldGap + 'px 应小于单元间距 ' + groupGap + 'px');

  // 成对不拆行：整对不折行，放不下时整对才收窄（下拉保留可读的最窄宽度，不挤成看不懂）
  assert.match(rules, /\.compare-pair \{[^}]*display: inline-flex;[^}]*flex: 0 1 auto;[^}]*min-width: 0;/);
  assert.doesNotMatch(rules, /\.compare-pair \{[^}]*flex-wrap/);
  const selectMin = Number(/\.compare-field \.select \{[^}]*min-width: (\d+)px/.exec(rules)?.[1]);
  assert.ok(selectMin >= 56, '下拉应保留可读的最窄宽度，现 ' + selectMin + 'px');
  // 行首说明不与它的控件拆开：「代码版本」这一组内部不折行；「需求文档 + 文档下拉」是一整块（结构见上面的用例）
  assert.match(rules, /\.compare-toolbar-tail \.compare-toolbar-group \{[^}]*flex-wrap: nowrap;/);
  assert.match(rules, /\.compare-toolbar-group \{[^}]*max-width: 100%;[^}]*min-width: 0;/);

  // 分隔线跟着「代码版本」这一组走：线的偏移 = 线宽 + 组内间距；组间间距 = 2 × 组内间距 + 线宽；
  // 裁剪外扩 < 线的偏移 − 线宽，且放得下下拉的焦点环。
  const sepWidth = Number(/\.compare-subbar \.sep \{[^}]*width: (\d+)px/.exec(css)?.[1]);
  const tailGap = Number(/\.compare-toolbar-tail \{[^}]*gap: (\d+)px/.exec(rules)?.[1]);
  const sepOffset = Number(/\.compare-toolbar-tail > \.sep \{[^}]*margin-inline-start: -(\d+)px/.exec(rules)?.[1]);
  const subbarGap = Number(/\.compare-subbar \{[^}]*gap: \d+px (\d+)px/.exec(rules)?.[1]);
  const clipMargin = Number(/\.compare-subbar \{[^}]*overflow-clip-margin: content-box (\d+)px/.exec(rules)?.[1]);
  assert.match(rules, /\.compare-subbar \{[^}]*overflow: clip;[^}]*overflow-clip-margin: content-box \d+px;/);
  assert.equal(sepOffset, tailGap + sepWidth, '线的偏移应等于线宽加组内间距');
  assert.equal(subbarGap, 2 * tailGap + sepWidth, '组间间距应让线落在两组正中');
  assert.ok(clipMargin < sepOffset - sepWidth, '裁剪外扩 ' + clipMargin + 'px 应裁得掉行首以内的线');
  assert.ok(clipMargin >= 2, '裁剪外扩应放得下下拉的焦点环');
  // 不支持按内容盒裁剪的浏览器：线照常留在这一组的行首，组间回到常规间距
  assert.match(
    rules,
    /@supports not \(overflow-clip-margin: 1px\) \{[\s\S]*\.compare-subbar \{[^}]*gap: 10px \d+px;[^}]*overflow: visible;[^}]*\}[\s\S]*\.compare-toolbar-tail > \.sep \{[^}]*margin-inline-start: 0;/,
  );

  // 小标题复用插件既有的字段标签（.field / .field-label）；这一段规则只用既有变量，不出现色值
  const allowed = new Set(['--text-secondary']);
  for (const decl of rules.match(/var\(--[a-z0-9-]+/g) || []) {
    assert.ok(allowed.has(decl.slice(4)), '未预期的变量 ' + decl);
  }
  assert.doesNotMatch(rules, /#[0-9a-fA-F]{3,8}\b|rgba?\(/);
  // 字段块：四个成对下拉 + 行首的「需求文档 + 文档下拉」
  assert.equal(count(cb, '<div className="field compare-field">'), pairedSelects.length + 1);
});
