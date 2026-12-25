/**
 * apiModelRefs 的纯函数单测：引用收集、文档展开（环保护 / 深度 / 派生行标记）、
 * 请求体示例装配（类型占位、点路径嵌套、模型展开、根引用）。
 */
import { describe, expect, it } from 'vitest';

import {
  buildBodyExampleJson,
  collectModelIds,
  expandDocFieldRows,
} from './apiModelRefs';
import type { ApiModelRow } from './apiModelRefs';

const USER: ApiModelRow = {
  id: 'mdl-user',
  name: 'User',
  fields: [
    { name: 'id', type: 'integer', required: true, description: '' },
    { name: 'profile', type: 'object', required: false, description: '', modelId: 'mdl-profile' },
  ],
};

const PROFILE: ApiModelRow = {
  id: 'mdl-profile',
  name: 'Profile',
  fields: [{ name: 'nickname', type: 'string', required: false, description: '' }],
};

const LOOP_A: ApiModelRow = {
  id: 'mdl-a',
  name: 'A',
  fields: [{ name: 'b', type: 'object', required: false, description: '', modelId: 'mdl-b' }],
};

const LOOP_B: ApiModelRow = {
  id: 'mdl-b',
  name: 'B',
  fields: [{ name: 'a', type: 'object', required: false, description: '', modelId: 'mdl-a' }],
};

const MAP: Record<string, ApiModelRow> = {
  'mdl-user': USER,
  'mdl-profile': PROFILE,
  'mdl-a': LOOP_A,
  'mdl-b': LOOP_B,
};

describe('collectModelIds', () => {
  it('去重保序，忽略空引用与非对象行', () => {
    expect(
      collectModelIds([
        { name: 'a', modelId: 'mdl-2' },
        { name: 'b', modelId: 'mdl-1' },
        { name: 'c', modelId: 'mdl-2' },
        { name: 'd' },
        'junk',
        { name: 'e', modelId: '  ' },
      ]),
    ).toEqual(['mdl-2', 'mdl-1']);
    expect(collectModelIds(null)).toEqual([]);
    expect(collectModelIds(undefined)).toEqual([]);
  });
});

describe('expandDocFieldRows', () => {
  it('普通行原样透出（depth 0、无派生）', () => {
    const rows = expandDocFieldRows([{ name: 'a', type: 'string', required: true, description: 'x' }], MAP);
    expect(rows).toEqual([
      { name: 'a', type: 'string', required: true, description: 'x', modelId: '', refName: '', depth: 0, refChild: false },
    ]);
    expect(expandDocFieldRows([{ name: '' }], MAP)).toEqual([]);
    expect(expandDocFieldRows(null, MAP)).toEqual([]);
  });

  it('引用行展开模型字段：缩进一层、派生标记、模型名随行；嵌套引用继续深入', () => {
    const rows = expandDocFieldRows([{ name: 'user', type: 'object', modelId: 'mdl-user' }], MAP);
    // user → 模型字段（深度 1）→ profile 是引用行（refName 带模型名）→ 其字段深度 2
    expect(rows.map((row) => [row.name, row.depth, row.refChild, row.refName])).toEqual([
      ['user', 0, false, 'User'],
      ['id', 1, true, ''],
      ['profile', 1, true, 'Profile'],
      ['nickname', 2, true, ''],
    ]);
  });

  it('互相引用的模型沿路径断环，不炸栈', () => {
    const rows = expandDocFieldRows([{ name: 'a', modelId: 'mdl-a' }], MAP);
    // a → b（深度 1）→ a（b 的字段引用 A，A 已在路径上，断环）
    const names = rows.map((row) => row.name);
    expect(names).toEqual(['a', 'b', 'a']);
  });

  it('模型缺失的引用行保原样、不派生子行（refName 空、modelId 保留）', () => {
    const rows = expandDocFieldRows([{ name: 'x', type: 'object', modelId: 'mdl-gone' }], MAP);
    expect(rows).toHaveLength(1);
    expect(rows[0]).toMatchObject({ name: 'x', modelId: '', refName: '', refChild: false });
  });
});

describe('buildBodyExampleJson', () => {
  it('单一根引用行：请求体就是那个模型的对象', () => {
    const json = buildBodyExampleJson([{ name: 'User', type: 'object', modelId: 'mdl-user' }], MAP);
    expect(JSON.parse(json ?? '')).toEqual({ id: 0, profile: { nickname: '' } });
  });

  it('多行按类型给占位值', () => {
    const json = buildBodyExampleJson(
      [
        { name: 'count', type: 'integer' },
        { name: 'on', type: 'boolean' },
        { name: 'tags', type: 'array<string>' },
        { name: 'file', type: 'file' },
        { name: 'mystery' },
      ],
      MAP,
    );
    expect(JSON.parse(json ?? '')).toEqual({
      count: 0,
      on: false,
      tags: [''],
      file: 'file.bin',
      mystery: '',
    });
  });

  it('点路径嵌套：category.id 与 tags[].id', () => {
    const json = buildBodyExampleJson(
      [
        { name: 'category.id', type: 'integer' },
        { name: 'category.name', type: 'string' },
        { name: 'tags[].id', type: 'integer' },
      ],
      MAP,
    );
    expect(JSON.parse(json ?? '')).toEqual({
      category: { id: 0, name: '' },
      tags: [{ id: 0 }],
    });
  });

  it('多行里的引用行展开成模型对象（嵌套引用继续）', () => {
    const json = buildBodyExampleJson(
      [
        { name: 'user', type: 'object', modelId: 'mdl-user' },
        { name: 'note', type: 'string' },
      ],
      MAP,
    );
    expect(JSON.parse(json ?? '')).toEqual({
      user: { id: 0, profile: { nickname: '' } },
      note: '',
    });
  });

  it('引用模型自身字段互引时断环；没有可装配行返回 null', () => {
    const loop = buildBodyExampleJson([{ name: 'a', modelId: 'mdl-a' }], MAP);
    expect(JSON.parse(loop ?? '')).toEqual({ b: { a: {} } });
    expect(buildBodyExampleJson([{ name: '' }], MAP)).toBeNull();
    expect(buildBodyExampleJson([], MAP)).toBeNull();
    expect(buildBodyExampleJson(null, null)).toBeNull();
  });
});
