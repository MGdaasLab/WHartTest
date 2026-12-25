/**
 * 项目卡片负责人头像的身份解析（零依赖叶子，WHTEST-1249）。
 *
 * 卡片、顶栏头像、成员列表用的是同一个 UserAvatar：颜色按用户稳定种子取（D28：avatarSeed → userId → email → 显示名），
 * 形态只在 role 非空时是「实心 + 名字首字」。此前卡片有两处自己拼：
 * - role 写成 `ownerMember?.systemRole`：成员表到货才给 role，同一位负责人在没有成员表的卡片上是「洪针」浅底两字、
 *   在有成员表的卡片上是「孙」实心一字；
 * - 种子先取项目列表的 ownerAvatarSeed：它只是列表尽力而为的值（负责人没对上账号时就是显示名本身），把登录用户
 *   自己的真实种子——顶栏头像用的那个——挡在后面，颜色跟着名字散列走，与右上角头像不同色。
 *
 * 这里收口成一条口径：负责人是谁，就整份取谁的那份身份记录交给 UserAvatar——
 * 1. 负责人是当前登录用户（按账号 id 认定；没绑定账号时按显示名 / 邮箱认定）：只取登录用户的那份——种子 / id / 邮箱
 *    与顶栏头像交给 UserAvatar 的入参一致，列表里那些可能只是显示名的种子不再挡在前面；
 * 2. 否则取成员表里负责人那一行（与成员列表同源），再退到项目列表的负责人字段；
 * 3. role 恒为非空：负责人头像永远是「实心 + 名字首字」，不随成员表是否到货变化。
 */
import type { Project, ProjectMember } from './ProjectsPage.types';

export interface OwnerAvatarIdentity {
  /** 用户上传的头像；没有就 null，UserAvatar 回落文字头像。 */
  avatarUrl: string | null;
  avatarSeed?: string;
  userId?: string;
  email?: string;
  /** 头像旁边显示的名字，也是文字头像取字的名字：项目列表的负责人名，退到成员表里的名字。 */
  displayName: string;
  /** 恒非空：UserAvatar 的 role 只决定「实心 + 名字首字」形态，不参与取色。 */
  role: string;
}

/** 当前登录用户（/auth/me）里头像用得到的字段；顶栏 UserMenu 用的也是这几项。 */
export interface OwnerAvatarViewer {
  id: string;
  name: string;
  email: string;
  avatarUrl?: string | null;
  avatarSeed?: string;
}

export interface OwnerAvatarProject {
  owner: string;
  ownerUserId?: string;
  ownerAvatarUrl?: string | null;
  ownerAvatarSeed?: string;
}

/** 负责人头像的形态开关（非空即可）：成员表没到货时也保持与顶栏头像同一形态。 */
const OWNER_ROLE = 'owner';

/** 没有负责人名时的占位，与卡片上显示的占位一致。 */
const UNKNOWN_OWNER = '—';

function firstText(...values: Array<string | null | undefined>): string | undefined {
  for (const value of values) {
    const cleaned = (value ?? '').trim();
    if (cleaned) return cleaned;
  }
  return undefined;
}

/** 负责人在成员表里的那一行：先认 owner 标记，再按项目列表的负责人名对。 */
export function resolveOwnerMember(
  project: Pick<Project, 'owner'>,
  members?: readonly ProjectMember[],
): ProjectMember | undefined {
  return (
    members?.find((member) => member.owner) ??
    members?.find((member) => member.name === project.owner)
  );
}

/**
 * 解析项目卡片负责人头像要用的那一份身份：与顶栏头像 / 成员列表同源，且不随成员表是否到货变化。
 * 有没有成员表，同一位负责人解析出的身份完全相同。
 */
export function resolveOwnerAvatarIdentity(
  project: OwnerAvatarProject,
  members: readonly ProjectMember[] | undefined,
  currentUser: OwnerAvatarViewer | null | undefined,
): OwnerAvatarIdentity {
  const ownerMember = resolveOwnerMember(project, members);
  const ownerDisplay = project.owner || ownerMember?.name || UNKNOWN_OWNER;
  // 负责人绑定到的账号；没绑定（两处都没有 id）时才退到按显示名 / 邮箱认登录用户。
  const boundUserId = firstText(ownerMember?.userId, project.ownerUserId);
  const isSelf =
    currentUser != null &&
    ownerDisplay !== UNKNOWN_OWNER &&
    (boundUserId !== undefined
      ? boundUserId === currentUser.id
      : ownerDisplay === currentUser.name || ownerDisplay === currentUser.email);
  if (isSelf && currentUser) {
    // 登录用户的那一份：种子 / id / 邮箱与顶栏 UserMenu 交给 UserAvatar 的入参一致（同一人必同色）。
    // 上传头像的地址仍按新到旧取（成员行 → 列表 → 登录用户）。
    return {
      avatarUrl: ownerMember?.avatarUrl ?? project.ownerAvatarUrl ?? currentUser.avatarUrl ?? null,
      avatarSeed: firstText(currentUser.avatarSeed),
      userId: currentUser.id,
      email: currentUser.email,
      displayName: ownerDisplay,
      role: OWNER_ROLE,
    };
  }
  return {
    avatarUrl: ownerMember?.avatarUrl ?? project.ownerAvatarUrl ?? null,
    avatarSeed: firstText(ownerMember?.avatarSeed, project.ownerAvatarSeed),
    userId: firstText(ownerMember?.userId, project.ownerUserId),
    email: undefined,
    displayName: ownerDisplay,
    role: OWNER_ROLE,
  };
}
