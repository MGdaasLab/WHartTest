"""Regression tests for ONES WHTEST-1170 / 1171 / 1495 / 1496 (Test Cases UI).

- WHTEST-1170: a changed search term must drop the requirement picker's module-group fold
  state, otherwise matches of the new term stay hidden inside a group the user folded under
  the previous term. "reqpicker.search()" compared the new keyword with "session.keyword",
  which every consumer had already overwritten before calling it, so the "clear()" never ran.
- WHTEST-1171: the edit drawer waits for the detail + the stored suggestions before it opens;
  that wait must be visible on the clicked row, and repeated clicks must not fire one
  "cases/get" + "ai/improve-get" pair per click.
- WHTEST-1495: the no-document / no-module fallback groups of the tree must keep working
  through real attribute parsing — browsers turn U+0000 inside an attribute value into
  U+FFFD, and the fallback keys used to be U+0000, so real browsers could not match the
  group back from the dataset (clicking it filtered nothing, folding did nothing, the
  narrow-screen select echo was off). The harness parser now applies the same substitution.
- WHTEST-1496: clearing the narrow-screen requirement select while the module group it would
  fall back to exceeds the 300-id request limit must reset the select echo to the requirement
  still in effect (the symmetric behaviour of the module select branch), instead of silently
  leaving the select on "all requirements" while the list keeps filtering by the old one.

Both are pinned as behaviour, not as source strings: "node --test" drives the REAL
"ui/i18n.js" / "core.js" / "reqpicker.js" / "multifilter.js" / "cases.js" / "ai.js" (the order of
"index.html") inside a "vm" sandbox over a
small hand-written DOM (tags, attributes, innerHTML parsing, descendant selectors, listeners),
so every assertion goes through the "input" / "click" listeners the page actually ships.
Skipped when node is absent.

Isolated to tmp_path; never touches data/ or the local development database.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
TC_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"

_NODE_HARNESS = r"""
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const UI_DIR = process.env.TC_UI_DIR;
const src = (name) => fs.readFileSync(UI_DIR + '/' + name, 'utf8');

/* =====================================================================================
 * 最小 DOM：够让真实的 i18n.js / core.js / reqpicker.js / cases.js / ai.js 跑起来。
 * 支持：标签、属性（data-* → dataset）、class、hidden / disabled / checked / open、事件监听、
 * innerHTML 解析成子树、后代选择器（tag / #id / .class / [attr] / [attr="v"] / :not(...)）。
 * 不做样式、布局与冒泡：事件直接派发在挂了监听器的元素上，target 指向清单里真实解析出来的子节点。
 * ===================================================================================== */

const VOID_TAGS = new Set(['input', 'br', 'hr', 'img', 'use', 'meta', 'link', 'source', 'wbr', 'col', 'area', 'base', 'embed', 'param', 'track']);
const unescapeHtml = (s) => String(s)
  .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
// 属性值按浏览器的真实解析再走一遍：输入流预处理（CRLF / 孤立 CR → LF）与词法规则
// （U+0000 → U+FFFD）都发生在字符引用解码之前。桩之前不做这两步，页面把 U+0000 这类
// 控制字符写进 data-* / option 的属性时，桩回读的值和真实浏览器不一致，走桩的回归测不出
// 这类缺陷（WHTEST-1495）。
const browserAttrValue = (s) => String(s).replace(/\r\n?/g, '\n').replace(/\u0000/g, '\ufffd');
const camelize = (name) => name.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
const hyphenate = (name) => String(name).replace(/([a-z0-9])([A-Z])/g, '$1-$2').toLowerCase();
const TAG_RE = /<!--[\s\S]*?-->|<\/([a-zA-Z][\w:-]*)\s*>|<([a-zA-Z][\w:-]*)((?:\s+[^\s=/>]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))?)*)\s*(\/?)>|([^<]+)/g;
const ATTR_RE = /([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;

let currentDoc = null;

class ClassList {
  constructor(el) { this.el = el; }
  _set() { return new Set(String(this.el._class || '').split(/\s+/).filter(Boolean)); }
  _save(set) { this.el._class = [...set].join(' '); }
  add(...names) { const s = this._set(); names.forEach((n) => s.add(n)); this._save(s); }
  remove(...names) { const s = this._set(); names.forEach((n) => s.delete(n)); this._save(s); }
  contains(name) { return this._set().has(name); }
  toggle(name, force) {
    const s = this._set();
    const on = force === undefined ? !s.has(name) : Boolean(force);
    if (on) s.add(name); else s.delete(name);
    this._save(s);
    return on;
  }
}

class El {
  constructor(tag) {
    this.tag = tag.toLowerCase();
    this.children = [];
    this.parentNode = null;
    this.attrs = new Map();
    this.listeners = new Map();
    this._class = '';
    this.classList = new ClassList(this);
    this.style = {};
    // dataset 与 data-* 属性双向同步（页面会直接写 el.dataset.id，选择器再按 [data-id] 找）
    const data = {};
    this.dataset = new Proxy(data, {
      set: (target, key, value) => {
        if (typeof key !== 'string') return true;
        target[key] = String(value);
        this.attrs.set('data-' + hyphenate(key), String(value));
        return true;
      },
      deleteProperty: (target, key) => {
        if (typeof key !== 'string') return true;
        delete target[key];
        this.attrs.delete('data-' + hyphenate(key));
        return true;
      },
    });
    this._html = '';
    this._text = '';
    this.value = '';
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.open = false;
    this.scrollHeight = 40;
  }
  get className() { return this._class; }
  set className(v) { this._class = String(v); }
  get id() { return this.attrs.get('id') || ''; }
  get firstElementChild() { return this.children[0] || null; }
  get lastElementChild() { return this.children[this.children.length - 1] || null; }
  get nextElementSibling() {
    if (!this.parentNode) return null;
    const i = this.parentNode.children.indexOf(this);
    return this.parentNode.children[i + 1] || null;
  }
  get content() { return this; }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this._text = String(v); this._html = ''; this.children = []; }
  get innerHTML() { return this._html; }
  set innerHTML(html) { this._html = String(html); this._text = ''; this.children = []; parseInto(this, this._html); }
  _detach() {
    if (!this.parentNode) return;
    const i = this.parentNode.children.indexOf(this);
    if (i >= 0) this.parentNode.children.splice(i, 1);
    this.parentNode = null;
  }
  appendChild(child) { child._detach(); child.parentNode = this; this.children.push(child); return child; }
  prepend(child) { child._detach(); child.parentNode = this; this.children.unshift(child); return child; }
  insertBefore(child, ref) {
    if (!ref) return this.appendChild(child);
    child._detach();
    const i = this.children.indexOf(ref);
    child.parentNode = this;
    this.children.splice(i < 0 ? this.children.length : i, 0, child);
    return child;
  }
  remove() { this._detach(); }
  contains(node) { for (let n = node; n; n = n.parentNode) if (n === this) return true; return false; }
  setAttribute(name, value) {
    this.attrs.set(name, String(value));
    if (name.startsWith('data-')) this.dataset[camelize(name.slice(5))] = String(value);
    if (name === 'class') this._class = String(value);
  }
  getAttribute(name) { return this.attrs.has(name) ? this.attrs.get(name) : null; }
  removeAttribute(name) {
    this.attrs.delete(name);
    if (name.startsWith('data-')) delete this.dataset[camelize(name.slice(5))];
  }
  hasAttribute(name) { return this.attrs.has(name); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  removeEventListener() {}
  dispatch(type, init = {}) {
    const ev = { type, target: this, prevented: false, preventDefault() { this.prevented = true; }, ...init };
    for (const fn of [...(this.listeners.get(type) || [])]) fn(ev);
    return ev;
  }
  focus() { if (currentDoc) currentDoc.activeElement = this; }
  showModal() { this.open = true; }
  close() { if (!this.open) return; this.open = false; this.dispatch('close'); }
  matches(selector) { return matchesAny(this, selector); }
  closest(selector) { for (let n = this; n; n = n.parentNode) if (n instanceof El && matchesAny(n, selector)) return n; return null; }
  querySelector(selector) { return queryAll(this, selector)[0] || null; }
  querySelectorAll(selector) { return queryAll(this, selector); }
  getClientRects() { return []; }
}

function parseInto(root, html) {
  const stack = [root];
  let m;
  TAG_RE.lastIndex = 0;
  while ((m = TAG_RE.exec(html))) {
    if (m[0].startsWith('<!--')) continue;
    if (m[1] !== undefined) {
      // 闭合标签：弹到最近的一个同名祖先（没有就当它是自闭合的残留，不动栈）
      for (let i = stack.length - 1; i > 0; i -= 1) {
        if (stack[i].tag === m[1].toLowerCase()) { stack.length = i; break; }
      }
    } else if (m[2] !== undefined) {
      const el = new El(m[2]);
      ATTR_RE.lastIndex = 0;
      let a;
      while ((a = ATTR_RE.exec(m[3] || ''))) {
        const raw = a[2] !== undefined ? a[2] : a[3] !== undefined ? a[3] : a[4] !== undefined ? a[4] : '';
        el.setAttribute(a[1], unescapeHtml(browserAttrValue(raw)));
      }
      stack[stack.length - 1].appendChild(el);
      if (!m[4] && !VOID_TAGS.has(el.tag)) stack.push(el);
    } else if (m[5] !== undefined && m[5].trim()) {
      stack[stack.length - 1]._text += unescapeHtml(m[5]);
    }
  }
}

function splitCompound(compound) {
  const out = [];
  let i = 0;
  while (i < compound.length) {
    const ch = compound[i];
    if (ch === '[') {
      const j = compound.indexOf(']', i);
      out.push(compound.slice(i, j + 1)); i = j + 1;
    } else if (ch === ':') {
      const j = compound.indexOf(')', i);
      out.push(j < 0 ? compound.slice(i) : compound.slice(i, j + 1)); i = j + 1;
    } else if (ch === '#' || ch === '.') {
      let j = i + 1;
      while (j < compound.length && !'#.:['.includes(compound[j])) j += 1;
      out.push(compound.slice(i, j)); i = j;
    } else {
      let j = i;
      while (j < compound.length && !'#.:['.includes(compound[j])) j += 1;
      out.push(compound.slice(i, j)); i = j;
    }
  }
  return out;
}

function matchSimple(el, simple) {
  if (simple.startsWith(':not(')) return !matchSimple(el, simple.slice(5, -1));
  if (simple.startsWith('#')) return el.id === simple.slice(1);
  if (simple.startsWith('.')) return el.classList.contains(simple.slice(1));
  if (simple.startsWith('[')) {
    const m = /^\[\s*([^\]=\s]+)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|([^\]]+))\s*)?\]$/.exec(simple);
    if (!m) return false;
    if (m[2] === undefined && m[3] === undefined && m[4] === undefined) return el.hasAttribute(m[1]);
    return el.getAttribute(m[1]) === (m[2] ?? m[3] ?? m[4]);
  }
  if (simple === '*') return true;
  return el.tag === simple.toLowerCase();
}

function matchCompound(el, compound) {
  return splitCompound(compound).every((s) => matchSimple(el, s));
}

function matchesAny(el, selector) {
  return String(selector).split(',').some((alt) => {
    const tokens = alt.trim().split(/\s+/).filter((t) => t && t !== '>');
    if (!tokens.length || !matchCompound(el, tokens[tokens.length - 1])) return false;
    let node = el.parentNode;
    let i = tokens.length - 2;
    while (i >= 0 && node) {
      if (node instanceof El && matchCompound(node, tokens[i])) i -= 1;
      node = node.parentNode;
    }
    return i < 0;
  });
}

function queryAll(root, selector) {
  const out = [];
  const walk = (node) => {
    for (const child of node.children) {
      if (matchesAny(child, selector)) out.push(child);
      walk(child);
    }
  };
  walk(root);
  return out;
}

function makeDocument() {
  const top = [];
  const doc = {
    activeElement: null,
    title: '',
    documentElement: new El('html'),
    listeners: new Map(),
    getElementById(id) {
      for (const el of top) {
        if (el.id === id) return el;
        const hit = queryAll(el, '#' + id)[0];
        if (hit) return hit;
      }
      return doc.register('div', id);
    },
    createElement: (tag) => new El(tag),
    querySelector: (selector) => doc.querySelectorAll(selector)[0] || null,
    querySelectorAll: (selector) => top.flatMap((el) => [...(matchesAny(el, selector) ? [el] : []), ...queryAll(el, selector)]),
    addEventListener(type, fn) {
      if (!doc.listeners.has(type)) doc.listeners.set(type, []);
      doc.listeners.get(type).push(fn);
    },
    register(tag, id) {
      const el = new El(tag);
      el.setAttribute('id', id);
      top.push(el);
      return el;
    },
  };
  doc.register('body', 'tc-root');
  return doc;
}

/* ---------- 测试环境 ---------- */

const flush = async (rounds = 6) => {
  for (let i = 0; i < rounds; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
};

function setup(files) {
  const doc = makeDocument();
  currentDoc = doc;
  // 页面里带特定标签 / 属性的元素；其余的按 id 现建
  for (const [tag, id] of [
    ['dialog', 'dlgCaseEdit'], ['dialog', 'dlgAiGenerate'], ['dialog', 'dlgConfirm'],
    ['table', 'caseTable'], ['tbody', 'caseTableBody'], ['tbody', 'caseSteps'],
    ['select', 'caseEditPrio'], ['input', 'caseEditName'],
  ]) {
    doc.register(tag, id);
  }
  doc.register('button', 'caseEditSubmit').setAttribute('data-write', '');
  doc.register('button', 'caseBtnImprove').setAttribute('data-write', '');

  const calls = { invoke: [], pluginCall: [], toasts: [] };
  const pending = { invoke: [], pluginCall: [] };
  const deferred = () => {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
  };
  const bridge = {
    invoke(action, method, params) {
      calls.invoke.push({ action, method, params });
      // 与这两个缺陷无关的读请求直接回空：用例只数 cases/get 与 ai/improve-get
      if (action === 'cases/requirement-usage') return Promise.resolve({ items: {} });
      if (action === 'ai/job-get') return Promise.resolve({ job: null });
      const d = deferred();
      pending.invoke.push({ action, params, ...d });
      return d.promise;
    },
    pluginCall(pluginId, exp, payload) {
      calls.pluginCall.push({ pluginId, exp, payload });
      const d = deferred();
      pending.pluginCall.push({ payload, ...d });
      return d.promise;
    },
    listAvailable: async () => [{ export: 'requirements.list@1', available: true }],
  };
  const win = {
    PLUGIN_BRIDGE: bridge,
    setTimeout: (fn) => setTimeout(fn, 0),
    clearTimeout: (timer) => clearTimeout(timer),
    setInterval: () => 0,
    clearInterval: () => {},
    requestAnimationFrame: (fn) => { setTimeout(fn, 0); return 0; },
    cancelAnimationFrame: () => {},
    CSS: { escape: (s) => String(s).replace(/[^a-zA-Z0-9_-]/g, (c) => '\\' + c) },
    crypto: { randomUUID: () => '12345678-1234-1234-1234-123456789abc' },
  };
  const sandbox = { window: win, document: doc, Element: El, console };
  vm.createContext(sandbox);
  for (const name of files) vm.runInContext(src(name), sandbox, { filename: name });
  const TC = win.TC;
  TC.state.versionId = 'pv-1';
  TC.state.versionName = 'V1';
  TC.state.scopePref = 'current';
  TC.computeScope();
  TC.app = { fitColumns() {}, afterWrite() {}, resetSearchBox() {} };
  TC.toast = (message, tone) => { calls.toasts.push({ message: String(message), tone: tone || 'info' }); };
  return { TC, doc, win, $: (id) => doc.getElementById(id), calls, pending };
}

// 与 index.html 的加载顺序一致：cases.js 的 bind() 会建优先级 / 状态的多选筛选（TC.multifilter）
const CASES = ['i18n.js', 'core.js', 'reqpicker.js', 'multifilter.js', 'cases.js'];
const REQS = {
  items: [
    { id: 'r1', code: 'REQ-1', title: '登录成功', priority: 'P1', moduleName: '订单管理', documentId: 'doc-a', documentName: '需求文档A', description: '' },
    { id: 'r2', code: 'REQ-2', title: '登录失败提示', priority: 'P2', moduleName: '订单管理', documentId: 'doc-a', documentName: '需求文档A', description: '' },
    { id: 'r3', code: 'REQ-3', title: '退出登录', priority: 'P1', moduleName: '账号管理', documentId: 'doc-b', documentName: '需求文档B', description: '' },
  ],
  total: 3,
};
// 文档组是顶层（key = documentId），模块子组在文档组里
const groupOf = (list, key) => list.querySelector('[data-pick-doc-toggle="' + key + '"]').closest('.tc-pick-group');

/** 1171：列表里两条用例 + 取行内编辑入口 / 点击 / 数请求的小工具。 */
function listWith(env) {
  env.TC.cases.S.items = [
    { id: 'c1', code: 'TC-1', title: '登录成功', module: '登录', priority: 'P1', status: 'approved', origin: 'manual', tags: [], versionId: 'pv-1', requirements: [], stepsCount: 1 },
    { id: 'c2', code: 'TC-2', title: '退出登录', module: '登录', priority: 'P1', status: 'approved', origin: 'manual', tags: [], versionId: 'pv-1', requirements: [], stepsCount: 1 },
  ];
  env.TC.cases.S.loaded = true;
  env.TC.cases.render();
  const tbody = env.$('caseTableBody');
  const editButtons = (id) => tbody.querySelectorAll('tr[data-id="' + id + '"] [data-act="edit"]');
  return {
    tbody,
    editButtons,
    click: (btn) => tbody.dispatch('click', { target: btn }),
    busy: (id) => editButtons(id).map((b) => b.getAttribute('aria-busy')),
    count: (action) => env.calls.invoke.filter((c) => c.action === action).length,
    take: (action, match) => {
      const i = env.pending.invoke.findIndex((p) => p.action === action && match(p.params));
      assert.ok(i >= 0, 'expected a pending ' + action + ' request');
      return env.pending.invoke.splice(i, 1)[0];
    },
  };
}

/* =====================================================================================
 * WHTEST-1170：换搜索词后清掉模块组的展开状态
 * ===================================================================================== */

test('WHTEST-1170 AI generate picker: a new keyword and the reset action drop the fold state', async () => {
  const env = setup(['i18n.js', 'core.js', 'reqpicker.js', 'ai.js']);
  env.TC.ai.bind();
  await env.TC.ai.openGenerate();
  await flush();
  const body = env.$('aiBody');
  const list = () => env.$('aiPickList');
  env.pending.pluginCall.shift().resolve(REQS);
  await flush();
  assert.ok(groupOf(list(), 'doc-a').classList.contains('is-collapsed'), 'browsing folds document groups by default');

  // 浏览态下用户展开一组，然后搜一个没有结果的词
  body.dispatch('click', { target: list().querySelector('[data-pick-doc-toggle="doc-a"]') });
  assert.equal(env.TC.ai.S.picker.docOpen.get('doc-a'), true);
  env.$('aiPickSearch').value = '不存在的需求';
  body.dispatch('input', { target: env.$('aiPickSearch') });
  await flush();
  const miss = env.pending.pluginCall.shift();
  assert.equal(miss.payload.keyword, '不存在的需求');
  miss.resolve({ items: [], total: 0 });
  await flush();

  // 「清空筛选」（ai.js 的 reset 路径先把 keyword 写成空串再 searchOptions()）：回到浏览态的默认收起
  const reset = list().querySelector('[data-empty-act="reset"]');
  assert.ok(reset, 'the empty-filtered state offers the reset action');
  body.dispatch('click', { target: reset });
  await flush();
  const again = env.pending.pluginCall.shift();
  assert.equal(again.payload.keyword, undefined);
  again.resolve(REQS);
  await flush();
  assert.equal(env.TC.ai.S.picker.docOpen.size, 0);
  assert.ok(groupOf(list(), 'doc-a').classList.contains('is-collapsed'));

  // 换词：搜「登录」→ 收起一组 → 换「登录失败」→ 该组按新清单的默认（搜索展开）显示
  env.$('aiPickSearch').value = '登录';
  body.dispatch('input', { target: env.$('aiPickSearch') });
  await flush();
  env.pending.pluginCall.shift().resolve(REQS);
  await flush();
  assert.equal(groupOf(list(), 'doc-a').classList.contains('is-collapsed'), false);
  body.dispatch('click', { target: list().querySelector('[data-pick-doc-toggle="doc-a"]') });
  assert.equal(groupOf(list(), 'doc-a').classList.contains('is-collapsed'), true);
  env.$('aiPickSearch').value = '登录失败';
  body.dispatch('input', { target: env.$('aiPickSearch') });
  await flush();
  const next = env.pending.pluginCall.shift();
  assert.equal(next.payload.keyword, '登录失败');
  next.resolve({ items: [REQS.items[1]], total: 1 });
  await flush();
  assert.equal(env.TC.ai.S.picker.docOpen.size, 0);
  assert.equal(groupOf(list(), 'doc-a').classList.contains('is-collapsed'), false);
  assert.equal(groupOf(list(), 'doc-a').querySelector('.tc-pick-group-body').hidden, false);
});

/* =====================================================================================
 * WHTEST-1495：兜底组（未关联文档 / 未分配模块）经真实属性解析后，点击筛选与折叠仍可用。
 * 页面把组键写进 data-* / option 属性、再从 dataset / select.value 读回来定位组；浏览器解析
 * 属性值时把 U+0000 换成 U+FFFD，兜底键曾是 U+0000，回读对不上 → 点行发不出这组需求、
 * 折叠不生效、下拉回显错位。桩的 parseInto 现在做同样的替换；这里按可见文案定位兜底组，
 * 不依赖内部键的具体取值。
 * ===================================================================================== */

test('WHTEST-1495 fallback groups still filter, fold and echo through real attribute parsing', async () => {
  const env = setup(CASES);
  env.TC.cases.bind();
  const S = env.TC.cases.S;
  const zh = env.win.TC_I18N.zh;
  // 一条手工需求：没有文档 / 模块坐标 → 兜底组；对照：一条带完整坐标的需求
  const treeReqs = [
    { id: 'r-a', code: 'REQ-A', title: '文档需求', count: 1, change: '', documentId: 'doc-a', documentName: '需求文档A', moduleId: 'mod-a', moduleName: '订单管理' },
    { id: 'r-manual', code: 'REQ-M', title: '手工需求', count: 2, change: '' },
  ];
  S.tree = treeReqs;
  S.loaded = true;
  S.items = [];
  S.total = 0;
  env.TC.cases.render();
  const body = env.$('caseTreeBody');
  const docRows = () => body.querySelectorAll('[data-tree-doc]');
  assert.equal(docRows().length, 2, 'one real document group + one fallback group');
  const fallbackResponse = () => ({ ok: true, items: [], total: 0, modules: [], tree: { requirements: treeReqs } });
  const takeList = () => {
    const i = env.pending.invoke.findIndex((p) => p.action === 'cases/list');
    assert.ok(i >= 0, 'expected a pending cases/list request');
    return env.pending.invoke.splice(i, 1)[0];
  };

  // 兜底文档行按可见文案找：标题就是「未关联文档」这份兜底文案
  const fallbackDocRow = () => docRows().find((r) => r.getAttribute('title') === zh.noDocument);
  assert.ok(fallbackDocRow(), 'the fallback document group is rendered with the no-document copy');

  // 点兜底文档行 = 按组内需求筛：键经属性解析回读后仍对得上，请求带上 r-manual
  body.dispatch('click', { target: fallbackDocRow() });
  const docReq = takeList();
  // read() 经 compactParams 把 id 列表 join 成逗号串，单元素就是它本身
  assert.equal(docReq.params.requirementIds, 'r-manual');
  assert.equal(S.scope.kind, 'doc');
  docReq.resolve(fallbackResponse());
  await flush();
  // is-on 在行 div 上（按钮是它的子元素）
  assert.equal(body.querySelectorAll('.tc-tree-row.is-on').length, 1, 'the fallback document row is highlighted after the list reloads');

  // 回到全部，再点兜底文档组的折叠钮：组收起；再点一次展开
  body.dispatch('click', { target: body.querySelector('[data-tree-all]') });
  takeList().resolve(fallbackResponse());
  await flush();
  const group = () => fallbackDocRow().closest('[data-tree-doc-group]');
  const toggle = () => group().querySelector('[data-tree-doc-toggle]');
  assert.equal(group().classList.contains('is-collapsed'), false);
  body.dispatch('click', { target: toggle() });
  assert.ok(group().classList.contains('is-collapsed'), 'the toggle folds the fallback document group');
  body.dispatch('click', { target: toggle() });
  assert.equal(group().classList.contains('is-collapsed'), false, 'clicking again unfolds it');

  // 兜底模块行同理（文档键 + 模块键一起经属性解析回读）
  const modRow = () => group().querySelector('[data-tree-mod]');
  assert.ok(modRow(), 'the fallback module row renders inside the fallback document group');
  body.dispatch('click', { target: modRow() });
  const modReq = takeList();
  assert.equal(modReq.params.requirementIds, 'r-manual');
  assert.equal(S.scope.kind, 'module');
  modReq.resolve(fallbackResponse());
  await flush();

  // 窄屏模块下拉：兜底组的选项值同样经 HTML 解析，选中它 = 按这组筛，回显保持
  const moduleSelect = env.$('caseFilterModule');
  const fallbackOption = [...moduleSelect.querySelectorAll('option')].find((o) => o.textContent === zh.noModule);
  assert.ok(fallbackOption, 'the narrow-screen module select lists the fallback group');
  moduleSelect.value = fallbackOption.getAttribute('value');
  moduleSelect.dispatch('change');
  const echoReq = takeList();
  assert.equal(echoReq.params.requirementIds, 'r-manual');
  echoReq.resolve(fallbackResponse());
  await flush();
  assert.equal(moduleSelect.value, fallbackOption.getAttribute('value'), 'the select keeps showing the fallback group after the reload');
});

/* =====================================================================================
 * WHTEST-1496：窄屏需求下拉清空时，若回落的目标模块组超过 300 条上限，不换筛选但要把
 * 回显同步回仍在生效的需求（与模块下拉分支的 syncModuleSelect() 对称）。之前静默返回，
 * 下拉显示「全部需求」、列表还按原需求筛，显示与实际不一致。
 * ===================================================================================== */

test('WHTEST-1496 clearing the narrow-screen requirement select over an oversized module resets the echo', async () => {
  const env = setup(CASES);
  env.TC.cases.bind();
  const S = env.TC.cases.S;
  // 一个模块组塞 301 条需求（超过列表接口 requirementIds 上限 300）
  const tree = Array.from({ length: 301 }, (_, n) => ({
    id: 'r-big' + n, code: 'REQ-B' + n, title: '大组需求', count: 1, change: '',
    documentId: 'doc-big', documentName: '大文档', moduleId: 'mod-big', moduleName: '大模块',
  }));
  S.tree = tree;
  S.loaded = true;
  S.items = [];
  S.total = 0;
  // 用户正按组里第一条需求筛：模块下拉亮着它所属的模块，需求下拉亮着这条需求
  S.scope = { kind: 'req', req: tree[0] };
  S.reqFilter = tree[0];
  env.TC.cases.render();
  const reqSelect = env.$('caseFilterRequirement');
  const modSelect = env.$('caseFilterModule');
  assert.equal(reqSelect.value, 'r-big0', 'the requirement select starts on the active requirement');
  assert.ok(modSelect.value, 'the module select follows the active requirement');

  // 清空需求下拉：回落模块组超限 → 不换筛选、提示一次、回显同步回原需求
  reqSelect.value = '';
  reqSelect.dispatch('change');
  assert.equal(env.pending.invoke.filter((p) => p.action === 'cases/list').length, 0, 'no list request is issued over the limit');
  assert.equal(env.calls.toasts.length, 1, 'the oversized group is announced once');
  assert.equal(reqSelect.value, 'r-big0', 'the echo resets to the requirement still in effect');
  assert.equal(S.scope.kind, 'req', 'the active requirement filter is untouched');
});

/* =====================================================================================
 * WHTEST-1171：编辑抽屉打开前的在途反馈与重复点击
 * ===================================================================================== */

test('WHTEST-1171 repeated clicks: in-flight state on the row, one detail + one suggestion read', async () => {
  const env = setup(CASES);
  env.TC.cases.bind();
  const ui = listWith(env);
  assert.equal(env.$('dlgCaseEdit').open, false);
  assert.deepEqual(ui.busy('c1'), [null, null]);

  const [titleLink, editBtn] = ui.editButtons('c1');
  ui.click(editBtn);
  await flush();
  // 取数在途：抽屉还没开，被点的那一行上两个编辑入口（标题 + 操作列）都在在途态
  assert.equal(env.$('dlgCaseEdit').open, false);
  assert.equal(ui.count('cases/get'), 1);
  assert.equal(ui.count('ai/improve-get'), 1);
  assert.deepEqual(ui.busy('c1'), ['true', 'true']);
  assert.deepEqual(ui.busy('c2'), [null, null], 'other rows are not affected');

  // 慢网络下连点（标题、操作列交替再点三次）：不重复发请求
  ui.click(titleLink);
  ui.click(editBtn);
  ui.click(titleLink);
  await flush();
  assert.equal(ui.count('cases/get'), 1);
  assert.equal(ui.count('ai/improve-get'), 1);

  // 在途期间列表重绘（别处改了数据）：这一行的在途态不能丢
  env.TC.cases.render();
  assert.deepEqual(ui.busy('c1'), ['true', 'true']);

  // 落定：抽屉以这条用例打开，行上的在途态与抽屉里的锁一起收掉
  ui.take('cases/get', (p) => p.id === 'c1').resolve({
    item: { id: 'c1', code: 'TC-1', title: '登录成功', module: '登录', priority: 'P1', status: 'approved', steps: [{ action: '打开登录页', expected: '显示登录表单' }] },
  });
  ui.take('ai/improve-get', (p) => p.caseId === 'c1').resolve({ item: null });
  await flush();
  assert.equal(env.$('dlgCaseEdit').open, true);
  assert.equal(env.TC.cases.S.edit.id, 'c1');
  assert.deepEqual(ui.busy('c1'), [null, null]);
  assert.equal(env.$('caseEditSubmit').dataset.busy, undefined);
  assert.equal(env.$('caseEditSubmit').disabled, false);
  assert.equal(env.$('caseEditBody').getAttribute('aria-busy'), null);

  // 落定后再点：重新读一次（在途读取只在途时复用，不拿旧数据开抽屉）
  env.TC.closeDialog(env.$('dlgCaseEdit'));
  ui.click(ui.editButtons('c1')[1]);
  await flush();
  assert.equal(ui.count('cases/get'), 2);
  assert.equal(ui.count('ai/improve-get'), 2);
  assert.deepEqual(ui.busy('c1'), ['true', 'true']);
});

test('WHTEST-1171 clicking another row while the first loads opens the one clicked last', async () => {
  const env = setup(CASES);
  env.TC.cases.bind();
  const ui = listWith(env);
  ui.click(ui.editButtons('c1')[0]);
  await flush();
  ui.click(ui.editButtons('c2')[0]);
  await flush();
  assert.equal(env.TC.cases.S.edit.id, 'c2');
  assert.equal(ui.count('cases/get'), 2);
  assert.deepEqual(ui.busy('c1'), ['true', 'true']);
  assert.deepEqual(ui.busy('c2'), ['true', 'true']);

  // 先点的 c1 先回来：它的会话已被 c2 顶掉，不开抽屉，只收掉自己那一行的在途态
  ui.take('cases/get', (p) => p.id === 'c1').resolve({ item: { id: 'c1', title: '登录成功', steps: [] } });
  ui.take('ai/improve-get', (p) => p.caseId === 'c1').resolve({ item: null });
  await flush();
  assert.equal(env.$('dlgCaseEdit').open, false);
  assert.deepEqual(ui.busy('c1'), [null, null]);
  assert.deepEqual(ui.busy('c2'), ['true', 'true']);

  // 回到 c1 再点：c1 的读取已落定，是新的一组请求
  ui.click(ui.editButtons('c1')[1]);
  await flush();
  assert.equal(ui.count('cases/get'), 3);
  assert.equal(env.TC.cases.S.edit.id, 'c1');

  // 最后点的那次打开抽屉；更早的 c2 回来后什么都不做
  ui.take('cases/get', (p) => p.id === 'c1').resolve({ item: { id: 'c1', title: '登录成功', steps: [] } });
  ui.take('ai/improve-get', (p) => p.caseId === 'c1').resolve({ item: null });
  await flush();
  assert.equal(env.$('dlgCaseEdit').open, true);
  assert.equal(env.TC.cases.S.edit.id, 'c1');
  ui.take('cases/get', (p) => p.id === 'c2').resolve({ item: { id: 'c2', title: '退出登录', steps: [] } });
  ui.take('ai/improve-get', (p) => p.caseId === 'c2').resolve({ item: null });
  await flush();
  assert.equal(env.TC.cases.S.edit.id, 'c1');
  assert.deepEqual(ui.busy('c2'), [null, null]);
});

test('WHTEST-1171 failed detail read: no drawer, in-flight state gone, controls unlocked, retry works', async () => {
  const env = setup(CASES);
  env.TC.cases.bind();
  const ui = listWith(env);
  ui.click(ui.editButtons('c1')[1]);
  await flush();
  assert.deepEqual(ui.busy('c1'), ['true', 'true']);
  ui.take('cases/get', (p) => p.id === 'c1').reject(Object.assign(new Error('boom'), { code: 'not_found' }));
  ui.take('ai/improve-get', (p) => p.caseId === 'c1').resolve({ item: null });
  await flush();
  assert.equal(env.$('dlgCaseEdit').open, false);
  assert.deepEqual(ui.busy('c1'), [null, null]);
  assert.equal(env.$('caseEditSubmit').dataset.busy, undefined);
  assert.equal(env.$('caseEditSubmit').disabled, false);
  assert.equal(env.$('caseBtnImprove').dataset.busy, undefined);
  assert.equal(env.$('caseEditBody').getAttribute('aria-busy'), null);
  assert.equal(env.calls.toasts.length, 1);
  assert.equal(env.calls.toasts[0].tone, 'error');

  // 失败后再点：在途表里已经没有它，是新的一组请求，可以重试
  ui.click(ui.editButtons('c1')[1]);
  await flush();
  assert.equal(ui.count('cases/get'), 2);
  ui.take('cases/get', (p) => p.id === 'c1').resolve({ item: { id: 'c1', title: '登录成功', steps: [] } });
  ui.take('ai/improve-get', (p) => p.caseId === 'c1').resolve({ item: null });
  await flush();
  assert.equal(env.$('dlgCaseEdit').open, true);
});

test('WHTEST-1171 deep link: a full item is not re-read and shares its suggestion read', async () => {
  const env = setup(CASES);
  env.TC.cases.bind();
  const full = { id: 'c1', title: '登录成功', steps: [{ action: '打开', expected: '显示' }] };
  const take = (action) => {
    const i = env.pending.invoke.findIndex((p) => p.action === action);
    assert.ok(i >= 0, 'expected a pending ' + action + ' request');
    return env.pending.invoke.splice(i, 1)[0];
  };
  const count = (action) => env.calls.invoke.filter((c) => c.action === action).length;
  // 深链（需求管理里点用例名）：openById 自己读一次全量条目，带 steps 的条目不再读第二遍
  const first = env.TC.cases.openById('c1');
  await flush();
  take('cases/get').resolve({ item: full });
  await flush();
  assert.equal(count('cases/get'), 1, 'the full item brought by the deep link is not fetched again');
  assert.equal(count('ai/improve-get'), 1);
  // 深链连着触发两次：详情各读各的（openById 的职责），在途的已存建议读取共用一组
  const second = env.TC.cases.openById('c1');
  await flush();
  take('cases/get').resolve({ item: full });
  await flush();
  assert.equal(count('cases/get'), 2);
  assert.equal(count('ai/improve-get'), 1, 'one suggestion read while the first is still in flight');
  take('ai/improve-get').resolve({ item: null });
  await first;
  await second;
  await flush();
  assert.equal(env.$('dlgCaseEdit').open, true);
  assert.equal(env.TC.cases.S.edit.id, 'c1');
});
"""


def _run_node(tmp_path: Path, name: str, pattern: str, expected_pass: int) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过 test-cases 前端行为用例")
    harness = tmp_path / f"tc_ui_{name}.test.mjs"
    harness.write_text(_NODE_HARNESS, encoding="utf-8")
    result = subprocess.run(
        [node, "--test", "--test-reporter=tap", f"--test-name-pattern={pattern}", str(harness)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, "TC_UI_DIR": str(TC_PLUGIN_DIR / "ui")},
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-8000:]
    assert "# fail 0" in result.stdout, result.stdout[-4000:]
    assert f"# pass {expected_pass}" in result.stdout, result.stdout[-4000:]


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_reqpicker_clears_group_folds_when_keyword_changes_node(tmp_path: Path) -> None:
    """WHTEST-1170: the real input listeners of the AI dialog's requirement picker.

    The toolbar requirement filter this test also used to drive became the module → requirement
    tree (no picker of its own); its behaviour is pinned in tests/test_test_cases_requirement_tree.py.
    """
    _run_node(tmp_path, "reqpicker_whtest1170", "WHTEST-1170", expected_pass=1)


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_edit_drawer_inflight_feedback_and_single_flight_node(tmp_path: Path) -> None:
    """WHTEST-1171: real click listeners on the case list."""
    _run_node(tmp_path, "edit_drawer_whtest1171", "WHTEST-1171", expected_pass=4)


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_fallback_groups_filter_and_fold_through_real_attribute_parsing(tmp_path: Path) -> None:
    """WHTEST-1495: the no-document / no-module fallback groups of the requirement tree.

    Browsers parse attribute values with the HTML5 tokenizer, which turns U+0000 into U+FFFD;
    the fallback group keys used to be U+0000, so real browsers could not match them back from
    the dataset while this harness (which kept NUL verbatim) could. The harness parser now
    applies the same substitution and the test locates the fallback rows by visible copy.
    """
    _run_node(tmp_path, "fallback_groups_whtest1495", "WHTEST-1495", expected_pass=1)


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_narrow_requirement_select_clear_over_oversized_module_keeps_echo(tmp_path: Path) -> None:
    """WHTEST-1496: the narrow-screen requirement select's echo after an over-limit clear."""
    _run_node(tmp_path, "req_select_echo_whtest1496", "WHTEST-1496", expected_pass=1)
