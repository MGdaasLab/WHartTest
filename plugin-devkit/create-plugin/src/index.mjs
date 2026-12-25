/**
 * CLI 入口与参数分发。
 *
 * 用法:
 *   create-wharttest-plugin [目录] [选项]     生成插件项目(create-vue 式交互选配)
 *   create-wharttest-plugin pack [--no-build] 把当前插件项目打成离线安装包
 *
 * 选项:
 *   --id <id>          插件 ID(com.yourorg.name;非交互模式下必填)
 *   --name <名称>      插件展示名称
 *   --no-backend       不生成 T1 后端(纯前端插件)
 *   --no-card          不生成概览卡片
 *   --yes              跳过确认(配合 flags 的非交互模式)
 *   --install          生成后自动执行 npm install / uv sync
 *   --no-build         pack 时跳过前端构建(要求 dist 已存在)
 *   -v / --version     显示 CLI 版本
 *   -h / --help        显示帮助
 */

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { join, dirname } from 'node:path';
import * as p from '@clack/prompts';
import { runCreate } from './create.mjs';
import { runPack } from './pack.mjs';

function packageVersion() {
  try {
    const pkg = JSON.parse(
      readFileSync(join(dirname(fileURLToPath(import.meta.url)), '..', 'package.json'), 'utf8'),
    );
    return String(pkg.version || '0.0.0');
  } catch {
    return '0.0.0';
  }
}

function parseArgs(argv) {
  const args = { positional: undefined, flags: {} };
  for (let index = 0; index < argv.length; index += 1) {
    const token = argv[index];
    if (token === '--id' || token === '--name') {
      const value = argv[index + 1];
      if (!value) throw new Error(`${token} 需要一个值`);
      args.flags[token.slice(2)] = value;
      index += 1;
    } else if (token === '--no-backend') args.flags.noBackend = true;
    else if (token === '--no-card') args.flags.noCard = true;
    else if (token === '--yes') args.flags.yes = true;
    else if (token === '--install') args.flags.install = true;
    else if (token === '--no-build') args.flags.noBuild = true;
    else if (token === '--version' || token === '-v') args.flags.version = true;
    else if (token === '--help' || token === '-h') args.flags.help = true;
    else if (token.startsWith('-')) throw new Error(`未知参数: ${token}`);
    else if (args.positional === undefined) args.positional = token;
    else throw new Error('一次只能指定一个目录参数');
  }
  return args;
}

function printHelp() {
  process.stdout.write(
    [
      'create-wharttest-plugin — WHartTest 插件脚手架',
      '',
      '用法:',
      '  create-wharttest-plugin [目录] [选项]   生成插件项目(交互式选配)',
      '  create-wharttest-plugin pack [--no-build]',
      '                                         在插件项目根目录打包离线安装包',
      '',
      '生成选项:',
      '  --id <id>         插件 ID(com.yourorg.name;非交互模式下必填)',
      '  --name <名称>     插件展示名称',
      '  --no-backend      不生成 T1 后端(纯前端插件)',
      '  --no-card         不生成概览卡片',
      '  --yes             跳过确认(CI / 脚本模式)',
      '  --install         生成后自动 npm install / uv sync',
      '  --no-build        pack 时跳过前端构建(要求 dist 已存在)',
      '  -v, --version     版本',
      '  -h, --help        帮助',
      '',
    ].join('\n'),
  );
}

export async function main() {
  let argv = process.argv.slice(2);
  const command = argv[0] === 'pack' ? 'pack' : 'create';
  if (command === 'pack') argv = argv.slice(1);

  let args;
  try {
    args = parseArgs(argv);
  } catch (error) {
    p.cancel(error instanceof Error ? error.message : String(error));
    process.exit(1);
  }

  if (args.flags.version) {
    process.stdout.write(`create-wharttest-plugin v${packageVersion()}\n`);
    return;
  }
  if (args.flags.help) {
    printHelp();
    return;
  }

  try {
    if (command === 'pack') {
      await runPack(args);
    } else {
      await runCreate(args);
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    if (message === '已取消') {
      p.cancel('已取消,未做任何修改。');
      process.exit(0);
    }
    p.cancel(`失败: ${message}`);
    process.exit(1);
  }
}

await main();
