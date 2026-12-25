// 场景步骤「同步」的按名合并语义（纯函数）。
import { describe, expect, it } from 'vitest';
import { emptyRequest, normalizePayload } from '../request-editor/rules';
import { syncStepRequest } from './stepSync';

function req(raw: Record<string, unknown>) {
  return normalizePayload(raw);
}

describe('syncStepRequest merges by parameter name', () => {
  it('keeps edited values for same-name params, adds new ones, keeps local additions (WHTEST-2038/2042)', () => {
    const current = req({
      method: 'POST',
      path: '/orders/{id}',
      pathParams: [{ name: 'id', value: '42' }],
      query: [
        { key: 'page', value: '9', enabled: true },
        { key: 'gone', value: 'x', enabled: true },
      ],
      headers: [{ key: 'X-Auth', value: 'Bearer local', enabled: true }],
      bodyType: 'json',
      body: '{"page": 9, "extra": 1}',
      post: [{ type: 'assert', source: 'status', operator: 'eq', value: '500' }],
    });
    const source = req({
      method: 'PUT',
      path: '/orders/{id}/items',
      pathParams: [{ name: 'id', value: '' }],
      query: [
        { key: 'page', value: '1', enabled: true },
        { key: 'expand', value: 'items', enabled: true },
      ],
      headers: [{ key: 'X-Auth', value: 'Bearer src', enabled: false }],
      bodyType: 'json',
      body: '{"page": 1, "size": 20}',
      post: [{ type: 'assert', source: 'status', operator: 'eq', value: '200' }],
    });
    const merged = syncStepRequest(current, source);
    // 结构与方法 / 路径 / 认证 / 后置操作整体取源
    expect(merged.method).toBe('PUT');
    expect(merged.path).toBe('/orders/{id}/items');
    expect(merged.auth).toEqual(source.auth);
    expect(merged.post).toEqual(source.post);
    // 参数按名保留现值；补新增；本地新增保留在尾部（WHTEST-2038），不再删本地字段
    expect(merged.query.map((row) => [row.key, row.value])).toEqual([
      ['page', '9'],
      ['expand', 'items'],
      ['gone', 'x'],
    ]);
    expect(merged.headers.map((row) => [row.key, row.value, row.enabled])).toEqual([['X-Auth', 'Bearer local', true]]);
    expect(merged.pathParams).toEqual([{ name: 'id', value: '42' }]);
    // json 请求体按顶层键合并：同名保留现值、补源新增，本地新增键保留（WHTEST-2038）
    expect(JSON.parse(merged.body)).toEqual({ page: 9, size: 20, extra: 1 });
  });

  it('falls back to the source body when json is unparseable and merges form rows by key', () => {
    const current = req({ method: 'POST', path: '/f', bodyType: 'json', body: 'not-json{{v}}' });
    const source = req({ method: 'POST', path: '/f', bodyType: 'json', body: '{"a": 1}' });
    expect(syncStepRequest(current, source).body).toBe('{"a": 1}'); // 解析不了就整体取源原文

    const curForm = req({ method: 'POST', path: '/f', bodyType: 'form', body: '{"user": "local", "keep": "1"}' });
    const srcForm = req({ method: 'POST', path: '/f', bodyType: 'form', body: '{"user": "src", "new": "2"}' });
    const merged = syncStepRequest(curForm, srcForm);
    // 本地新增键保留（WHTEST-2038）：源删掉的本地键不再被同步删除
    expect(JSON.parse(merged.body)).toEqual({ user: 'local', new: '2', keep: '1' });
  });

  it('does not mutate the inputs', () => {
    const current = emptyRequest();
    current.query = [{ id: 'a', key: 'page', value: '9', enabled: true }];
    const source = req({ method: 'GET', path: '/x', query: [{ key: 'page', value: '1' }] });
    const merged = syncStepRequest(current, source);
    expect(merged.query[0].value).toBe('9');
    expect(current.query[0].value).toBe('9');
    expect(source.query[0].value).toBe('1');
  });
});
