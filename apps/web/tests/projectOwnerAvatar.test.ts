/**
 * WHTEST-1249：项目管理页卡片上的负责人头像与顶栏头像同源——同一位负责人在任何卡片上都是「实心 + 名字首字」，
 * 颜色与该用户头像（顶栏 UserMenu）的颜色一致。
 *
 * 根因（两处都在卡片上，全局头像规则不动）：
 * - role 写成 `ownerMember?.systemRole`：成员表到货才是实心首字，没到货就退成「浅底 + 名字后两位」；
 * - 种子先取项目列表的 ownerAvatarSeed：负责人没对上账号时它就是显示名本身，把登录用户自己的真实种子（顶栏用的那个）
 *   挡在后面，颜色跟着名字散列走。
 * 解析收口在零依赖的 pages/projects/ProjectsPage.ownerAvatar.ts，这里直接驱动；卡片本体读源码做文本守卫。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { resolveAvatarSeed, resolveAvatarTone } from '../src/host/userAvatarUtils.ts';
import {
  resolveOwnerAvatarIdentity,
  resolveOwnerMember,
  type OwnerAvatarIdentity,
  type OwnerAvatarViewer,
} from '../src/pages/projects/ProjectsPage.ownerAvatar.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string) => fs.readFileSync(path.join(webSrc, rel), 'utf8');

/** 顶栏头像（UserMenu）交给 UserAvatar 的入参口径：/auth/me 的 avatarSeed / id / email / name。 */
const topBarTone = (viewer: OwnerAvatarViewer): string =>
  resolveAvatarTone(
    resolveAvatarSeed({
      avatarSeed: viewer.avatarSeed,
      userId: viewer.id,
      email: viewer.email,
      displayName: viewer.name,
    }),
  );

const toneOf = (identity: OwnerAvatarIdentity): string => resolveAvatarTone(resolveAvatarSeed(identity));

/** 找一个与「显示名当种子」不同色的真实种子：截图里卡片按名字散列出的蓝 ≠ 顶栏头像的绿。 */
function seedWithToneDifferentFrom(displayName: string): string {
  const nameTone = resolveAvatarTone(displayName);
  const seed = Array.from({ length: 64 }, (_, index) => `seed-${index}`).find(
    (candidate) => resolveAvatarTone(candidate) !== nameTone,
  );
  assert.ok(seed, '应能找到一个与显示名散列不同色的种子');
  return seed;
}

const sun: OwnerAvatarViewer = {
  id: 'u-sun',
  name: '孙洪针',
  email: 'sun@example.com',
  avatarSeed: seedWithToneDifferentFrom('孙洪针'),
};

test('resolveOwnerMember：先认 owner 标记，再按项目列表的负责人名对；没有成员表就没有', () => {
  const marked = { name: '段先生', userId: 'u-duan', systemRole: '成员', owner: true };
  const named = { name: '孙洪针', userId: 'u-sun', systemRole: '管理员', owner: false };
  assert.equal(resolveOwnerMember({ owner: '段先生' }, [named, marked]), marked, '先认 owner 标记');
  assert.equal(resolveOwnerMember({ owner: '孙洪针' }, [named, marked]), marked, 'owner 标记优先于按名字对');
  assert.equal(
    resolveOwnerMember({ owner: '孙洪针' }, [named, { ...marked, owner: false }]),
    named,
    '没人带 owner 标记时按项目列表的负责人名对',
  );
  assert.equal(resolveOwnerMember({ owner: '孙洪针' }, undefined), undefined);
  assert.equal(resolveOwnerMember({ owner: '张三' }, [named]), undefined, '没人带 owner 标记、名字也对不上就没有');
  assert.equal(resolveOwnerMember({ owner: '张三' }, [marked]), marked, '有 owner 标记就不看名字');
  assert.equal(resolveOwnerMember({ owner: '张三' }, []), undefined);
});

test('同一位负责人：有 / 没有成员表，卡片头像解析出完全相同的身份（同色、同形态）', () => {
  const project = { owner: '孙洪针', ownerUserId: 'u-sun', ownerAvatarSeed: sun.avatarSeed };
  const withMembers = resolveOwnerAvatarIdentity(
    project,
    [{ name: '孙洪针', userId: 'u-sun', systemRole: '管理员', owner: true, avatarSeed: sun.avatarSeed }],
    null,
  );
  const withoutMembers = resolveOwnerAvatarIdentity(project, undefined, null);
  assert.deepEqual(withoutMembers, withMembers);
  assert.equal(withoutMembers.role, 'owner');
  assert.notEqual(withoutMembers.role, '', 'role 恒非空：始终是「实心 + 名字首字」形态');
});

test('WHTEST-1249 复现：登录用户是负责人、列表只给到显示名当种子——卡片颜色仍与顶栏头像一致', () => {
  // 服务端在负责人没对上账号时的兜底：ownerAvatarSeed = 显示名本身。
  const project = { owner: '孙洪针', ownerUserId: '', ownerAvatarSeed: '孙洪针' };
  const identity = resolveOwnerAvatarIdentity(project, undefined, sun);

  // 修复前卡片拿显示名当种子：按名字散列出的颜色与顶栏头像不是一个颜色（截图里的蓝 vs 绿）。
  assert.notEqual(resolveAvatarTone('孙洪针'), topBarTone(sun));

  assert.equal(identity.avatarSeed, sun.avatarSeed, '与顶栏头像同一个种子');
  assert.equal(identity.userId, sun.id);
  assert.equal(identity.email, sun.email);
  assert.equal(identity.displayName, '孙洪针', '取字的名字仍是卡片上显示的负责人名');
  assert.equal(toneOf(identity), topBarTone(sun), '卡片负责人头像颜色 = 顶栏该用户头像颜色');
  assert.notEqual(toneOf(identity), resolveAvatarTone('孙洪针'));

  // 成员表到货后也是同一份：三处（卡片无成员表 / 卡片有成员表 / 顶栏）同色。
  const withMembers = resolveOwnerAvatarIdentity(
    { ...project, ownerAvatarUrl: null },
    [{ name: '孙洪针', userId: '', systemRole: '成员', owner: true, avatarSeed: '孙洪针', avatarUrl: null }],
    sun,
  );
  assert.equal(toneOf(withMembers), topBarTone(sun));
});

test('登录用户自己没有种子时也不用列表里的显示名种子顶替：按 id / 邮箱回落，与顶栏头像同一口径', () => {
  const noSeed: OwnerAvatarViewer = { ...sun, avatarSeed: '' };
  const identity = resolveOwnerAvatarIdentity(
    { owner: '孙洪针', ownerUserId: 'u-sun', ownerAvatarSeed: '孙洪针' },
    [{ name: '孙洪针', userId: 'u-sun', systemRole: '成员', owner: true, avatarSeed: '孙洪针' }],
    noSeed,
  );
  assert.equal(identity.avatarSeed, undefined, '不拿显示名种子顶替');
  assert.equal(identity.userId, 'u-sun');
  assert.equal(identity.email, noSeed.email);
  assert.equal(toneOf(identity), topBarTone(noSeed), '卡片颜色 = 顶栏颜色');
});

test('上传过的头像：卡片与顶栏用同一张（有 / 没有成员表都取到），刚拉回来的地址更新时以它为准', () => {
  const withPic: OwnerAvatarViewer = { ...sun, avatarUrl: '/api/v1/users/u-sun/avatar?v=3' };
  const project = { owner: '孙洪针', ownerUserId: 'u-sun', ownerAvatarSeed: '孙洪针', ownerAvatarUrl: null };
  assert.equal(resolveOwnerAvatarIdentity(project, undefined, withPic).avatarUrl, withPic.avatarUrl);
  assert.equal(
    resolveOwnerAvatarIdentity(project, [{ name: '孙洪针', userId: 'u-sun', systemRole: '成员', owner: true, avatarUrl: null }], withPic)
      .avatarUrl,
    withPic.avatarUrl,
  );
  assert.equal(
    resolveOwnerAvatarIdentity(
      project,
      [{ name: '孙洪针', userId: 'u-sun', systemRole: '成员', owner: true, avatarUrl: '/api/v1/users/u-sun/avatar?v=4' }],
      withPic,
    ).avatarUrl,
    '/api/v1/users/u-sun/avatar?v=4',
  );
});

test('负责人是别人：成员表那一行优先（与成员列表同源），没有成员表退到项目列表的负责人字段', () => {
  const duan = { owner: '段先生', ownerUserId: 'u-duan', ownerAvatarSeed: 'seed-duan', ownerAvatarUrl: '/a/duan.png' };
  const row = {
    name: '段先生',
    userId: 'u-duan',
    systemRole: '成员',
    owner: true,
    avatarSeed: 'seed-duan',
    avatarUrl: '/a/duan.png?v=2',
  };
  const fromMember = resolveOwnerAvatarIdentity(duan, [row], sun);
  assert.equal(fromMember.avatarUrl, '/a/duan.png?v=2');
  assert.equal(fromMember.avatarSeed, 'seed-duan');
  assert.equal(fromMember.userId, 'u-duan');
  assert.equal(fromMember.email, undefined, '别人的邮箱不臆造');
  assert.equal(fromMember.displayName, '段先生');

  const fromProject = resolveOwnerAvatarIdentity(duan, undefined, sun);
  assert.equal(fromProject.avatarUrl, '/a/duan.png');
  assert.equal(fromProject.avatarSeed, 'seed-duan');
  assert.equal(fromProject.userId, 'u-duan');
  assert.equal(toneOf(fromProject), toneOf(fromMember), '有 / 没有成员表同色（同一个账号的稳定种子）');

  // 绑定在别的账号上：就算与登录用户同名，也不是登录用户。
  const sameName = resolveOwnerAvatarIdentity(
    { ...duan, owner: '孙洪针', ownerUserId: 'u-other', ownerAvatarSeed: 'seed-other' },
    [{ name: '孙洪针', userId: 'u-other', systemRole: '成员', owner: true, avatarSeed: 'seed-other' }],
    sun,
  );
  assert.equal(sameName.avatarSeed, 'seed-other');
  assert.equal(sameName.email, undefined);
});

test('没绑定账号时按显示名 / 邮箱认出登录用户；负责人未知时不乱认', () => {
  const byName = resolveOwnerAvatarIdentity({ owner: '孙洪针', ownerAvatarSeed: '孙洪针' }, undefined, sun);
  assert.equal(byName.avatarSeed, sun.avatarSeed);

  const byEmail = resolveOwnerAvatarIdentity({ owner: 'sun@example.com' }, undefined, sun);
  assert.equal(byEmail.avatarSeed, sun.avatarSeed);
  assert.equal(byEmail.displayName, 'sun@example.com');

  const unknown = resolveOwnerAvatarIdentity({ owner: '' }, [], sun);
  assert.equal(unknown.displayName, '—');
  assert.equal(unknown.avatarSeed, undefined);
  assert.equal(unknown.userId, undefined);
  assert.equal(unknown.email, undefined);
  assert.equal(unknown.avatarUrl, null);
  assert.equal(unknown.role, 'owner', '未知负责人也是非空 role');

  const nobody = resolveOwnerAvatarIdentity({ owner: '孙洪针', ownerUserId: 'u-sun', ownerAvatarSeed: 'seed-x' }, undefined, null);
  assert.equal(nobody.avatarSeed, 'seed-x', '没有登录用户信息时只认项目列表给的种子');
  assert.equal(nobody.role, 'owner');
});

test('UserAvatar 的形态合同：role 非空即「实心 + 名字首字」，颜色只看用户种子（D28）', () => {
  const avatar = read('host/UserAvatar.tsx');
  assert.match(avatar, /const effectiveRole = \(role \?\? ''\)\.trim\(\);/);
  assert.match(avatar, /const roleMode = effectiveRole\.length > 0;/);
  assert.match(avatar, /const avatarText = roleMode \? roleInitial\(displayName, email\) : monogram\.text;/);
  assert.match(avatar, /if \(nameChars\.length > 0\) return nameChars\[0\];/, '首字 = 名字的第一个码点');
  assert.match(avatar, /const avatarStyle = toneStyle;/, 'role 不参与取色');
});

test('项目卡片接线：负责人头像的身份整份来自叶子，不再按成员表条件给 role', () => {
  const parts = read('pages/projects/ProjectsPage.parts.tsx');
  // 源文件已统一双引号风格，守卫同时接受两种引号，避免纯格式化把守卫打断（基线既有失败修复）。
  assert.match(parts, /import \{ resolveOwnerAvatarIdentity \} from ["']\.\/ProjectsPage\.ownerAvatar["'];/);
  assert.match(
    parts,
    // 实参换行是既有格式化风格，守卫按「同一段接线、中间只有空白与换行」匹配。
    /const ownerAvatar = resolveOwnerAvatarIdentity\(\s*project,\s*memberList,\s*currentUser,?\s*\);\s*const ownerDisplay = ownerAvatar\.displayName;/,
  );
  assert.match(
    parts,
    /<UserAvatar\s+size="xs"\s+className="projects-owner-avatar"\s+avatarUrl=\{ownerAvatar\.avatarUrl\}\s+avatarSeed=\{ownerAvatar\.avatarSeed\}\s+userId=\{ownerAvatar\.userId\}\s+email=\{ownerAvatar\.email\}\s+displayName=\{ownerAvatar\.displayName\}\s+role=\{ownerAvatar\.role\}\s*\/>/,
  );
  // 修复前的两处自己拼：按成员表条件给 role、在卡片里现拼负责人身份。
  assert.doesNotMatch(parts, /role=\{ownerMember\?\.systemRole\}/);
  assert.doesNotMatch(parts, /ownerMember|matchedCurrentUser|ownerAvatarSeed \|\|/);

  const leaf = read('pages/projects/ProjectsPage.ownerAvatar.ts');
  assert.doesNotMatch(leaf, /^import (?!type )/m, '叶子零运行时依赖，node:test 直接驱动');
  assert.doesNotMatch(leaf, /:\s*any\b|as any\b|@ts-ignore|@ts-expect-error/);
});
