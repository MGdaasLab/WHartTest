/**
 * WHTEST-1250（前端配合）回归：长任务会话所属的项目被删除 / 已无权时，上下文面板按 projectContext.state
 * 给出准确说明，而不是「上下文加载失败 + 重试」；错误提示把网络错误与 404 项目问题分开。
 *
 * 后端约定（出站，流式收尾 / 会话详情 / 上下文接口都带）：
 *   projectContext: { state: 'active' | 'archived' | 'deleted' | 'revoked', projectId }
 *   —— projectId 仅在项目仍有效时下发；旧服务端没有这个字段时保持现有行为。
 *
 * 文案与判定在零依赖叶子（chatProjectContext.ts / chatErrorCopy.ts），直接驱动；接线做静态守卫。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  projectContextNotice,
  shouldShowContextLoadError,
} from '../src/pages/chat/chatProjectContext.ts';
import {
  CHAT_ERROR_COPY,
  PROJECT_ERROR_CODES,
  describeChatError,
  isNetworkTransportError,
} from '../src/pages/chat/chatErrorCopy.ts';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const webSrc = path.resolve(__dirname, '../src');
const read = (relPath: string): string => fs.readFileSync(path.join(webSrc, relPath), 'utf8');

test('WHTEST-1250：项目状态说明——active 与缺省不显示，归档 / 删除 / 已无权三态中英成对', () => {
  assert.equal(projectContextNotice('active', 'zh'), null);
  assert.equal(projectContextNotice(undefined, 'zh'), null);
  assert.equal(projectContextNotice(null, 'en'), null);
  assert.deepEqual(projectContextNotice('archived', 'zh'), { tone: 'warning', text: '项目已归档' });
  assert.deepEqual(projectContextNotice('deleted', 'zh'), {
    tone: 'warning',
    text: '项目已删除，该会话不再绑定项目，可继续对话',
  });
  assert.deepEqual(projectContextNotice('revoked', 'zh'), {
    tone: 'danger',
    text: '你已无权访问该会话所属项目，无法继续对话',
  });
  assert.equal(projectContextNotice('archived', 'en')?.text, 'Project archived');
  assert.match(projectContextNotice('deleted', 'en')?.text, /^Project deleted\./);
  assert.match(projectContextNotice('revoked', 'en')?.text, /^You no longer have access/);
  for (const state of ['archived', 'deleted', 'revoked'] as const) {
    assert.ok(projectContextNotice(state, 'zh')?.text.trim(), state + ' zh');
    assert.ok(projectContextNotice(state, 'en')?.text.trim(), state + ' en');
  }
});

test('WHTEST-1250：已无权时不再显示「加载失败 + 重试」，其它失败照常给重试', () => {
  const revoked = projectContextNotice('revoked', 'zh');
  const deleted = projectContextNotice('deleted', 'zh');
  assert.equal(shouldShowContextLoadError('对象不存在或已被删除（HTTP 404）', revoked), false);
  assert.equal(shouldShowContextLoadError('上下文加载失败', deleted), true, '归档 / 删除只是告知，失败仍可重试');
  assert.equal(shouldShowContextLoadError('上下文加载失败', null), true);
  assert.equal(shouldShowContextLoadError(null, revoked), false, '没有失败就没有失败条');
  assert.equal(shouldShowContextLoadError('', null), false);
});

test('WHTEST-1250：session_project_unavailable 转述服务端文案；没有文案时用兜底说明', () => {
  assert.ok(PROJECT_ERROR_CODES.has('session_project_unavailable'));
  assert.ok(PROJECT_ERROR_CODES.has('project_not_found'));
  assert.equal(
    describeChatError({
      status: 404,
      code: 'session_project_unavailable',
      message: '你已无权访问会话所属项目，无法继续对话',
    }),
    '你已无权访问会话所属项目，无法继续对话',
  );
  // 响应体没有文案（占位「HTTP 404」）→ 兜底说明，不再是「对象不存在或已被删除（HTTP 404）」。
  assert.equal(
    describeChatError({ status: 404, code: 'session_project_unavailable', message: 'HTTP 404' }),
    CHAT_ERROR_COPY.zh.projectUnavailable,
  );
  assert.equal(
    describeChatError({ status: 404, code: 'session_project_unavailable' }, 'en'),
    CHAT_ERROR_COPY.en.projectUnavailable,
  );
  assert.equal(
    describeChatError({ status: 404, code: 'project_not_found', message: '项目不存在或已删除' }),
    '项目不存在或已删除',
  );
});

test('WHTEST-1250：网络错误与 404 分开提示，其余状态文案保持不变', () => {
  // 网络层失败：统一网络提示，不把浏览器原文给用户。
  assert.equal(describeChatError({ status: null }, 'zh'), '网络异常，请稍后重试');
  assert.equal(describeChatError({ status: null }, 'en'), 'Network error, please try again later');
  assert.equal(isNetworkTransportError('TypeError', 'Failed to fetch'), true);
  assert.equal(isNetworkTransportError('TypeError', 'Load failed'), true);
  assert.equal(isNetworkTransportError('TypeError', 'NetworkError when attempting to fetch resource.'), true);
  assert.equal(isNetworkTransportError('TypeError', "Cannot read properties of undefined (reading 'x')"), false);
  assert.equal(isNetworkTransportError('Error', 'Failed to fetch'), false, '业务代码自己抛的 Error 不算网络错误');
  // 普通的 404 / 403 / 405 / 模型不存在：文案不变。
  assert.equal(describeChatError({ status: 404, code: 'session_not_found', message: 'HTTP 404' }), '对象不存在或已被删除（HTTP 404）');
  assert.equal(describeChatError({ status: 404, message: 'HTTP 404' }), '对象不存在或已被删除（HTTP 404）');
  assert.equal(describeChatError({ status: 403, message: 'HTTP 403' }), '服务端拒绝访问（HTTP 403）');
  assert.equal(describeChatError({ status: 405, message: 'HTTP 405' }), '当前后端未提供该接口（HTTP 405），改动未保存');
  assert.equal(
    describeChatError({ status: 404, code: 'model_not_found', message: 'HTTP 404' }),
    '所选模型在当前作用域不可用，请切换模型后重试',
  );
  // 其它状态：有服务端文案用文案，没有就按状态码提示。
  assert.equal(describeChatError({ status: 400, message: '提示词名称不能为空' }), '提示词名称不能为空');
  assert.equal(describeChatError({ status: 400, message: 'HTTP 400' }), '请求失败（HTTP 400）');
  assert.equal(describeChatError({ status: 503, message: 'HTTP 503' }), '请求失败（HTTP 503）');
});

test('WHTEST-1250：类型、上下文面板接线与 describeError 适配', () => {
  const types = read('pages/chat/ChatPage.types.ts');
  assert.match(
    types,
    /export type ChatProjectContextState = 'active' \| 'archived' \| 'deleted' \| 'revoked';/,
  );
  assert.match(types, /export interface ChatProjectContext \{\s*state: ChatProjectContextState;\s*\/\*\*[\s\S]*?\*\/\s*projectId\?: string;\s*\}/);
  // 会话详情与上下文接口都带 projectContext（缺省 = 旧服务端）。
  assert.match(types, /export interface ChatSessionSummary \{[\s\S]{0,200}?projectContext\?: ChatProjectContext;/);
  assert.match(types, /export interface ChatContextWindow \{[\s\S]*?projectContext\?: ChatProjectContext;\s*\}/);

  const panel = read('pages/chat/ChatPage.context.tsx');
  assert.match(
    panel,
    /import \{ projectContextNotice, shouldShowContextLoadError \} from '\.\/chatProjectContext';/,
  );
  // 以上下文接口刚返回的为准、会话详情的那份兜底；旧服务端没有字段时不显示。
  assert.match(panel, /context\?\.projectContext\?\.state \?\? sessionProjectContext\?\.state/);
  assert.match(panel, /<ChatCallout tone=\{projectNotice\.tone\} title=\{projectNotice\.text\} \/>/);
  assert.match(panel, /const showContextError = shouldShowContextLoadError\(error, projectNotice\);/);
  assert.match(panel, /\{showContextError \? \(/);
  assert.match(panel, /projectContext\?: ChatProjectContext \| null;/);

  const page = read('pages/chat/ChatPage.tsx');
  assert.match(page, /projectContext=\{tokenSession\?\.projectContext\}/);

  const api = read('pages/chat/ChatPage.api.ts');
  assert.match(
    api,
    /return describeChatError\(\{ status: err\.status, code: err\.code, message: err\.message \}, language\);/,
  );
  assert.match(api, /if \(isNetworkTransportError\(err\.name, err\.message\)\) \{\s*return describeChatError\(\{ status: null \}, language\);\s*\}/);
  // 不再在适配层写死「所有 404 一律…」。
  assert.doesNotMatch(api.slice(api.indexOf('export function describeError(')), /对象不存在或已被删除/);
});
