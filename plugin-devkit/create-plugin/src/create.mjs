/**
 * `create-wharttest-plugin [目录]` 的主流程:create-vue 式交互选配 + 模板装配。
 *
 * 交互优先,flags 只是 CI / 脚本的逃生口(--id --name --no-backend --no-card --yes --install)。
 */

import { existsSync, mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';
import * as p from '@clack/prompts';
import { buildManifestYaml } from './manifest.mjs';
import { copyDir, renderFile } from './render.mjs';

// 与服务端 PLUGIN_ID_RE 一致:反向域名、小写字母数字连字符、至少两段。
const PLUGIN_ID_RE = /^[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)+$/;
const DIR_NAME_RE = /^[a-z][a-z0-9-]{0,62}$/;

function toTitleCase(slug) {
  return slug
    .split('-')
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

function validateDirName(value) {
  if (!value) return '目录名不能为空';
  if (!DIR_NAME_RE.test(value.trim())) {
    return '目录名需为小写字母开头的短横线小写串(如 my-plugin),同时用作路由前缀';
  }
  return undefined;
}

function validatePluginId(value) {
  const id = (value || '').trim();
  if (!id) return '插件 ID 不能为空';
  if (!PLUGIN_ID_RE.test(id)) {
    return 'ID 需为反向域名形式,如 com.yourorg.my-plugin(小写字母 / 数字 / 连字符)';
  }
  return undefined;
}

/** 组装最终选配结果;缺的值在 TTY 下交互补齐,非 TTY 且缺失则明确报错(不挂起)。 */
async function collectOptions(args) {
  const options = {
    dir: args.positional || '',
    id: args.flags.id || '',
    name: args.flags.name || '',
    version: '0.1.0',
    withBackend: !args.flags.noBackend,
    withMetrics: !args.flags.noCard,
  };

  const isTty = process.stdin.isTTY;
  const askText = async (value, { label, message, placeholder, defaultValue, required }) => {
    if (value) return value;
    if (!isTty) {
      if (!required) return defaultValue || '';
      throw new Error(`非交互模式下缺少 ${label};请用命令行参数提供(见 --help)`);
    }
    const answer = await p.text({ message, placeholder, defaultValue });
    if (p.isCancel(answer)) throw new Error('已取消');
    const text = String(answer).trim();
    if (required && !text) throw new Error(`${label}不能为空`);
    return text || defaultValue || '';
  };

  p.intro('WHartTest 插件脚手架');

  options.dir = await askText(options.dir, {
    label: '项目目录名',
    required: true,
    message: '项目目录名(小写短横线,如 my-plugin)',
    placeholder: 'my-plugin',
  });
  const dirError = validateDirName(options.dir);
  if (dirError) throw new Error(dirError);

  const slug = options.dir;
  options.id = await askText(options.id, {
    label: '插件 ID',
    required: true,
    message: '插件 ID(反向域名,全局唯一,发布后不要更改)',
    placeholder: `com.yourorg.${slug}`,
    defaultValue: `com.yourorg.${slug}`,
  });
  const idError = validatePluginId(options.id);
  if (idError) throw new Error(idError);

  options.name = await askText(options.name, {
    label: '插件名称',
    required: false,
    message: '插件名称(展示用,可中文)',
    placeholder: slug,
    defaultValue: slug,
  });

  if (isTty && args.positional === undefined) {
    const features = await p.multiselect({
      message: '选择要包含的功能(空格勾选 / 取消,回车确认)',
      required: false,
      initialValues: ['backend', 'metrics'],
      options: [
        { value: 'backend', label: 'Python 后端(T1 Worker)', hint: 'tasks/* 内存闭环;不选则生成纯前端插件' },
        { value: 'metrics', label: '项目概览指标', hint: '声明 overview.metrics 并经 overview/metric 供数（需后端）' },
      ],
    });
    if (p.isCancel(features)) throw new Error('已取消');
    options.withBackend = features.includes('backend');
    options.withMetrics = features.includes('metrics');
  }

  const summary = [
    `目录       ${options.dir}/`,
    `插件 ID    ${options.id}`,
    `名称       ${options.name}`,
    `路由前缀   /${slug}`,
    `后端       ${options.withBackend ? 'T1 Worker(tasks/* 内存闭环)' : '无(纯前端插件)'}`,
    `概览指标   ${options.withMetrics ? '声明' : '不声明'}`,
  ].join('\n');
  p.log.message(summary);

  if (!args.flags.yes && isTty) {
    const go = await p.confirm({ message: '开始生成?' });
    if (p.isCancel(go) || !go) throw new Error('已取消');
  }

  return options;
}

function generateProject(options, templatesDir) {
  const root = resolve(process.cwd(), options.dir);
  if (existsSync(root) && readdirSync(root).length > 0) {
    throw new Error(`目录 ${options.dir} 已存在且非空,请换个目录名或先清空`);
  }
  mkdirSync(root, { recursive: true });

  const slug = options.dir;
  const nameEn = toTitleCase(slug);
  const replacements = {
    __PLUGIN_ID__: options.id,
    __PLUGIN_NAME__: options.name,
    __PLUGIN_NAME_EN__: nameEn,
    __PLUGIN_SLUG__: slug,
    __PLUGIN_VERSION__: options.version,
  };

  // 1. 前端(scaffold 的 README.md / plugin.template.yaml 在同步时已剔除;清单由第 6 步装配)
  copyDir(join(templatesDir, 'frontend'), join(root, 'frontend'), new Set());
  // 2. 后端(可选部件)
  if (options.withBackend) {
    copyDir(join(templatesDir, 'backend'), join(root, 'backend'), new Set());
  }
  // 3. 根文档与元数据(templates/gitignore 由下面改名成 .gitignore,npm pack 不携带点文件名)
  copyDir(templatesDir, root, new Set(['frontend', 'backend', 'gitignore']));
  // templates/gitignore 在 npm 包里不能叫 .gitignore(npm pack 会剔除),生成时改名。
  const gitignoreFrom = join(templatesDir, 'gitignore');
  if (existsSync(gitignoreFrom)) {
    writeFileSync(join(root, '.gitignore'), readFileSync(gitignoreFrom, 'utf8'));
  }

  // 4. 占位符替换
  const textTargets = [
    join(root, 'backend', 'worker.py'),
    join(root, 'backend', 'pyproject.toml'),
    join(root, 'README.md'),
    join(root, 'AGENTS.md'),
    join(root, 'docs', 'DEVELOPMENT.md'),
  ];
  for (const target of textTargets) renderFile(target, replacements);

  // 前端模板源里是字面量而非占位符(scaffold 本身要在 devkit 里可运行),
  // 这两处在生成时按已知字符串语义替换。
  renderFile(join(root, 'frontend', 'package.json'), {
    '"name": "@wharttest/plugin-frontend-scaffold"': `"name": "wharttest-${slug}-ui"`,
  });
  renderFile(join(root, 'frontend', 'index.html'), {
    'Plugin Scaffold · WHartTest': `${options.name} · WHartTest`,
  });

  // 5. 语义开关
  const useTasksPath = join(root, 'frontend', 'src', 'pages', 'example', 'hooks', 'useTasks.ts');
  if (options.withBackend && existsSync(useTasksPath)) {
    let text = readFileSync(useTasksPath, 'utf8');
    text = text.replace(
      'const USE_PLUGIN_BACKEND = false;',
      'const USE_PLUGIN_BACKEND = true;',
    );
    writeFileSync(useTasksPath, text, 'utf8');
  }

  // 6. 清单
  writeFileSync(
    join(root, 'wharttest.plugin.yaml'),
    buildManifestYaml({
      id: options.id,
      name: options.name,
      nameEn,
      slug,
      version: options.version,
      withBackend: options.withBackend,
      withMetrics: options.withMetrics,
    }),
    'utf8',
  );

  return root;
}

function runInstall(root, options) {
  const steps = [];
  if (existsSync(join(root, 'frontend'))) {
    steps.push({ cwd: join(root, 'frontend'), cmd: 'npm install' });
  }
  if (options.withBackend && existsSync(join(root, 'backend'))) {
    steps.push({ cwd: join(root, 'backend'), cmd: 'uv sync' });
  }
  for (const step of steps) {
    p.log.step(`${step.cmd} (${step.cwd})`);
    const result = spawnSync(step.cmd, {
      cwd: step.cwd,
      stdio: 'inherit',
      shell: process.platform === 'win32',
    });
    if (result.status !== 0) {
      p.log.warn(`${step.cmd} 未成功,可稍后手动执行`);
    }
  }
}

export async function runCreate(args) {
  const templatesDir = fileURLToPath(new URL('../templates/', import.meta.url));
  if (!existsSync(templatesDir)) {
    throw new Error(`找不到模板目录 ${templatesDir},包安装可能不完整`);
  }

  const options = await collectOptions(args);
  const s = p.spinner();
  s.start('生成项目');
  const root = generateProject(options, templatesDir);
  s.stop('生成完成');

  if (args.flags.install) runInstall(root, options);

  const parts = [
    `cd ${options.dir}/frontend && npm install`,
  ];
  if (options.withBackend) parts.push(`cd ${options.dir}/backend && uv sync`);
  parts.push(`npx create-wharttest-plugin pack  # 在项目根目录打包离线安装包`);

  p.outro(
    [
      '项目已生成。下一步:',
      ...parts.map((line) => `  ${line}`),
      '',
      `开发文档:${options.dir}/docs/DEVELOPMENT.md;给 AI 的项目指南:${options.dir}/AGENTS.md`,
    ].join('\n'),
  );
}
