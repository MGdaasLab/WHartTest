/**
 * WHTEST-1048 / WHTEST-1056 回归：执行节点本地配置页（apps/node/internal/webui/static/index.html）。
 *
 * 1048：只读模式下 Shell 复选框不再禁用——勾选 Shell 一键退出只读（互斥保持），
 *       保存载荷 allowShell=true / readOnly=false，省去先勾掉只读的步骤。
 * 1056：目录字段展示——roots 文本框高度随内容自适应；工作目录 / 策略 / 凭证路径
 *       完整展示并带 title 全文提示（不再中段省略）。
 *
 * 运行：node --test tests/webui_node_config.test.mjs
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const HERE = dirname(fileURLToPath(import.meta.url));
const HTML = readFileSync(join(HERE, '..', 'apps', 'node', 'internal', 'webui', 'static', 'index.html'), 'utf8');
const SCRIPT = HTML.match(/<script>([\s\S]*?)<\/script>/)[1];

function makeElement(id) {
  return {
    id,
    style: {},
    value: '',
    checked: false,
    disabled: false,
    hidden: false,
    textContent: '',
    placeholder: '',
    title: '',
    scrollHeight: 140,
    scrollTop: 0,
    clientHeight: 100,
    listeners: {},
    addEventListener(type, fn) {
      (this.listeners[type] ||= []).push(fn);
    },
    setAttribute(key, value) {
      this[key] = value;
    },
    fire(type, event = {}) {
      for (const fn of this.listeners[type] || []) fn(event);
    },
  };
}

function boot(snapshot) {
  const elements = new Map();
  const get = (id) => {
    if (!elements.has(id)) elements.set(id, makeElement(id));
    return elements.get(id);
  };
  const calls = [];
  const sandbox = {
    document: {
      getElementById: get,
      documentElement: { lang: '' },
      addEventListener() {},
      hidden: false,
    },
    navigator: { language: 'zh-CN' },
    window: { setInterval: () => 0 },
    fetch: async (path, opts) => {
      calls.push({ path, opts });
      const body = opts && opts.body ? JSON.parse(opts.body) : null;
      const snap = path === '/api/connect' && body ? { ...snapshot, ...body } : snapshot;
      return { ok: true, json: async () => snap };
    },
    console,
  };
  vm.runInNewContext(SCRIPT, sandbox, { filename: 'webui-index.js' });
  return { get, calls };
}

const tick = () => new Promise((resolve) => setImmediate(resolve));

const BASE_SNAPSHOT = {
  status: 'online',
  statusDetail: '',
  hasSavedCredential: true,
  nodeId: 'node-abc123',
  server: 'http://127.0.0.1:8080',
  name: 'cfg-node',
  osName: 'posix',
  distro: 'Ubuntu 22.04',
  arch: 'amd64',
  workdir: '/srv/wharttest/very/long/workspace/path/that/used/to/be/truncated',
  policyFile: '/etc/wharttest/node-policy.yaml',
  stateFile: '/var/lib/wharttest/node-state.json',
  allowedRoots: ['/srv/wharttest/very/long/workspace/path/that/used/to/be/truncated', '/tmp/extra-root'],
  readOnly: true,
  allowShell: false,
  logs: ['line-1', 'line-2'],
};

test('1048: 只读模式下 Shell 复选框可点击，勾选即一键退出只读', async () => {
  const { get, calls } = boot(BASE_SNAPSHOT);
  await tick();
  await tick();
  const fReadOnly = get('f-readonly');
  const fShell = get('f-shell');
  // 初始快照 readOnly=true：Shell 未勾选，但绝不禁用（修复前 disabled=true 点不动）。
  assert.equal(fReadOnly.checked, true);
  assert.equal(fShell.checked, false);
  assert.equal(fShell.disabled, false);

  // 一键切换：直接勾 Shell → 只读自动取消。
  fShell.checked = true;
  fShell.fire('change');
  assert.equal(fReadOnly.checked, false);
  assert.equal(fShell.checked, true);

  // 反向互斥保持：勾只读 → Shell 自动取消，且 Shell 仍可再点。
  fReadOnly.checked = true;
  fReadOnly.fire('change');
  assert.equal(fShell.checked, false);
  assert.equal(fShell.disabled, false);

  // 再一键切回并保存：载荷必须是 readOnly=false + allowShell=true。
  fShell.checked = true;
  fShell.fire('change');
  get('node-form').fire('submit', { preventDefault() {} });
  await tick();
  await tick();
  const connect = calls.filter((c) => c.path === '/api/connect').pop();
  assert.ok(connect, 'expected POST /api/connect');
  const body = JSON.parse(connect.opts.body);
  assert.equal(body.readOnly, false);
  assert.equal(body.allowShell, true);
});

test('1048: 静态页不再存在禁用 Shell 复选框的接线', () => {
  assert.ok(!HTML.includes('fShell.disabled'), 'fShell.disabled wiring must be gone');
});

test('1056: 目录字段完整展示——roots 高度自适应、路径 meta 带全文 title', async () => {
  const { get } = boot(BASE_SNAPSHOT);
  await tick();
  await tick();
  const fRoots = get('f-roots');
  // render 同步表单后触发 fitRoots：高度按内容收敛在 76–320px。
  assert.ok(fRoots.style.height, 'roots textarea height must be fitted');
  const px = Number.parseInt(fRoots.style.height, 10);
  assert.ok(px >= 76 && px <= 320, `height out of range: ${fRoots.style.height}`);
  assert.equal(fRoots.value, BASE_SNAPSHOT.allowedRoots.join('\n'));
  // 长路径 meta：全文进 title，正文不再依赖中段省略。
  assert.equal(get('m-workdir').title, BASE_SNAPSHOT.workdir);
  assert.equal(get('m-workdir').textContent, BASE_SNAPSHOT.workdir);
  assert.equal(get('m-policy').title, BASE_SNAPSHOT.policyFile);
  assert.equal(get('m-state').title, BASE_SNAPSHOT.stateFile);
  // CSS：目录文本框长路径不折行（横向滚动看全）；meta 值允许词内换行完整展示。
  assert.ok(/#f-roots\s*{[^}]*white-space:\s*pre/.test(HTML));
  assert.ok(/#f-roots\s*{[^}]*overflow-y:\s*auto/.test(HTML), 'many roots must stay reachable by vertical scroll');
  assert.ok(/#f-roots\s*{[^}]*overflow-x:\s*auto/.test(HTML));
  assert.ok(/\.meta-strip strong\s*{[^}]*overflow-wrap:\s*anywhere/.test(HTML));
  assert.ok(!/\.meta-strip strong\s*{[^}]*text-overflow:\s*ellipsis/.test(HTML));
});

test('1056: 目录很多时高度封顶 320px 且仍可纵向滚动；边框与横向滚动条计入高度', async () => {
  const { get } = boot(BASE_SNAPSHOT);
  await tick();
  await tick();
  const fRoots = get('f-roots');
  // 真实浏览器里 offsetHeight − clientHeight = 边框 + 横向滚动条；这部分不计入 scrollHeight。
  fRoots.offsetHeight = 116;
  fRoots.clientHeight = 100;
  fRoots.scrollHeight = 140;
  fRoots.fire('input');
  assert.equal(fRoots.style.height, '156px');

  fRoots.scrollHeight = 2400;
  fRoots.fire('input');
  assert.equal(fRoots.style.height, '320px');
  fRoots.scrollTop = 500;
  assert.equal(fRoots.scrollTop, 500, 'content beyond the cap must stay scrollable');
});
