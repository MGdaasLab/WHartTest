/**
 * 凭据配置页文案（zh / en）：强类型词典 `Record<Language, SecretsCopy>`，两种语言的键由 TypeScript 保证完全对称。
 * 契约与逻辑键（字段名、错误码、expireState 等）一律语言无关，见 shared/types.ts 与 shared/configErrors.ts。
 */
import type { Language } from '../../../host/i18n';

export interface SecretsCopy {
  title: string;
  /** 页头与空态的主操作。 */
  create: string;
  /** 列表区的无障碍名称。 */
  listAria: string;
  table: {
    name: string;
    kind: string;
    origin: string;
    username: string;
    expiry: string;
    referencedBy: string;
    updated: string;
    actions: string;
  };
  /** 三类密文的名称：「类型」列的标签，也是新建时先选的三个选项的标题。 */
  kindToken: string;
  kindKv: string;
  kindDatabase: string;
  /** 新建凭据先选类型：每个选项一句说明（决策必要信息：三者的区别）。 */
  pick: {
    tokenDesc: string;
    kvDesc: string;
    databaseDesc: string;
  };
  edit: string;
  delete: string;
  /** decryptable = false 的行：名称旁的标签，以及替代「编辑」的操作名（打开编辑弹窗重录令牌）。 */
  undecryptable: string;
  reenter: string;
  /** 有效期未填。 */
  expiryNone: string;
  expirySoon: (days: number) => string;
  expiryExpired: string;
  /** 空值占位（用户名 / 被引用 / 更新人 / 键值对行的令牌专用列）。 */
  none: string;
  loading: string;
  loadFailed: string;
  retry: string;
  emptyTitle: string;
  dialog: {
    createTitle: string;
    editTitle: string;
    name: string;
    origin: string;
    username: string;
    token: string;
    expiry: string;
    description: string;
    originPlaceholder: string;
    usernamePlaceholder: string;
    /** 编辑态密码框留空 = 保留原值。 */
    tokenKeepPlaceholder: string;
  };
  /** 键值对密文的弹窗（新建 / 编辑）。 */
  kv: {
    createTitle: string;
    editTitle: string;
    name: string;
    key: string;
    value: string;
    addRow: string;
    /** 新增行的移除；已有键点击后标记为删除。 */
    removeRow: string;
    /** 撤销对已有键的删除。 */
    restoreRow: string;
    /** 值输入框的形态切换（密码框 ↔ 多行文本框）。 */
    multiline: string;
    singleline: string;
    /** 编辑态已有键的值框留空 = 保留原值。 */
    configured: string;
    /** 密文解不开（keys 为 null）：条目不可用，只能改名或删除后重建。 */
    undecryptable: string;
  };
  /** 数据库凭证的弹窗（新建 / 编辑）。 */
  database: {
    createTitle: string;
    editTitle: string;
    name: string;
    username: string;
    password: string;
    /** 编辑态密码框留空 = 保留原值。 */
    passwordKeepPlaceholder: string;
  };
  /** 本地必填校验（服务端的字段错误走 shared/configErrors.ts）。 */
  errors: {
    nameRequired: string;
    usernameRequired: string;
    passwordRequired: string;
    originRequired: string;
    tokenRequired: string;
    originRequiresValue: string;
    keyRequired: string;
    keyDuplicate: string;
    valueRequired: string;
    tooManyRows: string;
    noRows: string;
    noChange: string;
  };
  remove: {
    title: (name: string) => string;
    /** 没有仓库引用时：一句事实。 */
    message: string;
    /** 被引用时：列出仓库前的引导句。 */
    referenced: string;
    confirm: string;
  };
  created: (name: string) => string;
  saved: (name: string) => string;
  deleted: (name: string) => string;
}

const zh: SecretsCopy = {
  title: '凭据配置',
  create: '新建凭据',
  listAria: '凭据列表',
  table: {
    name: '凭据',
    kind: '类型',
    origin: '绑定地址',
    username: '用户名',
    expiry: '有效期',
    referencedBy: '被引用',
    updated: '更新',
    actions: '操作',
  },
  kindToken: '令牌',
  kindKv: '键值对',
  kindDatabase: '数据库凭证',
  pick: {
    tokenDesc: '用户名 + 令牌，绑定仓库地址，供代码仓库访问使用',
    kvDesc: '若干键 / 值，适合保存多字段的自定义密文，保存后不再回显',
    databaseDesc: '用户名 + 密码，供环境里的数据库配置直接选择',
  },
  edit: '编辑',
  delete: '删除',
  undecryptable: '无法解密',
  reenter: '重新录入',
  expiryNone: '长期',
  expirySoon: (days) => `${days} 天后到期`,
  expiryExpired: '已过期',
  none: '—',
  loading: '正在加载…',
  loadFailed: '凭据加载失败',
  retry: '重试',
  emptyTitle: '还没有凭据',
  dialog: {
    createTitle: '新建令牌',
    editTitle: '编辑令牌',
    name: '名称',
    origin: '绑定地址',
    username: '用户名',
    token: '密码 / 令牌',
    expiry: '有效期',
    description: '描述',
    originPlaceholder: 'https://gitlab.example.com',
    usernamePlaceholder: '如 git',
    tokenKeepPlaceholder: '已设置，留空保持不变',
  },
  kv: {
    createTitle: '新建键值对',
    editTitle: '编辑键值对',
    name: '名称',
    key: '键',
    value: '值',
    addRow: '添加条目',
    removeRow: '删除',
    restoreRow: '撤销删除',
    multiline: '多行',
    singleline: '单行',
    configured: '已配置，留空保持不变',
    undecryptable: '这个密钥的密文无法解密：条目不可用，只能改名，或删除后重建。',
  },
  database: {
    createTitle: '新建数据库凭证',
    editTitle: '编辑数据库凭证',
    name: '名称',
    username: '用户名',
    password: '密码',
    passwordKeepPlaceholder: '已设置，留空保持不变',
  },
  errors: {
    nameRequired: '请输入名称',
    usernameRequired: '请输入用户名',
    passwordRequired: '请输入密码',
    originRequired: '请输入绑定地址',
    tokenRequired: '请输入密码或令牌',
    originRequiresValue: '更换绑定地址需要重新输入令牌',
    keyRequired: '请输入键',
    keyDuplicate: '键重复',
    valueRequired: '请输入值',
    tooManyRows: '最多 50 条',
    noRows: '至少添加一条条目',
    noChange: '没有任何改动',
  },
  remove: {
    title: (name) => `删除凭据「${name}」`,
    message: '删除后不可恢复。',
    referenced: '正被以下对象引用，解除引用后才能删除：',
    confirm: '删除',
  },
  created: (name) => `已新建「${name}」`,
  saved: (name) => `已保存「${name}」`,
  deleted: (name) => `已删除「${name}」`,
};

const en: SecretsCopy = {
  title: 'Credentials',
  create: 'New credential',
  listAria: 'Credentials',
  table: {
    name: 'Credential',
    kind: 'Kind',
    origin: 'Origin',
    username: 'Username',
    expiry: 'Expiry',
    referencedBy: 'Used by',
    updated: 'Updated',
    actions: 'Actions',
  },
  kindToken: 'Token',
  kindKv: 'Key-value',
  kindDatabase: 'Database',
  pick: {
    tokenDesc: 'Username + token bound to a repository origin, used for repository access',
    kvDesc: 'A set of keys / values for custom multi-field secrets. Values are never shown again after saving',
    databaseDesc: 'Username + password, picked directly by database settings in environments',
  },
  edit: 'Edit',
  delete: 'Delete',
  undecryptable: "Can't decrypt",
  reenter: 'Re-enter',
  expiryNone: 'No expiry',
  expirySoon: (days) => `${days} ${days === 1 ? 'day' : 'days'} left`,
  expiryExpired: 'Expired',
  none: '—',
  loading: 'Loading…',
  loadFailed: "Couldn't load credentials",
  retry: 'Retry',
  emptyTitle: 'No credentials yet',
  dialog: {
    createTitle: 'New token',
    editTitle: 'Edit token',
    name: 'Name',
    origin: 'Origin',
    username: 'Username',
    token: 'Password / token',
    expiry: 'Expiry',
    description: 'Description',
    originPlaceholder: 'https://gitlab.example.com',
    usernamePlaceholder: 'e.g. git',
    tokenKeepPlaceholder: 'Set. Leave blank to keep',
  },
  kv: {
    createTitle: 'New key-value secret',
    editTitle: 'Edit key-value secret',
    name: 'Name',
    key: 'Key',
    value: 'Value',
    addRow: 'Add entry',
    removeRow: 'Delete',
    restoreRow: 'Undo delete',
    multiline: 'Multiline',
    singleline: 'Single line',
    configured: 'Set. Leave blank to keep',
    undecryptable: "This secret's ciphertext can't be decrypted: its entries are unavailable. Rename it, or delete and recreate it.",
  },
  database: {
    createTitle: 'New database credential',
    editTitle: 'Edit database credential',
    name: 'Name',
    username: 'Username',
    password: 'Password',
    passwordKeepPlaceholder: 'Set. Leave blank to keep',
  },
  errors: {
    nameRequired: 'Enter a name',
    usernameRequired: 'Enter a username',
    passwordRequired: 'Enter a password',
    originRequired: 'Enter an origin',
    tokenRequired: 'Enter the password or token',
    originRequiresValue: 'Enter the token again to change the origin',
    keyRequired: 'Enter a key',
    keyDuplicate: 'Duplicate key',
    valueRequired: 'Enter a value',
    tooManyRows: 'At most 50 entries',
    noRows: 'Add at least one entry',
    noChange: 'Nothing to save',
  },
  remove: {
    title: (name) => `Delete credential “${name}”`,
    message: "This can't be undone.",
    referenced: 'Referenced by the following. Unlink them before deleting:',
    confirm: 'Delete',
  },
  created: (name) => `Created “${name}”`,
  saved: (name) => `Saved “${name}”`,
  deleted: (name) => `Deleted “${name}”`,
};

const COPY: Record<Language, SecretsCopy> = { zh, en };

export function secretsCopy(language: Language): SecretsCopy {
  return COPY[language] ?? COPY.zh;
}
