import assert from 'node:assert/strict';
import test from 'node:test';
import {
  memberPickLabel,
  resolveMemberPick,
  type MemberPickCandidate,
} from '../src/pages/projects/ProjectsPage.memberPick.ts';

const CANDIDATES: MemberPickCandidate[] = [
  { id: 'u-1', displayName: '李雷', email: 'lilei@example.com' },
  { id: 'u-2', displayName: '韩梅梅', email: '' },
  { id: 'u-3', displayName: '王五', email: 'Wang5@Example.com' },
];

test('empty or whitespace-only input resolves to empty', () => {
  assert.equal(resolveMemberPick('', CANDIDATES).kind, 'empty');
  assert.equal(resolveMemberPick('   ', CANDIDATES).kind, 'empty');
});

test('matches by display name', () => {
  assert.deepEqual(resolveMemberPick('李雷', CANDIDATES), {
    kind: 'matched',
    id: 'u-1',
    name: '李雷',
  });
});

test('matches by email case-insensitively', () => {
  assert.deepEqual(resolveMemberPick('wang5@example.com', CANDIDATES), {
    kind: 'matched',
    id: 'u-3',
    name: '王五',
  });
});

test('matches by "姓名 (邮箱)" label', () => {
  assert.deepEqual(resolveMemberPick('李雷 (lilei@example.com)', CANDIDATES), {
    kind: 'matched',
    id: 'u-1',
    name: '李雷',
  });
});

test('input that matches no candidate resolves to not-found', () => {
  assert.equal(resolveMemberPick('赵六', CANDIDATES).kind, 'not-found');
  assert.equal(resolveMemberPick('韩梅梅 (han@example.com)', CANDIDATES).kind, 'not-found');
});

test('several candidates sharing a name without email resolve to ambiguous', () => {
  const duplicates: MemberPickCandidate[] = [
    { id: 'u-a', displayName: '双双', email: '' },
    { id: 'u-b', displayName: '双双', email: '' },
  ];
  assert.equal(resolveMemberPick('双双', duplicates).kind, 'ambiguous');
});

test('memberPickLabel uses "姓名 (邮箱)" when there is an email, name otherwise', () => {
  assert.equal(
    memberPickLabel({ displayName: '李雷', email: 'lilei@example.com' }),
    '李雷 (lilei@example.com)',
  );
  assert.equal(memberPickLabel({ displayName: '韩梅梅', email: '' }), '韩梅梅');
});
