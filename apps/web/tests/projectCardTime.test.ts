/**
 * 项目卡片时间差 8 小时的回归测试（用户反馈：项目管理页卡片显示 12-17 05:35，实际是下午创建的）。
 *
 * 根因：后端曾把 UTC 时刻直接 strftime 成 "MM-DD HH:MM" 展示串（丢时区与年份），
 * 前端把原始字符串原样上屏——东八区用户看到的是 UTC 墙钟。修复分两层：
 * - 后端 identity/projects.py 只写带时区的 ISO-8601 UTC 时刻（_project_timestamp）；
 * - 前端统一经 lib/format.ts 的 formatShortTimestamp / formatFullTimestamp 按查看者本地时区渲染。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { formatFullTimestamp, formatShortTimestamp } from '../src/lib/format.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

test('UTC ISO 时刻按查看者时区渲染', () => {
  // 用户反馈的场景：北京 2026-12-17 13:35 创建的项目，旧版卡片显示 05:35（UTC 墙钟）。
  const iso = '2026-12-17T05:35:00+00:00';
  assert.equal(formatShortTimestamp(iso, 'Asia/Shanghai'), '12-17 13:35');
  assert.equal(formatShortTimestamp(iso, 'UTC'), '12-17 05:35');
  // 同一时刻在纽约是凌晨（12 月 = EST，UTC-5），证明是真时区换算而非固定偏移。
  assert.equal(formatShortTimestamp(iso, 'America/New_York'), '12-17 00:35');
  assert.equal(formatFullTimestamp(iso, 'Asia/Shanghai'), '2026-12-17 13:35');
  assert.equal(formatFullTimestamp(iso, 'UTC'), '2026-12-17 05:35');
});

test('旧版 UTC 紧凑串（MM-DD HH:MM）按 UTC 补年份后转本地时区', () => {
  // 历史存量丢过一次年份：按「最近一次过去的该时刻」补全年份，再按 UTC 换算到本地。
  assert.equal(formatShortTimestamp('12-17 05:35', 'Asia/Shanghai'), '12-17 13:35');
  assert.equal(formatShortTimestamp('12-17 05:35', 'UTC'), '12-17 05:35');
});

test('空值与无法解读的输入不渲染成错误时间', () => {
  assert.equal(formatShortTimestamp(''), '—');
  assert.equal(formatShortTimestamp('   '), '—');
  assert.equal(formatFullTimestamp(''), '—');
  assert.equal(formatShortTimestamp('近期更新'), '近期更新');
});

test('卡片与工作台不再把后端原始时间串直接上屏', () => {
  const parts = read('pages/projects/ProjectsPage.parts.tsx');
  assert.ok(parts.includes('formatShortTimestamp(project.updatedAt)'));
  assert.doesNotMatch(parts, /\{project\.updatedAt\}/);
  const dashboard = read('pages/dashboard/Dashboard.sections.tsx');
  assert.ok(dashboard.includes('formatShortTimestamp(proj.updatedAt)'));
  assert.doesNotMatch(dashboard, /\{proj\.updatedAt \|\|/);
});
