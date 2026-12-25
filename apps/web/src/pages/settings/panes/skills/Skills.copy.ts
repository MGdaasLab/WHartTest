import type { Language } from '../../../../host/ThemeProvider';
import type { SkillFileKind } from './SkillsApi';

export interface SkillsCopy {
  title: string;
  importBtn: string;
  tabsViewLabel: string;
  tabInstalled: string;
  tabStore: string;
  searchPlaceholder: string;
  categoryFilterLabel: string;
  allCategory: string;
  clear: string;
  refresh: string;
  refreshing: string;
  hubConnected: string;
  hubBrowseOnly: string;
  hubBrowseOnlyHint: string;
  hubConfigure: string;
  hubSavedToast: string;
  /** 胶囊开关文案（label 即 radiogroup 的 aria-label）+ 行内私有徽标。 */
  scope: {
    label: string;
    public: string;
    private: string;
    privateBadge: string;
  };
  table: {
    name: string;
    desc: string;
    files: string;
    version: string;
    category: string;
    visibility: string;
    enabled: string;
    actions: string;
    inspect: string;
    uninstall: string;
    enableAction: (name: string) => string;
    disableAction: (name: string) => string;
    makePrivateAction: (name: string) => string;
    makePublicAction: (name: string) => string;
    uninstallAction: (name: string) => string;
    filesBadge: (files: number, scripts: number) => string;
    singleMd: string;
  };
  store: {
    installedTag: string;
    installBtn: string;
    loadErrorTitle: string;
    retry: string;
    goConfigure: string;
    noMatchTitle: string;
    noMatchDesc: string;
    clearFilters: string;
    emptyTitle: string;
    emptyDesc: string;
  };
  installedStates: {
    loadErrorTitle: string;
    emptyTitle: string;
    emptyDesc: string;
    goStore: string;
  };
  confirm: {
    cancel: string;
    processing: string;
    fallbackError: string;
    enableTitle: string;
    disableTitle: string;
    enableDesc: (name: string) => string;
    disableDesc: (name: string) => string;
    enableBtn: string;
    disableBtn: string;
    deleteTitle: string;
    deleteDesc: (name: string) => string;
    deleteBtn: string;
    installTitle: string;
    installDesc: (name: string) => string;
    installBtn: string;
  };
  toasts: {
    enabled: (name: string) => string;
    disabled: (name: string) => string;
    deleted: (name: string) => string;
    installed: (name: string) => string;
    imported: (name: string) => string;
    updated: (name: string) => string;
    /** 导入成功提示：按需补「实际落下的 Skill ID」与「包内目录与 ID 不一致、已按 ID 安装」两条事实。 */
    importedDetail: (base: string, skillId: string, sourceDirName: string) => string;
  };
  importDialog: {
    title: string;
    updateTitle: (name: string) => string;
    modeLabel: string;
    modeArchive: string;
    modeFolder: string;
    modeMarkdown: string;
    archiveDropHint: string;
    archiveChooseBtn: string;
    archiveFormatsHint: string;
    archiveInvalidFormat: string;
    archiveTooLarge: string;
    folderDropHint: string;
    folderChooseBtn: string;
    folderEmptyError: string;
    folderMissingSkillMd: string;
    folderSummary: (folder: string, files: number, scripts: number) => string;
    mdContentLabel: (fileName?: string) => string;
    mdChooseBtn: string;
    mdReadError: string;
    parsedStatus: (name: string, version: string, lines: number) => string;
    skillIdLabel: string;
    skillIdPlaceholder: (derived: string) => string;
    overwriteLabel: string;
    existsConflictHint: string;
    scopeLabel: string;
    scopePublic: string;
    scopePrivate: string;
    scopePublicOnlyAdmins: string;
    cancel: string;
    submitImport: string;
    submitUpdate: string;
    submitting: string;
    /** 技能文件夹模式：包内目录名与将落下的 Skill ID 不一致时，导入前先说明会按 ID 安装。 */
    dirMismatchHint: (dir: string, skillId: string) => string;
    /** 导入失败提示（按服务端错误码）：把「ID 被占用」「缺 SKILL.md」等原因说准，不回落到「技能不存在」。 */
    errors: {
      idTaken: (skillId: string) => string;
      /** 更新已有技能时 ID 输入框锁定、换不了 ID，只能关闭并刷新。 */
      idTakenLocked: (skillId: string) => string;
      alreadyExists: (skillId: string) => string;
      idUnavailable: (skillId: string) => string;
      publicTaken: (skillId: string) => string;
      missingSkillMd: string;
      packageInvalid: string;
      packageUnsupported: string;
      packageUnsafe: string;
      packageTooLarge: string;
      packageWriteFailed: string;
      storageError: string;
      invalidSkillId: string;
      invalidMarkdown: string;
      invalidName: string;
      invalidScope: string;
    };
  };
  drawer: {
    close: string;
    sourceLocal: string;
    sourceHub: string;
    tabsLabel: string;
    tabMarkdown: string;
    tabFiles: (count: number) => string;
    metaId: string;
    metaFiles: string;
    metaScripts: string;
    metaCalls: string;
    emptyMarkdown: string;
    emptyFiles: string;
    loading: string;
    fileLoading: string;
    binaryFileNotice: (size: string) => string;
    truncatedNotice: string;
    updateBtn: string;
    uninstallBtn: string;
    fileKinds: Record<SkillFileKind, string>;
  };
}

export const SKILLS_COPY: Record<Language, SkillsCopy> = {
  zh: {
    title: 'Skills',
    importBtn: '导入技能',
    tabsViewLabel: 'Skills 视图',
    tabInstalled: '已安装',
    tabStore: '技能市场',
    searchPlaceholder: '搜索技能',
    categoryFilterLabel: '按类别筛选',
    allCategory: '全部',
    clear: '清除',
    refresh: '刷新',
    refreshing: '刷新中…',
    hubConnected: '已连接',
    hubBrowseOnly: '仅可浏览',
    hubBrowseOnlyHint: '目录可匿名浏览；安装技能包需要访问令牌',
    hubConfigure: '配置',
    hubSavedToast: '已保存 SkillHub 连接',
    scope: {
      label: '可见范围',
      public: '公共',
      private: '私有',
      privateBadge: '私有',
    },
    table: {
      name: '技能',
      desc: '描述',
      files: '组成',
      version: '版本',
      category: '分类',
      visibility: '私有',
      enabled: '启用',
      actions: '操作',
      inspect: '查看',
      uninstall: '卸载',
      enableAction: (name) => `启用 ${name}`,
      disableAction: (name) => `停用 ${name}`,
      makePrivateAction: (name) => `设为私有 ${name}`,
      makePublicAction: (name) => `设为公共 ${name}`,
      uninstallAction: (name) => `卸载 ${name}`,
      filesBadge: (files, scripts) =>
        scripts > 0 ? `${files} 文件 · ${scripts} 脚本` : `${files} 文件`,
      singleMd: 'SKILL.md',
    },
    store: {
      installedTag: '已安装',
      installBtn: '安装',
      loadErrorTitle: '技能市场加载失败',
      retry: '重试',
      goConfigure: '去配置',
      noMatchTitle: '没有匹配的技能',
      noMatchDesc: '换个关键词或类别再试。',
      clearFilters: '清除筛选',
      emptyTitle: '技能市场暂无技能',
      emptyDesc: '稍后刷新再看。',
    },
    installedStates: {
      loadErrorTitle: '技能列表加载失败',
      emptyTitle: '还没有已安装的技能',
      emptyDesc: '从技能市场安装，或导入本地技能包 / 文件夹 / SKILL.md。',
      goStore: '去技能市场',
    },
    confirm: {
      cancel: '取消',
      processing: '处理中…',
      fallbackError: '操作失败，请稍后重试。',
      enableTitle: '启用技能',
      disableTitle: '停用技能',
      enableDesc: (name) => `确认启用技能「${name}」？`,
      disableDesc: (name) => `「${name}」将不再参与 Agent 调用。`,
      enableBtn: '启用',
      disableBtn: '停用',
      deleteTitle: '卸载技能',
      deleteDesc: (name) => `卸载后将移除「${name}」的注册记录及磁盘文件，且无法撤销。`,
      deleteBtn: '卸载',
      installTitle: '安装技能',
      installDesc: (name) => `确认安装技能「${name}」？`,
      installBtn: '安装',
    },
    toasts: {
      enabled: (name) => `已启用 ${name}`,
      disabled: (name) => `已停用 ${name}`,
      deleted: (name) => `已卸载 ${name}`,
      installed: (name) => `已安装 ${name}`,
      imported: (name) => `已导入 ${name}`,
      updated: (name) => `已更新 ${name}`,
      importedDetail: (base, skillId, sourceDirName) =>
        `${skillId ? `${base} · ID ${skillId}` : base}${
          sourceDirName ? `（包内目录「${sourceDirName}」与 ID 不一致，已按 ID 安装）` : ''
        }`,
    },
    importDialog: {
      title: '导入技能',
      updateTitle: (name) => `更新技能 · ${name}`,
      modeLabel: '导入方式',
      modeArchive: '压缩包 (.zip / .tar.gz)',
      modeFolder: '技能文件夹',
      modeMarkdown: '单文件 SKILL.md',
      archiveDropHint: '拖拽技能压缩包到此处，或点击选择文件',
      archiveChooseBtn: '选择压缩包',
      archiveFormatsHint: '支持 .zip / .tar.gz / .tgz（含 SKILL.md、scripts/、references/ 等，≤ 50 MB）',
      archiveInvalidFormat: '仅支持 .zip / .tar.gz / .tgz 格式。',
      archiveTooLarge: '文件体积超过 50 MB 上限。',
      folderDropHint: '选择包含 SKILL.md 与 scripts/、references/ 等子目录的本地文件夹',
      folderChooseBtn: '选择文件夹',
      folderEmptyError: '所选文件夹为空。',
      folderMissingSkillMd: '所选文件夹内未找到 SKILL.md。',
      folderSummary: (folder, files, scripts) =>
        scripts > 0
          ? `${folder} · 共 ${files} 个文件（含 ${scripts} 个脚本）`
          : `${folder} · 共 ${files} 个文件`,
      mdContentLabel: (fileName) => (fileName ? `SKILL.md 内容（${fileName}）` : 'SKILL.md 内容'),
      mdChooseBtn: '选择文件',
      mdReadError: '文件读取失败，请改为粘贴内容。',
      parsedStatus: (name, version, lines) => `${name} · v${version} · 正文 ${lines} 行`,
      skillIdLabel: 'Skill ID（可选）',
      skillIdPlaceholder: (derived) => (derived ? `默认：${derived}` : '字母、数字、连字符'),
      overwriteLabel: '覆盖同名已安装技能',
      existsConflictHint: '该 Skill ID 已存在，勾选「覆盖同名已安装技能」后可替换更新。',
      scopeLabel: '可见范围',
      scopePublic: '公共',
      scopePrivate: '私有',
      scopePublicOnlyAdmins: '仅管理员可创建公共项',
      cancel: '取消',
      submitImport: '导入',
      submitUpdate: '覆盖更新',
      submitting: '导入中…',
      dirMismatchHint: (dir, skillId) =>
        `目录「${dir}」与 Skill ID「${skillId}」不一致，导入后目录将按 Skill ID「${skillId}」安装。`,
      errors: {
        idTaken: (skillId) =>
          `${skillId ? `Skill ID「${skillId}」` : '该 Skill ID '}已被占用，当前账号无法覆盖。请更换 Skill ID 后重试。`,
        idTakenLocked: (skillId) =>
          `Skill ID「${skillId}」已被占用或已不在你的可见范围内，无法更新。请关闭窗口并刷新列表。`,
        alreadyExists: (skillId) =>
          `${skillId ? `Skill ID「${skillId}」` : '该 Skill ID '}已存在，勾选「覆盖同名已安装技能」后可替换更新。`,
        idUnavailable: (skillId) =>
          `${skillId ? `Skill ID「${skillId}」` : '该 Skill ID '}不可用：可能已被另一个技能占用，而它对你不可见或你无权覆盖。请更换 Skill ID 后重试。`,
        publicTaken: (skillId) =>
          `${skillId ? `Skill ID「${skillId}」` : '该 Skill ID '}已被公共技能占用，仅管理员可覆盖。请更换 Skill ID 后重试。`,
        missingSkillMd: '技能包内未找到 SKILL.md。请确认它位于压缩包或文件夹的根目录（或一级子目录）下。',
        packageInvalid: '技能包无效：压缩包可能已损坏、内容为空，或包内存在同名的文件与目录。',
        packageUnsupported: '仅支持 .zip / .tar.gz / .tgz 格式的技能包。',
        packageUnsafe: '技能包未通过安全校验（路径穿越、符号链接或非法路径），已拒绝导入。',
        packageTooLarge: '技能包超过上限：上传不超过 50 MB、解压后不超过 100 MB、文件数不超过 2000。',
        packageWriteFailed: '技能包写入失败，请检查存储空间或包内目录结构冲突后重试。',
        storageError: '技能文件落盘失败，请检查存储目录权限。',
        invalidSkillId:
          'Skill ID 只能包含字母、数字、点、下划线与连字符，最长 80 个字符；store / import 为系统保留字。',
        invalidMarkdown: 'SKILL.md 无效：请检查 frontmatter（name / description）、正文说明与 UTF-8 编码。',
        invalidName: 'Skill 名称不能为空。',
        invalidScope: '可见范围仅支持公共或私有。',
      },
    },
    drawer: {
      close: '关闭',
      sourceLocal: '本地导入',
      sourceHub: 'SkillHub',
      tabsLabel: '技能详情视图',
      tabMarkdown: 'SKILL.md',
      tabFiles: (count) => `包内文件 (${count})`,
      metaId: 'ID',
      metaFiles: '文件数',
      metaScripts: '脚本数',
      metaCalls: '调用次数',
      emptyMarkdown: '暂无 SKILL.md 内容。',
      emptyFiles: '暂无包内文件。',
      loading: '正在加载技能详情…',
      fileLoading: '正在读取文件…',
      binaryFileNotice: (size) => `二进制文件（${size}），不支持直接文本预览。`,
      truncatedNotice: '文件较大，仅展示前 256 KB 内容。',
      updateBtn: '更新技能包',
      uninstallBtn: '卸载',
      fileKinds: {
        skill_md: '入口',
        script: '脚本',
        reference: '参考',
        asset: '资源',
      },
    },
  },
  en: {
    title: 'Skills',
    importBtn: 'Import Skill',
    tabsViewLabel: 'Skills view',
    tabInstalled: 'Installed',
    tabStore: 'Marketplace',
    searchPlaceholder: 'Search skills',
    categoryFilterLabel: 'Filter by category',
    allCategory: 'All',
    clear: 'Clear',
    refresh: 'Refresh',
    refreshing: 'Refreshing…',
    hubConnected: 'Connected',
    hubBrowseOnly: 'Browse only',
    hubBrowseOnlyHint: 'Catalog is public; token required to install packages',
    hubConfigure: 'Configure',
    hubSavedToast: 'SkillHub settings saved',
    scope: {
      label: 'Visibility',
      public: 'Public',
      private: 'Private',
      privateBadge: 'Private',
    },
    table: {
      name: 'Skill',
      desc: 'Description',
      files: 'Contents',
      version: 'Version',
      category: 'Category',
      visibility: 'Private',
      enabled: 'Enabled',
      actions: 'Actions',
      inspect: 'Inspect',
      uninstall: 'Uninstall',
      enableAction: (name) => `Enable ${name}`,
      disableAction: (name) => `Disable ${name}`,
      makePrivateAction: (name) => `Make ${name} private`,
      makePublicAction: (name) => `Make ${name} public`,
      uninstallAction: (name) => `Uninstall ${name}`,
      filesBadge: (files, scripts) => {
        const fText = `${files} ${files === 1 ? 'file' : 'files'}`;
        if (scripts <= 0) return fText;
        return `${fText} · ${scripts} ${scripts === 1 ? 'script' : 'scripts'}`;
      },
      singleMd: 'SKILL.md',
    },
    store: {
      installedTag: 'Installed',
      installBtn: 'Install',
      loadErrorTitle: 'Failed to load marketplace',
      retry: 'Retry',
      goConfigure: 'Configure',
      noMatchTitle: 'No matching skills',
      noMatchDesc: 'Try another keyword or category.',
      clearFilters: 'Clear filters',
      emptyTitle: 'No skills in marketplace',
      emptyDesc: 'Check back later.',
    },
    installedStates: {
      loadErrorTitle: 'Failed to load installed skills',
      emptyTitle: 'No installed skills yet',
      emptyDesc: 'Install from the marketplace or import an archive, folder, or SKILL.md.',
      goStore: 'Browse Marketplace',
    },
    confirm: {
      cancel: 'Cancel',
      processing: 'Working…',
      fallbackError: 'Operation failed. Please try again.',
      enableTitle: 'Enable Skill',
      disableTitle: 'Disable Skill',
      enableDesc: (name) => `Enable skill "${name}"?`,
      disableDesc: (name) => `"${name}" will no longer be available to Agents.`,
      enableBtn: 'Enable',
      disableBtn: 'Disable',
      deleteTitle: 'Uninstall Skill',
      deleteDesc: (name) => `Uninstalling removes "${name}" and its disk files permanently.`,
      deleteBtn: 'Uninstall',
      installTitle: 'Install Skill',
      installDesc: (name) => `Install skill "${name}"?`,
      installBtn: 'Install',
    },
    toasts: {
      enabled: (name) => `Enabled ${name}`,
      disabled: (name) => `Disabled ${name}`,
      deleted: (name) => `Uninstalled ${name}`,
      installed: (name) => `Installed ${name}`,
      imported: (name) => `Imported ${name}`,
      updated: (name) => `Updated ${name}`,
      importedDetail: (base, skillId, sourceDirName) =>
        `${skillId ? `${base} · ID ${skillId}` : base}${
          sourceDirName ? ` (folder "${sourceDirName}" in the package differs from the ID; installed under the ID)` : ''
        }`,
    },
    importDialog: {
      title: 'Import Skill',
      updateTitle: (name) => `Update Skill · ${name}`,
      modeLabel: 'Import source',
      modeArchive: 'Archive (.zip / .tar.gz)',
      modeFolder: 'Skill Folder',
      modeMarkdown: 'Single SKILL.md',
      archiveDropHint: 'Drop skill archive here, or click to select',
      archiveChooseBtn: 'Choose Archive',
      archiveFormatsHint: 'Supports .zip / .tar.gz / .tgz with SKILL.md, scripts/, references/ (≤ 50 MB)',
      archiveInvalidFormat: 'Only .zip, .tar.gz, and .tgz archives are supported.',
      archiveTooLarge: 'Archive exceeds the 50 MB limit.',
      folderDropHint: 'Select a local skill folder containing SKILL.md, scripts/, references/, etc.',
      folderChooseBtn: 'Choose Folder',
      folderEmptyError: 'Selected folder is empty.',
      folderMissingSkillMd: 'No SKILL.md found in the selected folder.',
      folderSummary: (folder, files, scripts) => {
        const fText = `${files} ${files === 1 ? 'file' : 'files'}`;
        return scripts > 0
          ? `${folder} · ${fText} (${scripts} ${scripts === 1 ? 'script' : 'scripts'})`
          : `${folder} · ${fText}`;
      },
      mdContentLabel: (fileName) => (fileName ? `SKILL.md (${fileName})` : 'SKILL.md'),
      mdChooseBtn: 'Choose File',
      mdReadError: 'Failed to read file. Paste the content instead.',
      parsedStatus: (name, version, lines) => `${name} · v${version} · ${lines} lines`,
      skillIdLabel: 'Skill ID (optional)',
      skillIdPlaceholder: (derived) => (derived ? `Default: ${derived}` : 'Letters, digits, hyphens'),
      overwriteLabel: 'Overwrite existing skill with same ID',
      existsConflictHint: 'This Skill ID already exists. Enable overwrite to update it.',
      scopeLabel: 'Visibility',
      scopePublic: 'Public',
      scopePrivate: 'Private',
      scopePublicOnlyAdmins: 'Only administrators can create public items',
      cancel: 'Cancel',
      submitImport: 'Import',
      submitUpdate: 'Overwrite & Update',
      submitting: 'Importing…',
      dirMismatchHint: (dir, skillId) =>
        `Folder "${dir}" differs from Skill ID "${skillId}"; it will be installed under "${skillId}".`,
      errors: {
        idTaken: (skillId) =>
          `${skillId ? `Skill ID "${skillId}"` : 'This Skill ID'} is already taken and cannot be overwritten by this account. Choose another Skill ID and retry.`,
        idTakenLocked: (skillId) =>
          `Skill ID "${skillId}" is taken or no longer visible to you, so it cannot be updated. Close the dialog and refresh the list.`,
        alreadyExists: (skillId) =>
          `${skillId ? `Skill ID "${skillId}"` : 'This Skill ID'} already exists. Enable "Overwrite existing skill with same ID" to update it.`,
        idUnavailable: (skillId) =>
          `${skillId ? `Skill ID "${skillId}"` : 'This Skill ID'} is unavailable: it may be occupied by a skill you cannot see or overwrite. Choose another Skill ID and retry.`,
        publicTaken: (skillId) =>
          `${skillId ? `Skill ID "${skillId}"` : 'This Skill ID'} belongs to a public skill; only administrators can overwrite it. Choose another Skill ID.`,
        missingSkillMd:
          'No SKILL.md found in the package. Make sure it sits at the root of the archive or folder (or one level below).',
        packageInvalid:
          'Invalid skill package: the archive may be corrupt or empty, or it contains a file and a directory with the same name.',
        packageUnsupported: 'Only .zip, .tar.gz, and .tgz skill packages are supported.',
        packageUnsafe:
          'The package failed the security check (path traversal, symlink, or illegal path) and was rejected.',
        packageTooLarge: 'The package exceeds a limit: 50 MB upload, 100 MB extracted, or 2000 files.',
        packageWriteFailed:
          'Failed to write the package. Check storage space or conflicting folder structure, then retry.',
        storageError: 'Failed to store the skill files. Check the storage directory permissions.',
        invalidSkillId:
          'Skill ID may only contain letters, digits, dots, underscores, and hyphens (max 80 chars); "store" and "import" are reserved.',
        invalidMarkdown:
          'Invalid SKILL.md: check the frontmatter (name / description), the instruction body, and UTF-8 encoding.',
        invalidName: 'Skill name cannot be empty.',
        invalidScope: 'Visibility must be Public or Private.',
      },
    },
    drawer: {
      close: 'Close',
      sourceLocal: 'Local',
      sourceHub: 'SkillHub',
      tabsLabel: 'Skill detail tabs',
      tabMarkdown: 'SKILL.md',
      tabFiles: (count) => `Files (${count})`,
      metaId: 'ID',
      metaFiles: 'Files',
      metaScripts: 'Scripts',
      metaCalls: 'Calls',
      emptyMarkdown: 'No SKILL.md content.',
      emptyFiles: 'No files in package.',
      loading: 'Loading skill details…',
      fileLoading: 'Reading file…',
      binaryFileNotice: (size) => `Binary file (${size}); text preview unavailable.`,
      truncatedNotice: 'Large file; showing first 256 KB.',
      updateBtn: 'Update Package',
      uninstallBtn: 'Uninstall',
      fileKinds: {
        skill_md: 'Entry',
        script: 'Script',
        reference: 'Ref',
        asset: 'Asset',
      },
    },
  },
};
