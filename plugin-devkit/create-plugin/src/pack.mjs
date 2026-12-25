/**
 * `create-wharttest-plugin pack`:把插件项目打成 install-offline 可装的 zip。
 *
 * 包结构(平铺,清单在压缩包根;服务端 _find_manifest_dir 按最浅路径找清单):
 *   wharttest.plugin.yaml + backend/**(源码)+ frontend/dist/**(预构建)+ README.md + docs/**
 * 不打包 node_modules / .venv / __pycache__ / release 自身。清单 source.checksum 在打包时
 * 重算为包内容物的 sha256(按排序后的「相对路径 + 字节」流),其余字段不变。
 */

import { createHash } from 'node:crypto';
import { createWriteStream } from 'node:fs';
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import * as p from '@clack/prompts';
import { parse, stringify } from 'yaml';
import archiver from 'archiver';

const EXCLUDED_NAMES = new Set([
  'node_modules',
  '.venv',
  'venv',
  '__pycache__',
  '.pytest_cache',
  '.ruff_cache',
  '.git',
  'release',
]);
const EXCLUDED_SUFFIXES = ['.pyc', '.pyo', '.log'];

function shouldExclude(name) {
  if (EXCLUDED_NAMES.has(name)) return true;
  return EXCLUDED_SUFFIXES.some((suffix) => name.endsWith(suffix));
}

/** 递归收集文件,返回 POSIX 风格相对路径(排序稳定,跨平台一致)。 */
function collectFiles(rootDir, relDir = '') {
  const files = [];
  const absolute = relDir ? join(rootDir, ...relDir.split('/')) : rootDir;
  for (const entry of readdirSync(absolute)) {
    if (shouldExclude(entry)) continue;
    const rel = relDir ? `${relDir}/${entry}` : entry;
    const full = join(absolute, entry);
    if (statSync(full).isDirectory()) {
      files.push(...collectFiles(rootDir, rel));
    } else {
      files.push(rel);
    }
  }
  return files.sort();
}

function buildFrontend(projectRoot, { noBuild }) {
  const frontend = join(projectRoot, 'frontend');
  if (!existsSync(frontend)) return;
  const distIndex = join(frontend, 'dist', 'index.html');
  if (noBuild) {
    if (!existsSync(distIndex)) {
      throw new Error('frontend/dist 缺失;去掉 --no-build 先执行构建,或先在 frontend/ 里 npm run build');
    }
    return;
  }
  if (!existsSync(join(frontend, 'node_modules'))) {
    throw new Error('frontend/node_modules 不存在;先执行 cd frontend && npm install');
  }
  p.log.step('构建前端(npm run build)');
  const result = spawnSync('npm run build', {
    cwd: frontend,
    stdio: 'inherit',
    shell: process.platform === 'win32',
  });
  if (result.status !== 0) throw new Error('前端构建失败');
  if (!existsSync(distIndex)) throw new Error('构建完成但 frontend/dist/index.html 不存在');
}

export async function runPack(args) {
  const projectRoot = resolve(args.positional || process.cwd());
  const manifestPath = join(projectRoot, 'wharttest.plugin.yaml');
  if (!existsSync(manifestPath)) {
    throw new Error(`${projectRoot} 下没有 wharttest.plugin.yaml;请在插件项目根目录执行 pack`);
  }

  const manifest = parse(readFileSync(manifestPath, 'utf8'));
  const pluginId = String(manifest.id || '');
  const version = String(manifest.version || '');
  if (!pluginId || !version) throw new Error('清单缺少 id 或 version');

  buildFrontend(projectRoot, { noBuild: args.flags.noBuild === true });

  // 打包范围:根级文件(README / 文档 / 清单)+ backend/ + frontend/dist;前端源码不进包。
  const files = collectFiles(projectRoot).filter((rel) => {
    if (rel === 'wharttest.plugin.yaml') return true;
    if (rel.startsWith('frontend/') && !rel.startsWith('frontend/dist/')) return false;
    return true;
  });
  if (existsSync(join(projectRoot, 'frontend')) && !files.includes('frontend/dist/index.html')) {
    throw new Error('包内容缺少 frontend/dist/index.html,无法通过离线安装校验');
  }

  // 重算 checksum:排序后的「相对路径 + 字节」流。当前平台不校验该值,作为包的自证指纹。
  const hash = createHash('sha256');
  for (const rel of files) {
    if (rel === 'wharttest.plugin.yaml') continue;
    hash.update(rel);
    hash.update('\0');
    hash.update(readFileSync(join(projectRoot, ...rel.split('/'))));
    hash.update('\0');
  }
  manifest.source = manifest.source || {};
  manifest.source.checksum = `sha256:${hash.digest('hex')}`;
  writeFileSync(manifestPath, `${stringify(manifest, { lineWidth: 120 })}`, 'utf8');

  const releaseDir = join(projectRoot, 'release');
  mkdirSync(releaseDir, { recursive: true });
  const outputFile = join(releaseDir, `${pluginId}-${version}.zip`);

  const s = p.spinner();
  s.start('打包 zip');
  await new Promise((resolvePromise, reject) => {
    const output = createWriteStream(outputFile);
    const archive = archiver('zip', { zlib: { level: 9 } });
    output.on('close', () => resolvePromise());
    archive.on('error', reject);
    archive.pipe(output);
    for (const rel of files) {
      archive.append(readFileSync(join(projectRoot, ...rel.split('/'))), { name: rel });
    }
    void archive.finalize();
  });
  s.stop('打包完成');

  p.outro(
    [
      `离线安装包:release/${pluginId}-${version}.zip`,
      '',
      '安装到 WHartTest 实例(需 plugin.install 权限):',
      `  curl -X POST '<实例地址>/api/v1/plugins/install-offline' \\`,
      `       -H 'Authorization: Bearer <token>' -F 'file=@release/${pluginId}-${version}.zip'`,
      '或在插件市场的「离线安装」入口上传该 zip。',
    ].join('\n'),
  );
}
