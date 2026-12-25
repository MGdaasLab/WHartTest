/**
 * wharttest.plugin.yaml 装配器。
 *
 * 形状对齐 plugin-devkit/frontend-scaffold/plugin.template.yaml(T2)与
 * bundled-plugins/test-cases/wharttest.plugin.yaml(module),字段语义见
 * packages/contracts/src/wharttest_contracts/manifest.py。清单是插件与宿主的唯一契约文件,
 * 改动任何字段前先对照 DEVELOPMENT.md 的字段速查。
 */

import { stringify } from 'yaml';

const CHECKSUM_PLACEHOLDER = 'sha256:0000000000000000000000000000000000000000000000000000000000000000';

/**
 * @param {object} input
 * @param {string} input.id 形如 com.vendor.name 的插件 ID(须过服务端 PLUGIN_ID_RE)
 * @param {string} input.name 插件名称(中文)
 * @param {string} input.nameEn 英文名(用于导航/卡片的 labelEn,由目录名派生)
 * @param {string} input.slug ID 末段,作路由前缀
 * @param {string} input.version
 * @param {boolean} input.withBackend 是否包含 T1 后端
 * @param {boolean} input.withMetrics 是否声明项目概览指标(T1 Worker 供数,前端插件无此能力)
 * @returns {string} YAML 文本
 */
export function buildManifestYaml(input) {
  const manifest = {
    manifestVersion: 1,
    id: input.id,
    name: input.name,
    version: input.version,
    apiVersion: '1.x',
    kind: input.withBackend ? 'module' : 'ui',
    tier: input.withBackend ? 'T1' : 'T2',
    distribution: 'source',
    source: {
      // 占位信息:发布到仓库 / 市场时替换;离线安装不校验这里的内容。
      repo: '',
      ref: `v${input.version}`,
      lockfile: 'uv.lock',
      build: 'source',
      license: 'WHartTest Open Source License',
      checksum: CHECKSUM_PLACEHOLDER,
    },
    license: {
      free: true,
      editions: ['community'],
    },
    data: {
      class: 'none',
    },
  };

  if (input.withBackend) {
    manifest.entry = {
      transport: 'jsonrpc',
      command: ['python', '-u', 'backend/worker.py'],
      timeout: 60,
      actionPermissions: {
        status: 'project.view',
        // 项目概览指标取数（docs/前端插件契约.md §9）：worker 需注册 overview/metric 动作按声明供数。
        'overview/metric': 'project.view',
        'tasks/list': 'project.view',
        'tasks/create': 'plugin.data.write',
        'tasks/update': 'plugin.data.write',
        'tasks/delete': 'plugin.data.write',
      },
    };
    manifest.requires = {
      python: '>=3.12',
      platform: '>=3.0 <4',
    };
    manifest.permissions = ['project.view', 'plugin.data.write'];
  }

  const apiAllowlist = ['host.context', 'host.modal.mask'];
  if (input.withBackend) apiAllowlist.push('plugin.invoke');

  const slots = [
    {
      slot: 'project.nav.item',
      id: `${input.id}.nav`,
      label: input.name,
      order: 90,
      path: `/${input.slug}`,
      contract: 'project.nav.item@1',
      icon: 'boxes',
      data: { labelEn: input.nameEn },
    },
    {
      slot: 'project.page.route',
      id: `${input.id}.page`,
      label: input.name,
      order: 90,
      path: `/${input.slug}`,
      contract: 'project.page.route@1',
      data: { labelEn: input.nameEn },
    },
  ];
  // 概览卡插件渲染已下线（project.overview.card）：插件以「指标」参与项目概览（T1 + overview/metric 动作）。
  if (input.withMetrics) {
    if (!input.withBackend) {
      throw new Error('概览指标需要 T1 Worker 供数（withBackend），纯前端插件不能声明 overview.metrics');
    }
    manifest.overview = {
      nameEn: input.nameEn,
      metrics: [
        {
          id: 'tasks-total',
          format: 'number',
          name: '任务总数',
          nameEn: `${input.nameEn} total`,
        },
      ],
    };
  }

  manifest.client = {
    runtime: 'iframe',
    entry: 'frontend/dist/index.html',
    sdk: '^2.0',
    scope: 'project',
    placement: {
      mode: 'standalone',
      order: 90,
      icon: 'boxes',
    },
    apiAllowlist,
    slots,
  };

  manifest.compatibility = {
    kernel: '>=3.0 <4',
    protocol: 'wharttest.rpc/1',
    sdk: '^2.0',
  };

  return `${stringify(manifest, { lineWidth: 120 })}`;
}
