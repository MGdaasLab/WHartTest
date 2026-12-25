/**
 * 代码仓库页文案（zh / en）：强类型词典 `Record<Language, ReposCopy>`，两种语言的键由 TypeScript 保证完全对称。
 * 契约与逻辑键（字段名、错误码、syncStatus 等）一律语言无关，见 shared/types.ts 与 shared/configErrors.ts；
 * 取消 / 保存等通用词取自 host/i18n.ts 的 shellCopy，页头标题取路由标签（routeLabel），这里不重复维护。
 */
import type { Language } from '../../../host/i18n';

export interface ReposCopy {
  /** 页头与空态的主操作：关联一个仓库（保存即解析远端）。 */
  link: string;
  /** 列表区的无障碍名称。 */
  listAria: string;
  /** 骨架屏的无障碍名称。 */
  loading: string;
  loadFailed: string;
  retry: string;
  emptyTitle: string;
  table: {
    repo: string;
    credential: string;
    /** 只读展示服务端回写的同步状态（正常 / 异常 + 原因）；同步入口在版本控制页。 */
    status: string;
    actions: string;
  };
  /** 行内操作。 */
  actions: {
    edit: string;
    unlink: string;
  };
  /** 仓库没有引用密钥。 */
  noCredential: string;
  /** 「状态」格的状态标签；「异常」后面跟原因（原因由 shared/configErrors.ts 映射成当前语言）。 */
  syncStatus: {
    ok: string;
    failed: string;
  };
  dialog: {
    createTitle: string;
    editTitle: string;
    url: string;
    urlPlaceholder: string;
    name: string;
    credential: string;
    /** 凭据下拉的首项：不使用凭据。 */
    noCredential: string;
    /** 凭据下拉的末项（有 project.secret.manage 才有）：打开嵌套的新建密钥弹窗。 */
    newSecret: string;
    description: string;
    submitCreate: string;
    /** 提交中：保存即解析远端，可能要等几秒到十几秒。 */
    submitting: string;
    /** 弹窗打开时密钥列表加载失败。 */
    secretsLoadFailed: (reason: string) => string;
    /** 改地址被进行中版本的锚点挡住（repo_in_use）：原因 + 受影响的版本名。 */
    inUseVersions: (message: string, names: readonly string[]) => string;
  };
  /** 本地必填校验（服务端的字段错误走 shared/configErrors.ts）。 */
  errors: {
    urlRequired: string;
    nameRequired: string;
  };
  unlink: {
    title: (name: string) => string;
    /** 没有进行中版本锚在这个仓库上时：一句事实。 */
    message: string;
    /** 列出受影响的进行中版本之前的引导句。 */
    affected: (count: number) => string;
    confirm: string;
  };
  /* ---- Toast：弹窗关闭后的结果提示 ---- */
  linked: (name: string) => string;
  saved: (name: string) => string;
  /** affected = 被移除锚点的进行中版本数。 */
  unlinked: (name: string, affected: number) => string;
}

const zh: ReposCopy = {
  link: '关联仓库',
  listAria: '仓库列表',
  loading: '正在加载…',
  loadFailed: '仓库加载失败',
  retry: '重试',
  emptyTitle: '还没有关联仓库',
  table: {
    repo: '仓库',
    credential: '凭据',
    status: '状态',
    actions: '操作',
  },
  actions: {
    edit: '编辑',
    unlink: '解除关联',
  },
  noCredential: '未配置',
  syncStatus: { ok: '正常', failed: '异常' },
  dialog: {
    createTitle: '关联仓库',
    editTitle: '编辑仓库',
    url: '仓库地址',
    urlPlaceholder: 'https://gitlab.example.com/group/repo.git',
    name: '名称',
    credential: '凭据',
    noCredential: '不使用凭据',
    newSecret: '新建密钥…',
    description: '描述',
    submitCreate: '关联',
    submitting: '解析远端…',
    secretsLoadFailed: (reason) => `密钥加载失败：${reason}`,
    inUseVersions: (message, names) => `${message}：${names.join('、')}`,
  },
  errors: {
    urlRequired: '请输入仓库地址',
    nameRequired: '请输入名称',
  },
  unlink: {
    title: (name) => `解除关联「${name}」`,
    message: '解除关联后这个仓库从项目中移除，不再同步。',
    affected: (count) => `将从 ${count} 个进行中的版本中移除锚点：`,
    confirm: '解除关联',
  },
  linked: (name) => `已关联「${name}」`,
  saved: (name) => `已保存「${name}」`,
  unlinked: (name, affected) =>
    affected > 0 ? `已解除关联「${name}」，已移除 ${affected} 个版本的锚点` : `已解除关联「${name}」`,
};

const en: ReposCopy = {
  link: 'Link repository',
  listAria: 'Repositories',
  loading: 'Loading…',
  loadFailed: "Couldn't load repositories",
  retry: 'Retry',
  emptyTitle: 'No repositories linked',
  table: {
    repo: 'Repository',
    credential: 'Credential',
    status: 'Status',
    actions: 'Actions',
  },
  actions: {
    edit: 'Edit',
    unlink: 'Unlink',
  },
  noCredential: 'None',
  syncStatus: { ok: 'Normal', failed: 'Failed' },
  dialog: {
    createTitle: 'Link repository',
    editTitle: 'Edit repository',
    url: 'Repository URL',
    urlPlaceholder: 'https://gitlab.example.com/group/repo.git',
    name: 'Name',
    credential: 'Credential',
    noCredential: 'No credential',
    newSecret: 'New secret…',
    description: 'Description',
    submitCreate: 'Link',
    submitting: 'Resolving remote…',
    secretsLoadFailed: (reason) => `Couldn't load secrets: ${reason}`,
    inUseVersions: (message, names) => `${message}: ${names.join(', ')}`,
  },
  errors: {
    urlRequired: 'Enter the repository URL',
    nameRequired: 'Enter a name',
  },
  unlink: {
    title: (name) => `Unlink “${name}”`,
    message: 'Unlinking removes this repository from the project; it is no longer synced.',
    affected: (count) => `Anchors will be removed from ${count} active ${count === 1 ? 'version' : 'versions'}:`,
    confirm: 'Unlink',
  },
  linked: (name) => `Linked “${name}”`,
  saved: (name) => `Saved “${name}”`,
  unlinked: (name, affected) =>
    affected > 0
      ? `Unlinked “${name}”, anchors removed from ${affected} ${affected === 1 ? 'version' : 'versions'}`
      : `Unlinked “${name}”`,
};

const COPY: Record<Language, ReposCopy> = { zh, en };

export function reposCopy(language: Language): ReposCopy {
  return COPY[language] ?? COPY.zh;
}
