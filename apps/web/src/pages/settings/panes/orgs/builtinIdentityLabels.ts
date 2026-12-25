/**
 * 身份域内置种子数据的按语言显示映射（WHTEST-2580，零依赖叶子）。
 *
 * 默认根组织与内置管理员的名称 / 描述是启动期播种的数据行（identity/base.py）：
 * 展示层按「当前值仍等于内置种子值」精确匹配后映射英文显示名；管理员改过名 / 改过描述
 * 之后就按用户数据原样展示。口径与 QuickChat 的内置值映射（继承默认 → Inherited）一致。
 */

export type BuiltinIdentityLanguage = 'zh' | 'en';

const ORG_NAME_EN = 'Default Organization';
const ORG_DESC_EN = 'Platform default organization; the built-in admin belongs to it.';
const ADMIN_NAME_EN = 'Admin';
const ROLE_NAME_EN = 'Platform Administrator';

const ORG_NAMES: Record<string, string> = { 默认组织: ORG_NAME_EN };
const ORG_DESCRIPTIONS: Record<string, string> = {
  '平台默认组织，内置管理员归属于此': ORG_DESC_EN,
};
// 管理员是现行种子值；段先生是旧种子值，存量部署库里仍叫这个名字，保留映射让英文界面不变。
const DISPLAY_NAMES: Record<string, string> = { 管理员: ADMIN_NAME_EN, 段先生: ADMIN_NAME_EN };
const ROLE_NAMES: Record<string, string> = { 平台管理员: ROLE_NAME_EN };

export function builtinOrgName(name: string, language: BuiltinIdentityLanguage): string {
  if (language !== 'en') return name;
  return ORG_NAMES[name] ?? name;
}

export function builtinOrgDescription(description: string, language: BuiltinIdentityLanguage): string {
  if (language !== 'en') return description;
  return ORG_DESCRIPTIONS[description] ?? description;
}

/** 内置管理员的显示名（管理员 → Admin，旧种子值段先生同样映射）；其余用户名是真实数据，原样返回。 */
export function builtinDisplayName(name: string, language: BuiltinIdentityLanguage): string {
  if (language !== 'en') return name;
  return DISPLAY_NAMES[name] ?? name;
}

/**
 * 内置管理员角色的显示名（平台管理员 → Platform Administrator）。
 * 与上面按值匹配不同：角色在界面上可改名、也可能被建出同名自定义角色，
 * 这里按「角色 id 仍是 admin 且名字仍是种子值」双匹配——管理员改过名就按用户数据展示，
 * 同名的自定义角色不会被误标（WHTEST-2603 的按值误伤不在角色上重演）。
 */
export function builtinRoleName(roleId: string, name: string, language: BuiltinIdentityLanguage): string {
  if (language !== 'en' || roleId !== 'admin') return name;
  return ROLE_NAMES[name] ?? name;
}
