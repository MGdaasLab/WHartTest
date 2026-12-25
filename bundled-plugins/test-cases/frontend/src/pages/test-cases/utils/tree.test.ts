import { describe, expect, it } from 'vitest';
import { buildRequirementTree } from './tree';
import type { TreeReqIndexNode } from '../../../types';

const req = (id: string, overrides: Partial<TreeReqIndexNode> = {}): TreeReqIndexNode => ({
  id,
  code: id.toUpperCase(),
  title: `Requirement ${id}`,
  documentId: 'doc-1',
  documentName: 'Login document',
  moduleId: 'mod-1',
  moduleName: 'Login module',
  count: 1,
  change: '',
  ...overrides,
});

describe('requirement tree grouping', () => {
  it('groups requirements by document then module and puts fallback groups last', () => {
    const tree = buildRequirementTree([
      req('r-fallback-doc', { documentId: '', documentName: '', moduleId: '', moduleName: '' }),
      req('r2', { documentId: 'doc-0', documentName: 'A document' }),
      req('r1'),
      req('r-fallback-module', { moduleId: '', moduleName: '' }),
    ], 'zh', 'No document', 'No module');

    expect(tree.map((doc) => doc.documentName)).toEqual(['A document', 'Login document', 'No document']);
    expect(tree[1].modules.map((mod) => mod.moduleName)).toEqual(['Login module', 'No module']);
    expect(tree[1].modules[0].requirementIds).toEqual(['r1']);
    expect(tree[1].requirementIds).toEqual(['r1', 'r-fallback-module']);
  });

  it('keeps documents and functional modules from the Requirements catalog even with no cases', () => {
    const tree = buildRequirementTree([], 'zh', 'No document', 'No module', [
      {
        documentId: 'doc-z',
        documentName: 'Zeta PRD',
        modules: [
          { moduleId: 'mod-2', moduleName: 'Module B' },
          { moduleId: 'mod-1', moduleName: 'Module A' },
        ],
      },
      { documentId: 'doc-empty', documentName: 'Empty PRD', modules: [] },
    ]);
    expect(tree.map((doc) => doc.documentName)).toEqual(['Empty PRD', 'Zeta PRD']);
    expect(tree[1].modules.map((mod) => mod.moduleName)).toEqual(['Module A', 'Module B']);
    expect(tree[1].modules[0].requirements).toEqual([]);
    expect(tree[0].modules).toEqual([]);
  });

  it('attaches the change reason and keeps linked requirements under catalog groups', () => {
    const tree = buildRequirementTree(
      [req('r1', { change: 'changed', changeReason: '文档更新至 v2' })],
      'zh',
      'No document',
      'No module',
      [
        {
          documentId: 'doc-1',
          documentName: 'Login document',
          modules: [{ moduleId: 'mod-1', moduleName: 'Login module' }],
        },
      ],
    );
    expect(tree).toHaveLength(1);
    expect(tree[0].modules[0].requirements[0].changeReason).toBe('文档更新至 v2');
  });

  it('drops deleted requirement points and prunes the module left without live ones', () => {
    const tree = buildRequirementTree(
      [
        req('r1'),
        req('r9', { moduleId: 'mod-9', moduleName: 'Only deleted', change: 'deleted', changeReason: '需求已删除' }),
        req('r8', { change: 'deleted' }),
        req('r7', { changeTag: 'deleted' }),
      ],
      'zh',
      'No document',
      'No module',
    );
    expect(tree).toHaveLength(1);
    expect(tree[0].modules.map((mod) => mod.moduleName)).toEqual(['Login module']);
    expect(tree[0].requirementIds).toEqual(['r1']);
    expect(tree[0].modules[0].requirementIds).toEqual(['r1']);
    expect(tree[0].modules[0].requirements.map((row) => row.requirementId)).toEqual(['r1']);
  });

  it('carries the requirements-plugin revision tag through to the tree rows', () => {
    const tree = buildRequirementTree(
      [
        req('r1', { changeTag: 'new' }),
        req('r2', { changeTag: 'modified' }),
        req('r3', { changeTag: '' }),
      ],
      'zh',
      'No document',
      'No module',
    );
    const rows = tree[0].modules[0].requirements;
    expect(rows.map((row) => row.changeTag)).toEqual(['new', 'modified', undefined]);
  });

  // WHTEST-2228: the tree mirrors the requirement side — seeded points show up before any case
  // links them, and their snapshot merge keeps one row per requirement with the linked truth.
  it('seeds catalog requirement points and merges their linked snapshots into one row', () => {
    const tree = buildRequirementTree(
      [
        req('r1', { count: 3, change: 'changed', changeReason: '文档更新至 v2', changeTag: 'modified' }),
        req('r-moved', { moduleId: 'mod-9', moduleName: 'New module', count: 1 }),
        req('r-gone', { change: 'deleted', changeReason: '需求已删除' }),
      ],
      'zh',
      'No document',
      'No module',
      [
        {
          documentId: 'doc-1',
          documentName: 'Login document',
          modules: [
            {
              moduleId: 'mod-1',
              moduleName: 'Login module',
              requirements: [
                { id: 'r1', code: 'R1', title: 'Seeded r1', changeTag: 'modified' },
                { id: 'r-gone', code: 'RG', title: 'Seeded gone', changeTag: '' },
                { id: 'r-moved', code: 'RM', title: 'Seeded moved', changeTag: '' },
                { id: 'r-only-seed', code: 'RS', title: 'Seeded untouched', changeTag: 'new' },
              ],
            },
          ],
        },
      ],
    );
    const mod = tree[0].modules.find((item) => item.moduleId === 'mod-1')!;
    const byId = new Map(mod.requirements.map((row) => [row.requirementId, row]));
    // The merged row keeps the seed identity (code / title / revision tag) plus the snapshot
    // truth (case count and the notify mark).
    expect(byId.get('r1')).toMatchObject({
      code: 'R1',
      title: 'Seeded r1',
      caseCount: 3,
      change: 'changed',
      changeReason: '文档更新至 v2',
      changeTag: 'modified',
    });
    // A point reported deleted by the snapshot leaves the seeded position.
    expect(byId.has('r-gone')).toBe(false);
    // A point re-moduled by the snapshot moves: one row under the new module, none under the old.
    expect(byId.has('r-moved')).toBe(false);
    const moved = tree[0].modules.find((item) => item.moduleId === 'mod-9')!;
    expect(moved.requirements.map((row) => row.requirementId)).toEqual(['r-moved']);
    expect(moved.requirementIds).toEqual(['r-moved']);
    expect(mod.requirementIds).toEqual(['r1', 'r-only-seed']);
    // An untouched seed stays visible with zero cases and its revision tag.
    expect(byId.get('r-only-seed')).toMatchObject({
      title: 'Seeded untouched',
      caseCount: 0,
      change: '',
      changeTag: 'new',
    });
    // Ids stay unique across the module rows of the document.
    const ids = tree[0].modules.flatMap((item) => item.requirements.map((row) => row.requirementId));
    expect(new Set(ids).size).toBe(ids.length);
  });

  // WHTEST-2460: legacy links carry no coordinates, so each of their snapshots detaches its
  // seed (a splice). Index positions cached at seed time went stale after the first splice:
  // the next detach then deleted a neighbour's row, and a later same-module merge wrote into
  // `undefined` (`existing.caseCount = ...`) — an uncaught render error that white-screened
  // the whole plugin page (seen live on the 造价 project: 50 of 107 links were legacy).
  it('survives repeated seed detaches from coordinate-less legacy links and still merges', () => {
    const catalog = [
      {
        documentId: 'doc-1',
        documentName: 'Cost document',
        modules: [
          {
            moduleId: 'mod-1',
            moduleName: 'Cost module',
            requirements: [
              { id: 'r-a', code: 'RA', title: 'Seeded a', changeTag: '' },
              { id: 'r-b', code: 'RB', title: 'Seeded b', changeTag: '' },
              { id: 'r-c', code: 'RC', title: 'Seeded c', changeTag: '' },
            ],
          },
        ],
      },
    ];
    const legacy = { documentId: '', documentName: '', moduleId: '', moduleName: '' };
    const tree = buildRequirementTree(
      [
        // Snapshot order matters: the two coordinate-less links detach first (each a splice),
        // then a properly-coordinated snapshot merges into the now-shifted module array.
        req('r-a', { ...legacy, count: 1 }),
        req('r-b', { ...legacy, count: 1 }),
        req('r-c', { count: 2 }),
      ],
      'zh',
      'No document',
      'No module',
      catalog,
    );
    const mod = tree.find((doc) => doc.documentId === 'doc-1')!.modules[0];
    const byId = new Map(mod.requirements.map((row) => [row.requirementId, row]));
    // The coordinated snapshot still merges with its seed (seed identity + linked truth).
    expect(byId.get('r-c')).toMatchObject({ code: 'RC', title: 'Seeded c', caseCount: 2 });
    // Both detached legacy rows landed once under the fallback groups, not on their seeds.
    const fallbackDoc = tree.find((doc) => doc.documentName === 'No document')!;
    const fallbackIds = fallbackDoc.modules[0].requirements.map((row) => row.requirementId);
    expect(fallbackIds.sort()).toEqual(['r-a', 'r-b']);
    // The seed module keeps only its untouched row, and its id list matches its rows.
    expect(mod.requirements.map((row) => row.requirementId)).toEqual(['r-c']);
    expect(mod.requirementIds).toEqual(['r-c']);
    expect(fallbackDoc.requirementIds.sort()).toEqual(['r-a', 'r-b']);
    // No duplicate rows anywhere in the document.
    const ids = tree.flatMap((doc) => doc.modules.flatMap((item) => item.requirements.map((row) => row.requirementId)));
    expect(new Set(ids).size).toBe(ids.length);
  });
});
