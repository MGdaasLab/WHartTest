import assert from 'node:assert/strict';
import test from 'node:test';
import { buildOrgTree } from '../src/pages/settings/panes/orgs/orgUtils.ts';
import { orgTreeOptions } from '../src/pages/settings/panes/users/orgTreeOptions.ts';
import type { Organization } from '../src/pages/settings/panes/orgs/orgApi.ts';

function org(overrides: Partial<Organization> & Pick<Organization, 'id' | 'code' | 'name'>): Organization {
  return {
    tenantId: 't-1',
    description: '',
    leader: '',
    memberCount: 0,
    parentId: null,
    isRoot: false,
    status: '启用',
    createdAt: '2026-12-16',
    ...overrides,
  };
}

test('buildOrgTree accepts legacy parentId values that contain the parent code', () => {
  const items = [
    org({ id: 'ORG-ROOT-ID', code: 'ORG-ROOT-CODE', name: '根组织', isRoot: true }),
    org({ id: 'ORG-CHILD-ID', code: 'ORG-CHILD-CODE', name: '子组织', parentId: 'ORG-ROOT-CODE' }),
    org({ id: 'ORG-GRANDCHILD-ID', code: 'ORG-GRANDCHILD-CODE', name: '孙组织', parentId: 'ORG-CHILD-CODE' }),
  ];

  const branches = buildOrgTree(items);
  assert.equal(branches.length, 1);
  assert.equal(branches[0].org.id, 'ORG-ROOT-ID');
  assert.equal(branches[0].children[0]?.org.id, 'ORG-CHILD-ID');
  assert.equal(branches[0].children[0]?.children[0]?.org.id, 'ORG-GRANDCHILD-ID');
});

test('orgTreeOptions keeps the same legacy-code compatibility as the org table', () => {
  const items = [
    org({ id: 'ORG-ROOT-ID', code: 'ORG-ROOT-CODE', name: '根组织', isRoot: true }),
    org({ id: 'ORG-CHILD-ID', code: 'ORG-CHILD-CODE', name: '子组织', parentId: 'ORG-ROOT-CODE' }),
  ];

  assert.deepEqual(
    orgTreeOptions(items).map((option) => [option.org.id, option.depth]),
    [['ORG-ROOT-ID', 0], ['ORG-CHILD-ID', 1]],
  );
});
