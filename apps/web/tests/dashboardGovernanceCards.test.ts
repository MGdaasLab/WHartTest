/**
 * 仪表盘治理三卡（成员 / 组织 / 角色）与侧栏菜单同口径（WHTEST-1207）。
 *
 * 原缺陷：routes.ts 的三条治理菜单按「本模块 view ∪ 任一治理资源写动作」放行（WHTEST-730，与服务端
 * _USERS_READ_POINTS / _ORGS_READ_POINTS / _ROLES_READ_POINTS 同口径），而 Dashboard.caps.ts 的
 * canUsers / canOrgs / canRoles 只认 *.view——仅持 user.create / org.edit / role.delete 等写点的细分角色
 * 「有菜单没卡片」。
 *
 * 这里直接驱动纯函数 dashboardCaps，并拿 routes.ts 的菜单声明逐点对账：菜单放行的每个点都必须点亮卡片；
 * 菜单不放行的点（其它资源的点、模块级别名）不得点亮卡片——卡片入口显隐不宽于鉴权口径。
 */
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { stripTypeScriptTypes } from 'node:module';
import {
  CAP,
  CAPABILITY_POINTS,
  holds,
  holdsAny,
  type CapabilityReader,
} from '../src/host/capabilities.ts';

const webSrc = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src');
const read = (rel: string): string => fs.readFileSync(path.join(webSrc, rel), 'utf8');

type Caps = Record<string, boolean>;

/** Dashboard.caps.ts 只依赖 host/capabilities（打包器口径的无扩展名导入）：沿用 platformCapabilityWiring 的写法，剥掉 import 后求值。 */
function loadDashboardCaps(): (can: CapabilityReader) => Caps {
  const js = stripTypeScriptTypes(read('pages/dashboard/Dashboard.caps.ts'))
    .replace(/^import[^\n]*\n/gm, '')
    .replace(/^export /gm, '');
  return new Function('CAP', 'holds', 'holdsAny', js + '\nreturn dashboardCaps;')(CAP, holds, holdsAny);
}

const dashboardCaps = loadDashboardCaps();

/** 只认给定能力位的 can；其余一律 false（与 composition 未下发时同口径）。 */
const canWith =
  (...held: string[]): CapabilityReader =>
  (flag: string): boolean =>
    held.includes(flag);

const routes = read('routes.ts');

const GOVERNANCE_CARDS = [
  { routeId: 'settings-users', cap: 'canUsers', label: '成员卡片' },
  { routeId: 'settings-orgs', cap: 'canOrgs', label: '组织卡片' },
  { routeId: 'settings-roles', cap: 'canRoles', label: '角色卡片' },
] as const;

/** routes.ts 的治理写点常量（三条菜单共用）。 */
function governanceWritePoints(): string[] {
  const match = /const GOVERNANCE_WRITE_POINTS = \[([\s\S]*?)\] as const;/.exec(routes);
  assert.ok(match, 'routes.ts 应保留 GOVERNANCE_WRITE_POINTS 常量');
  return [...match[1].matchAll(/'([^']+)'/g)].map((point) => point[1]);
}

/** routes.ts 里某条菜单的 capability 声明，展开 ...GOVERNANCE_WRITE_POINTS。 */
function routeMenuPoints(routeId: string): string[] {
  const start = routes.indexOf("id: '" + routeId + "'");
  assert.ok(start >= 0, 'routes.ts 缺少菜单 ' + routeId);
  const next = routes.indexOf('\n  {', start + 1);
  const chunk = routes.slice(start, next < 0 ? undefined : next);
  const declaration = /capability:\s*\[([^\]]*)\]/.exec(chunk);
  assert.ok(declaration, '菜单 ' + routeId + ' 应声明 capability');
  const points = [...declaration[1].matchAll(/'([^']+)'/g)].map((point) => point[1]);
  if (declaration[1].includes('...GOVERNANCE_WRITE_POINTS')) points.push(...governanceWritePoints());
  return points;
}

test('WHTEST-1207：仅持治理写点的细分角色（有侧栏菜单）在仪表盘同样看到成员 / 组织 / 角色三卡', () => {
  // 缺陷单里的复现角色：只勾 role.create。
  const roleCreator = dashboardCaps(canWith(CAP.role.create));
  assert.deepEqual(
    { canUsers: roleCreator.canUsers, canOrgs: roleCreator.canOrgs, canRoles: roleCreator.canRoles },
    { canUsers: true, canOrgs: true, canRoles: true },
  );

  const writePoints = governanceWritePoints();
  assert.ok(writePoints.length >= 11, '治理写点应覆盖成员 / 组织 / 角色三个资源');
  for (const point of writePoints) {
    const caps = dashboardCaps(canWith(point));
    for (const { cap, label } of GOVERNANCE_CARDS) {
      assert.equal(caps[cap], true, '只持 ' + point + ' 时' + label + ' 应显示（侧栏菜单对该点放行）');
    }
  }
});

/** 三张治理卡的显隐，便于整组比对。 */
const governanceCards = (...held: string[]): Record<string, boolean> => {
  const caps = dashboardCaps(canWith(...held));
  return { canUsers: caps.canUsers, canOrgs: caps.canOrgs, canRoles: caps.canRoles };
};

test('只读点照旧：*.view 只点亮本模块的卡片（只读用户的菜单口径不变），无任何能力位时三卡都不显示', () => {
  assert.deepEqual(governanceCards(CAP.user.view), { canUsers: true, canOrgs: false, canRoles: false });
  assert.deepEqual(governanceCards(CAP.org.view), { canUsers: false, canOrgs: true, canRoles: false });
  assert.deepEqual(governanceCards(CAP.role.view), { canUsers: false, canOrgs: false, canRoles: true });
  assert.deepEqual(governanceCards(), { canUsers: false, canOrgs: false, canRoles: false });
});

test('逐点对账 routes.ts：三条治理菜单放行的每个点都点亮对应卡片', () => {
  for (const { routeId, cap, label } of GOVERNANCE_CARDS) {
    const points = routeMenuPoints(routeId);
    assert.ok(points.length >= 12, '菜单 ' + routeId + ' 的口径应为本模块 view ∪ 治理写点');
    for (const point of points) {
      assert.equal(dashboardCaps(canWith(point))[cap], true, '菜单 ' + routeId + ' 放行 ' + point + '，' + label + ' 也应显示');
    }
  }
});

test('卡片入口不宽于鉴权口径：菜单不放行的点不点亮治理三卡', () => {
  const menuPoints = new Set(GOVERNANCE_CARDS.flatMap(({ routeId }) => routeMenuPoints(routeId)));
  const aliases = ['user.manage', 'org.manage', 'role.manage'];
  const outside = [...CAPABILITY_POINTS, ...aliases].filter((point) => !menuPoints.has(point));
  assert.ok(outside.length > 20, '冻结清单里应有大量不在治理口径内的点可供反例');
  for (const point of outside) {
    const caps = dashboardCaps(canWith(point));
    for (const { cap, label } of GOVERNANCE_CARDS) {
      assert.equal(caps[cap], false, point + ' 不在治理菜单口径内，不应点亮' + label);
    }
  }
  // 邻近资源的反例点名：只持 view 的只读用户靠上面的 view 用例保证，这里点名最易误放行的几个。
  for (const point of [CAP.project.view, CAP.oplog.read, CAP.aiModel.view, 'user.manage', 'approval.view']) {
    assert.equal(dashboardCaps(canWith(point)).canUsers, false, point + ' 不应点亮成员卡片');
  }
});

test('源码守卫：治理三卡按 any 口径逐点写全（与 canNodes / canNotifications 同写法），不再只认 *.view', () => {
  const src = read('pages/dashboard/Dashboard.caps.ts');
  for (const view of ['user.view', 'org.view', 'role.view']) {
    assert.doesNotMatch(
      src,
      new RegExp('holds\\(can, CAP\\.' + view.replace('.', '\\.') + '\\)'),
      view + ' 不得再以单点 holds 判定卡片入口',
    );
  }
  for (const view of ['user.view', 'org.view', 'role.view']) {
    assert.match(src, new RegExp('holdsAny\\(can, CAP\\.' + view.replace('.', '\\.') + '[,\\s]'));
  }
});
