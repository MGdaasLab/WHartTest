import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';

import {
  ALL_LLM_LOG_COLUMNS,
  INITIAL_LLM_LOGS_FILTERS,
  buildFilterSearchParams,
  formatDurationSec,
  formatLogTimestamp,
  formatReasoningEffort,
  formatSourceLabel,
  formatTokenShort,
  resolveTimeRangeIso,
} from '../src/pages/security/LlmLogs.model.ts';
import { LLM_LOGS_COPY } from '../src/pages/security/LlmLogs.copy.ts';

const securityDir = path.resolve(import.meta.dirname, '../src/pages/security');

test('resolveTimeRangeIso computes 24h / 7d / 30d / all / custom ISO windows', () => {
  const fixedNow = Date.parse('2026-12-01T12:00:00.000Z');

  const r24 = resolveTimeRangeIso('24h', '', '', fixedNow);
  assert.equal(r24.start, '2026-11-30T12:00:00.000Z');
  assert.equal(r24.end, '2026-12-01T12:00:00.000Z');

  const r7 = resolveTimeRangeIso('7d', '', '', fixedNow);
  assert.equal(r7.start, '2026-11-24T12:00:00.000Z');

  const rAll = resolveTimeRangeIso('all', '', '', fixedNow);
  assert.equal(rAll.start, undefined);
  assert.equal(rAll.end, undefined);

  const rCustom = resolveTimeRangeIso('custom', '2026-11-28', '2026-12-01', fixedNow);
  assert.ok(rCustom.start && rCustom.end);
  assert.ok(Date.parse(rCustom.start) < Date.parse(rCustom.end));
});

test('formatters match reference display conventions', () => {
  assert.equal(formatDurationSec(null), '-');
  assert.equal(formatDurationSec(0), '-');
  assert.equal(formatDurationSec(420), '420ms');
  assert.equal(formatDurationSec(1750), '1.75s');
  assert.equal(formatDurationSec(8450), '8.45s');

  assert.equal(formatTokenShort(582), '582');
  assert.equal(formatTokenShort(38100), '38.1K');
  assert.equal(formatTokenShort(536910000), '536.91M');

  assert.equal(formatReasoningEffort('max', 'zh'), 'Max');
  assert.equal(formatReasoningEffort('high', 'en'), 'High');
  assert.equal(formatReasoningEffort('off', 'zh'), '-');
  assert.equal(formatReasoningEffort('', 'en'), '-');

  assert.equal(formatSourceLabel('llm_chat', 'zh'), 'LLM 对话');
  assert.equal(formatSourceLabel('llm_chat', 'en'), 'LLM Chat');
  assert.equal(formatSourceLabel('change_doc', 'zh'), '版本差异说明');
  assert.equal(formatSourceLabel('unknown_src', 'en'), 'unknown_src');

  const slashTs = formatLogTimestamp('2026-12-01T10:29:00.000Z', 'YYYY/MM/DD');
  assert.match(slashTs, /^\d{4}\/\d{2}\/\d{2} \d{2}:\d{2}:\d{2}$/);
  const dashTs = formatLogTimestamp('2026-12-01T10:29:00.000Z', 'YYYY-MM-DD');
  assert.match(dashTs, /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);
});

test('buildFilterSearchParams maps active filters cleanly', () => {
  const params = buildFilterSearchParams({
    ...INITIAL_LLM_LOGS_FILTERS,
    preset: 'all',
    model: 'qwen4-max',
    source: 'llm_chat',
    projectId: '__platform__',
    reasoningLevel: 'max',
    stream: 'true',
    status: 'ok',
    keyword: 'alpha',
  });
  assert.equal(params.get('model'), 'qwen4-max');
  assert.equal(params.get('source'), 'llm_chat');
  assert.equal(params.get('project_id'), '__platform__');
  assert.equal(params.get('reasoning_level'), 'max');
  assert.equal(params.get('stream'), 'true');
  assert.equal(params.get('status'), 'ok');
  assert.equal(params.get('keyword'), 'alpha');
  assert.equal(params.get('start'), null);
});

test('LLM_LOGS_COPY maintains symmetric zh / en keys and covers all table columns', () => {
  const zhKeys = Object.keys(LLM_LOGS_COPY.zh).sort();
  const enKeys = Object.keys(LLM_LOGS_COPY.en).sort();
  assert.deepEqual(zhKeys, enKeys);

  for (const col of ALL_LLM_LOG_COLUMNS) {
    assert.ok(LLM_LOGS_COPY.zh.columns[col], `zh missing column ${col}`);
    assert.ok(LLM_LOGS_COPY.en.columns[col], `en missing column ${col}`);
  }
});

test('LlmLogs styling uses theme tokens only (no hardcoded hex or purple/indigo) and meets a11y table markup', () => {
  const css = fs.readFileSync(path.join(securityDir, 'LlmLogsPane.css'), 'utf8');
  const pane = fs.readFileSync(path.join(securityDir, 'LlmLogsPane.tsx'), 'utf8');

  assert.doesNotMatch(css, /#[0-9a-fA-F]{3,8}\b/, 'LlmLogsPane.css 不得硬编码色值');
  for (const forbidden of ['--purple', '--indigo', 'is-purple', 'is-indigo']) {
    assert.ok(!css.includes(forbidden), `LlmLogsPane.css 禁止紫色系 token: ${forbidden}`);
    assert.ok(!pane.includes(forbidden), `LlmLogsPane.tsx 禁止紫色系 token: ${forbidden}`);
  }

  // Ant Design Table provides scope/aria-sort in rendered markup; keep the source contract explicit.
  assert.match(pane, /role="region"/);
  assert.match(pane, /tabIndex=\{0\}/);
  assert.match(pane, /<Table<LlmLogItem>/);
  assert.match(pane, /tableLayout="fixed"/);
  assert.match(pane, /scroll=\{\{ x: 860, y: 420 \}\}/);
  // WHTEST-1487/1519：caption 恢复后允许 prettier 的多行形态；region 的可达名称钉死在 sr-only caption 上。
  assert.match(pane, /caption=\{\s*<span id=\{tableCaptionId\} className="sr-only">\s*\{t\.tableCaption\}\s*<\/span>\s*\}/);
  assert.match(pane, /sorter: true/);
  assert.match(pane, /sortOrder: sortOrderFor\(/);
  assert.match(pane, /sortDirections: SORT_DIRECTIONS/);
  assert.match(pane, /showSorterTooltip=\{false\}/);
  assert.match(pane, /role="status"/);
});

test('WHTEST-1023: LLM 分布卡指标切换用 AntD Segmented，无孤儿 .llml-seg 引用', () => {
  const charts = fs.readFileSync(path.join(securityDir, 'LlmLogs.charts.tsx'), 'utf8');
  const paneCss = fs.readFileSync(path.join(securityDir, 'LlmLogsPane.css'), 'utf8');
  // AntD Segmented 提供分组语义、键盘操作与选中态；私有 .llml-seg 已退役。
  // WHTEST-1430：字号化后 Segmented 回到默认尺寸、选项字面量双引号；分组语义断言不变。
  assert.match(charts, /<Segmented<DistMetric>\s+aria-label=\{title\}\s+value=\{metric\}\s+options=\{\[/);
  assert.match(charts, /\{ value: ['"]tokens['"], label: t\.byTokens \}/);
  assert.match(charts, /\{ value: ['"]requests['"], label: t\.byRequests \}/);
  assert.match(charts, /onChange=\{setMetric\}/);
  assert.doesNotMatch(charts, /llml-seg/);
  assert.doesNotMatch(paneCss, /\.llml-seg/);
});
