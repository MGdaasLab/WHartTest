"""Persistent step-by-step Playwright browser session manager on execution nodes.

Architecture:
- Does NOT require modifying the Go `wharttest-node` binary: relies exclusively on
  the existing concurrent JSON-RPC primitives (`env.probe`, `fs.getcwd`, `fs.write`
  with `mode=0600`, `fs.read`, `fs.delete`, `exec.run`, `exec.kill`).
- On Windows (`proc_windows.go`), `exec.run` attaches every child process to a
  JobObject with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`. Instead of spawning a
  detached Chromium that would be killed as soon as `exec.run` exits, we keep ONE
  long-lived Node.js Playwright driver process (`driver.mjs`) running inside a
  background `exec.run` RPC task, and exchange single-step commands/results over
  atomic JSON files in `.wharttest/ui-explore/<sessionId>/` via concurrent
  `fs.write` / `fs.read` RPCs.
- When the session closes (or the node disconnects), `exec.kill` terminates the
  entire JobObject / process group cleanly with zero leaked Chrome windows.
- If an exploration session runs close to the node's `maxExecTimeoutSeconds`
  ceiling (default 300s), the manager transparently rotates the daemon process
  carrying `storageState` (cookies + localStorage) and the current URL so long
  multi-page test cases never hit a 5-minute wall.
- Hard invariant: ONLY steps that actually executed and PASSED in the live node
  browser are appended to `session.recorded_steps`. `build_verified_case_steps`
  builds persisted UI test cases exclusively from `recorded_steps`, preventing
  hallucinated locators or unexecuted actions from ever entering the database.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import ipaddress
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from .domain_plugin_common import DomainActionError, clean_text

logger = logging.getLogger("wharttest.ai.ui_browser")

EXPLORE_DIRNAME = ".wharttest/ui-explore"
SESSION_PREFIX = "uib-"
EXEC_ID_PREFIX = "uiexplore-"

# Budgets & limits
MAX_CONCURRENT_SESSIONS = 24
MAX_SESSIONS_PER_USER = 10
SESSION_IDLE_TTL_SECONDS = 600.0
DAEMON_EXEC_TIMEOUT_MS = 290_000
DAEMON_ROTATE_AGE_SECONDS = 245.0
READY_WAIT_SECONDS = 45.0
STEP_WAIT_PAD_SECONDS = 18.0
POLL_INTERVAL_SECONDS = 0.15
CLOSE_GRACE_SECONDS = 3.5
MAX_RECORDED_STEPS = 500
MAX_CAPTURED_APIS = 1000
MAX_STEP_NETWORK_ITEMS = 30
MAX_BATCH_MICRO_STEPS = 20
MAX_STEP_TIMEOUT_MS = 60_000
DEFAULT_STEP_TIMEOUT_MS = 12_000
MAX_SCREENSHOT_B64_CHARS = 520_000  # ~390 KB raw JPEG

ALLOWED_LOCATOR_STRATEGIES = frozenset(
    {"css", "xpath", "testid", "role", "text", "label", "placeholder"}
)
ALLOWED_STEP_ACTIONS = frozenset(
    {
        "goto",
        "click",
        "dblclick",
        "fill",
        "type",
        "clear",
        "upload",
        "press",
        "select",
        "check",
        "uncheck",
        "hover",
        "wait",
        "scroll",
        "screenshot",
        "extract",
        "assert",
        "network",
        "scan_apis",
    }
)
ALLOWED_ASSERT_TYPES = frozenset(
    {
        "visible",
        "hidden",
        "enabled",
        "disabled",
        "checked",
        "textContains",
        "textEquals",
        "valueEquals",
        "attrEquals",
        "urlContains",
        "urlEquals",
        "titleContains",
        "countEquals",
    }
)
ALLOWED_EXTRACT_SOURCES = frozenset({"text", "value", "attr", "url", "title", "count"})
ELEMENT_INTERACTION_ACTIONS = frozenset(
    {
        "click",
        "dblclick",
        "fill",
        "type",
        "clear",
        "upload",
        "press",
        "select",
        "check",
        "uncheck",
        "hover",
    }
)
_ELEMENT_REQUIRED_ACTIONS = frozenset(
    {"click", "dblclick", "fill", "type", "clear", "upload", "select", "check", "uncheck", "hover"}
)
_UPLOAD_FILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_ELEMENT_ASSERT_TYPES = frozenset(
    {"visible", "hidden", "enabled", "disabled", "checked", "textContains", "textEquals", "valueEquals", "attrEquals", "countEquals"}
)
_METADATA_HOSTS = frozenset(
    {"169.254.169.254", "metadata.google.internal", "100.100.100.200"}
)
_SENSITIVE_KEY_RE = re.compile(r"(pass|pwd|secret|token|apikey|api_key|auth|cookie|credential)", re.I)
_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}\Z")


# ---------------------------------------------------------------------------
# Node.js Playwright persistent session daemon (written to node session dir)
# ---------------------------------------------------------------------------

NODE_DRIVER_MJS = r"""
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

const configPath = process.argv[2];
if (!configPath) {
  console.error('Missing config path');
  process.exit(2);
}

const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
const sessionDir = config.sessionDir;
const baseUrl = String(config.baseUrl || '');
const startUrl = String(config.startUrl || baseUrl || '');
const headless = config.headless !== false;
const playwrightHint = String(config.playwrightHint || '');
const browserExe = String(config.browserExe || '');
const storageStatePath = String(config.storageStatePath || '');
const maxLifetimeMs = Math.max(30_000, Number(config.maxLifetimeMs || 275_000));
const startedAt = Date.now();

// 出网白名单（与托管 runner 同源口径）：项目策略下发主机名 / IP 字面量；baseUrl 与
// startUrl 自身地址启动期并入集合（空表兜底只剩被测系统自身这一档，绝不 fail-open 放行任意主机）。
const METADATA_HOSTS = new Set(['169.254.169.254', 'metadata.google.internal', '100.100.100.200']);
const allowHostsRaw = Array.isArray(config.allowHosts) ? config.allowHosts : [];

function normalizeHost(raw) {
  return String(raw || '').trim().toLowerCase().replace(/\.$/, '');
}

const allowedHosts = new Set(allowHostsRaw.map(normalizeHost).filter(Boolean));
for (const rawUrl of [baseUrl, startUrl]) {
  if (!rawUrl) continue;
  try {
    const h = normalizeHost(new URL(rawUrl).hostname);
    if (h) allowedHosts.add(h);
  } catch {}
}

function isHostAllowed(urlStr) {
  let u;
  try {
    u = new URL(urlStr);
  } catch {
    return { ok: false, reason: '非法 URL：' + redactUrlForGuard(urlStr) };
  }
  const scheme = u.protocol.toLowerCase();
  if (scheme === 'about:' || scheme === 'data:' || scheme === 'blob:') {
    return { ok: true, reason: '' };
  }
  if (scheme !== 'http:' && scheme !== 'https:') {
    return { ok: false, reason: '禁止访问非 http/https 协议：' + scheme };
  }
  const host = normalizeHost(u.hostname);
  if (!host || METADATA_HOSTS.has(host)) {
    return { ok: false, reason: '目标主机禁止访问（元数据保护）：' + (host || urlStr) };
  }
  if (allowedHosts.size === 0) {
    return { ok: false, reason: '项目未配置出网白名单且未提供被测系统地址，已按 fail-closed 全部拒绝。' };
  }
  for (const entry of allowedHosts) {
    if (entry === host) return { ok: true, reason: '' };
    if (entry.startsWith('*.') && host.endsWith(entry.slice(1)) && host.length > entry.length - 1) {
      return { ok: true, reason: '' };
    }
  }
  return { ok: false, reason: '目标主机 ' + host + ' 不在项目允许出网名单范围内，已拦截。' };
}

function redactUrlForGuard(rawUrl) {
  try {
    const u = new URL(String(rawUrl || ''));
    if (u.username || u.password) {
      u.username = '******';
      u.password = '******';
    }
    return u.toString();
  } catch {
    return String(rawUrl || '');
  }
}

function atomicWriteJson(targetPath, obj) {
  const payload = JSON.stringify(obj);
  const tmp = `${targetPath}.${process.pid}.${Date.now()}.tmp`;
  fs.writeFileSync(tmp, payload, { encoding: 'utf8', mode: 0o600 });
  for (let i = 0; i < 5; i += 1) {
    try {
      fs.renameSync(tmp, targetPath);
      return;
    } catch {
      if (i === 4) {
        fs.writeFileSync(targetPath, payload, { encoding: 'utf8', mode: 0o600 });
        try { fs.unlinkSync(tmp); } catch {}
        return;
      }
    }
  }
}

function addCandidateModuleDirs(dirs, root) {
  if (!root) return;
  let cur = root;
  for (let i = 0; i < 4; i += 1) {
    dirs.add(path.join(cur, 'node_modules'));
    dirs.add(path.join(cur, 'node_modules', 'whart-ui', 'node_modules'));
    dirs.add(path.join(cur, 'lib', 'node_modules'));
    dirs.add(path.join(cur, 'lib', 'node_modules', 'whart-ui', 'node_modules'));
    const parent = path.dirname(cur);
    if (!parent || parent === cur) break;
    cur = parent;
  }
}

function loadPlaywright() {
  const req = createRequire(import.meta.url);
  for (const pkg of ['playwright', 'playwright-core']) {
    try { return req(pkg); } catch {}
  }

  const dirs = new Set();
  if (playwrightHint) {
    try { addCandidateModuleDirs(dirs, path.dirname(fs.realpathSync(playwrightHint))); } catch {}
    addCandidateModuleDirs(dirs, path.dirname(playwrightHint));
  }
  const home = os.homedir();
  if (home) {
    dirs.add(path.join(home, '.wharttest-node', 'env', 'playwright', 'current', 'node_modules'));
    dirs.add(path.join(home, '.wharttest-node', 'env', 'nodejs', 'current', 'node_modules'));
  }
  if (process.env.NODE_PATH) {
    for (const entry of process.env.NODE_PATH.split(path.delimiter)) {
      if (entry) dirs.add(entry);
    }
  }
  if (process.env.APPDATA) {
    dirs.add(path.join(process.env.APPDATA, 'npm', 'node_modules'));
    dirs.add(path.join(process.env.APPDATA, 'npm', 'node_modules', 'whart-ui', 'node_modules'));
  }
  addCandidateModuleDirs(dirs, path.dirname(process.execPath));
  if (process.env.PATH) {
    for (const binDir of process.env.PATH.split(path.delimiter)) {
      if (!binDir) continue;
      for (const tool of ['whart-ui', 'whart-ui.cmd', 'playwright', 'playwright.cmd']) {
        const candidate = path.join(binDir, tool);
        if (fs.existsSync(candidate)) {
          addCandidateModuleDirs(dirs, binDir);
          try {
            const real = fs.realpathSync(candidate);
            addCandidateModuleDirs(dirs, path.dirname(real));
          } catch {}
        }
      }
    }
  }

  const tried = [];
  for (const modDir of dirs) {
    for (const pkg of ['playwright', 'playwright-core']) {
      const full = path.join(modDir, pkg);
      if (!fs.existsSync(full)) continue;
      tried.push(full);
      try {
        return req(full);
      } catch {}
    }
  }
  throw new Error(
    `节点上未找到 Playwright Node 模块（已尝试：${tried.slice(0, 6).join(', ') || '默认路径'}）。` +
    '请确认节点已安装 Playwright 或 whart-ui。',
  );
}

function renderTemplate(text, variables) {
  const raw = String(text ?? '');
  if (!raw || !raw.includes('{{')) return raw;
  return raw.replace(/\{\{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\}\}/g, (full, key) => (
    Object.prototype.hasOwnProperty.call(variables, key) ? String(variables[key]) : full
  ));
}

function buildLocator(page, locator, variables) {
  const strategy = String(locator?.strategy || 'css').toLowerCase();
  const rawValue = renderTemplate(String(locator?.value || '').trim(), variables);
  if (!rawValue) throw new Error('定位器表达式为空。');
  if (strategy === 'css') return page.locator(rawValue);
  if (strategy === 'xpath') {
    return page.locator(rawValue.startsWith('xpath=') ? rawValue : `xpath=${rawValue}`);
  }
  if (strategy === 'testid') return page.getByTestId(rawValue);
  if (strategy === 'text') return page.getByText(rawValue);
  if (strategy === 'label') return page.getByLabel(rawValue);
  if (strategy === 'placeholder') return page.getByPlaceholder(rawValue);
  if (strategy === 'role') {
    const idx = rawValue.indexOf(':');
    if (idx > 0) {
      const roleName = rawValue.slice(0, idx).trim();
      const accName = rawValue.slice(idx + 1).trim();
      return accName ? page.getByRole(roleName, { name: accName }) : page.getByRole(roleName);
    }
    return page.getByRole(rawValue);
  }
  return page.locator(rawValue);
}

const SCRAPE_JS = () => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const cleanLabel = (s) => clean(s).replace(/^[*＊\s]+/, '').replace(/[:：]\s*$/, '').trim();
  const isVisible = (el) => {
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
    return true;
  };
  const cssEscape = (s) => (window.CSS && CSS.escape) ? CSS.escape(s) : s.replace(/([^\w-])/g, '\\$1');
  const labelFor = (el) => {
    const aria = cleanLabel(el.getAttribute('aria-label'));
    if (aria) return aria;
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const parts = labelledBy.split(/\s+/).map((id) => {
        const t = document.getElementById(id);
        return t ? cleanLabel(t.innerText || t.textContent) : '';
      }).filter(Boolean);
      if (parts.length) return parts.join(' ');
    }
    if (el.id) {
      const lb = document.querySelector(`label[for="${cssEscape(el.id)}"]`);
      if (lb) {
        const txt = cleanLabel(lb.innerText || lb.textContent);
        if (txt) return txt;
      }
    }
    const parentLabel = el.closest('label');
    if (parentLabel) {
      const clone = parentLabel.cloneNode(true);
      clone.querySelectorAll('input,select,textarea').forEach((n) => n.remove());
      const txt = cleanLabel(clone.innerText || clone.textContent);
      if (txt) return txt;
    }
    const formItem = el.closest('.ant-form-item, .el-form-item');
    if (formItem) {
      const lbl = formItem.querySelector('.ant-form-item-label label, .el-form-item__label');
      if (lbl) {
        const txt = cleanLabel(lbl.innerText || lbl.textContent);
        if (txt) return txt;
      }
    }
    return '';
  };
  const stableId = (id) => Boolean(id && !/\d{5,}|^rc_select_|^:r[0-9a-z]+:$/i.test(id));
  const roleOf = (el) => {
    const explicit = clean(el.getAttribute('role'));
    if (explicit) return explicit;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a' && el.hasAttribute('href')) return 'link';
    if (tag === 'button') return 'button';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'select') return 'combobox';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'submit' || t === 'button' || t === 'reset') return 'button';
      if (t === 'text' || t === 'email' || t === 'search' || t === 'tel' || t === 'url' || t === '') return 'textbox';
      return '';
    }
    return '';
  };
  const cssPath = (el) => {
    if (stableId(el.id)) return `#${cssEscape(el.id)}`;
    const tag = el.tagName.toLowerCase();
    const tid = el.getAttribute('data-testid') || el.getAttribute('data-test');
    if (tid) return `[data-testid="${tid.replace(/"/g, '\\"')}"]`;
    const nameAttr = el.getAttribute('name');
    if (nameAttr) {
      const sel = `${tag}[name="${nameAttr.replace(/"/g, '\\"')}"]`;
      if (document.querySelectorAll(sel).length === 1) return sel;
    }
    const parts = [];
    let cur = el;
    for (let depth = 0; cur && cur.nodeType === 1 && depth < 5; depth += 1) {
      if (stableId(cur.id)) {
        parts.unshift(`#${cssEscape(cur.id)}`);
        break;
      }
      const ctag = cur.tagName.toLowerCase();
      let seg = ctag;
      const parent = cur.parentElement;
      if (parent) {
        const same = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
        if (same.length > 1) seg += `:nth-of-type(${same.indexOf(cur) + 1})`;
      }
      parts.unshift(seg);
      cur = parent;
    }
    return parts.join(' > ');
  };

  const INTERACTIVE_SEL = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'textarea',
    'select',
    '[role="button"]',
    '[role="link"]',
    '[role="textbox"]',
    '[role="tab"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="combobox"]',
    '[role="menuitem"]',
    '[role="option"]',
    '[role="switch"]',
    '[data-testid]',
    '[contenteditable="true"]',
    '.ant-select-selector',
    '.ant-select-item-option',
    '.ant-menu-item',
    '.ant-menu-submenu-title',
    '.ant-tabs-tab',
    '.ant-dropdown-menu-item',
    '.ant-modal-close',
    '.el-menu-item',
    '.el-sub-menu__title',
    '.el-tabs__item',
    '.el-dropdown-menu__item',
    '.el-dialog__headerbtn',
    '.el-drawer__close-btn',
  ].join(',');

  // Prioritize visible overlays (Ant Design + Element Plus modals, drawers, dropdown popups) before background DOM.
  const overlayContainers = Array.from(document.querySelectorAll(
    '[role="dialog"], .ant-modal-content, .ant-drawer-content, .ant-select-dropdown:not(.ant-select-dropdown-hidden), .ant-dropdown:not(.ant-dropdown-hidden), .ant-popover:not(.ant-popover-hidden), .el-dialog, .el-drawer, .el-message-box, .el-select-dropdown, .el-dropdown-menu, .el-popper[aria-hidden="false"]'
  )).filter(isVisible);

  // 同构长表格行折叠（仅针对非弹窗的底层表格数据行，保留前 8 行完整元素，永不截断导航/顶栏/筛选器/弹窗/表单）。
  const MAX_REPEATING_TABLE_ROWS = 8;
  const tableSeenRows = new Map();
  const tableCollapsedRows = new Map();
  const findRepeatingRow = (el) => {
    const row = el.closest('tbody > tr, .ant-table-tbody > tr, .el-table__body tbody > tr, [role="row"]');
    if (!row) return null;
    if (row.closest('thead') || row.querySelector('th')) return null;
    const container = row.closest('tbody, [role="table"], [role="grid"], .el-table__body, .ant-table-tbody');
    if (!container) return null;
    return { container, row };
  };

  const ordered = [];
  const seenNodes = new Set();
  for (const box of overlayContainers) {
    for (const el of box.querySelectorAll(INTERACTIVE_SEL)) {
      if (!seenNodes.has(el) && isVisible(el)) {
        seenNodes.add(el);
        ordered.push({ el, inOverlay: true });
      }
    }
  }
  for (const el of document.querySelectorAll(INTERACTIVE_SEL)) {
    if (!seenNodes.has(el) && isVisible(el)) {
      seenNodes.add(el);
      const rep = findRepeatingRow(el);
      if (rep) {
        let rows = tableSeenRows.get(rep.container);
        if (!rows) {
          rows = new Set();
          tableSeenRows.set(rep.container, rows);
        }
        if (!rows.has(rep.row)) {
          if (rows.size >= MAX_REPEATING_TABLE_ROWS) {
            let skipped = tableCollapsedRows.get(rep.container);
            if (!skipped) {
              skipped = new Set();
              tableCollapsedRows.set(rep.container, skipped);
            }
            skipped.add(rep.row);
            continue;
          }
          rows.add(rep.row);
        }
      }
      ordered.push({ el, inOverlay: false });
    }
  }
  // Native file inputs are commonly styled as display:none behind an upload button; include
  // them even when hidden so upload steps can target the real <input type="file">.
  for (const el of document.querySelectorAll('input[type="file"]')) {
    if (!seenNodes.has(el)) {
      seenNodes.add(el);
      ordered.push({ el, inOverlay: Boolean(el.closest('[role="dialog"], .ant-modal-content, .ant-drawer-content')) });
    }
  }
  const collapsedRowGroups = [];
  for (const [container, skipped] of tableCollapsedRows.entries()) {
    if (skipped.size > 0) {
      collapsedRowGroups.push({
        container: container.tagName ? container.tagName.toLowerCase() : 'table',
        shownRows: MAX_REPEATING_TABLE_ROWS,
        collapsedRows: skipped.size,
      });
    }
  }

  const results = [];
  for (const { el, inOverlay } of ordered) {
    const tag = el.tagName.toLowerCase();
    const type = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    const isFileInput = tag === 'input' && type === 'file';
    const text = clean(el.innerText || el.textContent).slice(0, 80);
    const placeholder = clean(el.getAttribute('placeholder'));
    const label = labelFor(el);
    const title = clean(el.getAttribute('title'));
    const role = roleOf(el);
    const tid = clean(el.getAttribute('data-testid') || el.getAttribute('data-test'));
    const nameAttr = clean(el.getAttribute('name'));
    const displayName = (label || text || placeholder || title || nameAttr || (isFileInput ? '文件上传' : tag)).slice(0, 64);

    const candidates = [];
    if (tid) candidates.push({ strategy: 'testid', value: tid });
    if (stableId(el.id)) candidates.push({ strategy: 'css', value: `#${cssEscape(el.id)}` });
    if (isFileInput && document.querySelectorAll('input[type="file"]').length === 1) {
      candidates.push({ strategy: 'css', value: 'input[type="file"]' });
    }
    if (placeholder) candidates.push({ strategy: 'placeholder', value: placeholder });
    if (role && (label || text)) {
      const acc = (tag === 'input' || tag === 'textarea' || tag === 'select') ? label : (text || label);
      if (acc && acc.length <= 50) candidates.push({ strategy: 'role', value: `${role}:${acc}` });
    }
    if (label && label.length <= 40 && (tag === 'input' || tag === 'textarea' || tag === 'select')) {
      candidates.push({ strategy: 'label', value: label });
    }
    const sel = cssPath(el);
    if (sel) candidates.push({ strategy: 'css', value: sel });
    if (text && text.length <= 40 && !['input', 'textarea', 'select'].includes(tag)) {
      candidates.push({ strategy: 'text', value: text });
    }

    const dedup = [];
    const seenCand = new Set();
    for (const c of candidates) {
      const key = `${c.strategy}:${c.value}`;
      if (!seenCand.has(key)) {
        seenCand.add(key);
        dedup.push(c);
      }
    }
    if (!dedup.length) continue;

    const item = {
      tag,
      type,
      role,
      name: displayName,
      text: text.slice(0, 60),
      placeholder: placeholder.slice(0, 60),
      inOverlay,
      disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
      candidates: dedup,
    };
    if (tag === 'input' && (type === 'checkbox' || type === 'radio')) {
      item.checked = Boolean(el.checked);
    } else if (tag === 'input' && type !== 'password') {
      const val = String(el.value || '').slice(0, 60);
      if (val) item.value = val;
    } else if (tag === 'textarea') {
      const val = String(el.value || '').slice(0, 60);
      if (val) item.value = val;
    }
    results.push(item);
  }

  // Gather compact visible text (alerts/modals/headings first, then body snippet).
  const alertTexts = [];
  for (const sel of ['.ant-message-notice', '.ant-notification-notice', '.ant-form-item-explain-error', '[role="alert"]', '.ant-modal-title', '.ant-drawer-title', '.el-message__content', '.el-form-item__error', '.el-notification__content', '.el-dialog__title', '.el-drawer__title']) {
    for (const n of document.querySelectorAll(sel)) {
      if (isVisible(n)) {
        const t = clean(n.innerText || n.textContent);
        if (t && !alertTexts.includes(t)) alertTexts.push(t.slice(0, 180));
      }
    }
  }
  const bodyText = clean(document.body ? document.body.innerText : '').slice(0, 1400);
  return {
    url: location.href,
    title: clean(document.title).slice(0, 140),
    alerts: alertTexts.slice(0, 8),
    pageText: bodyText,
    collapsedRowGroups,
    rawElements: results,
  };
};

async function inspectLivePage(page, captureScreenshot) {
  let scraped;
  try {
    scraped = await page.evaluate(SCRAPE_JS);
  } catch (err) {
    scraped = {
      url: page.url() || '',
      title: '',
      alerts: [],
      pageText: '',
      rawElements: [],
      scrapeError: String(err?.message || err),
    };
  }

  const verified = [];
  let refCounter = 0;
  // 不再截断页面元素数量；仅给 Playwright 唯一性校验加 5s 预算，超时后其余元素仍原样输出首候选定位器。
  const verifyDeadline = Date.now() + 5000;
  for (const el of (scraped.rawElements || [])) {
    let best = null;
    let bestCount = 0;
    const cands = el.candidates || [];
    if (Date.now() < verifyDeadline) {
      for (const cand of cands) {
        try {
          const cnt = await buildLocator(page, cand, {}).count();
          if (cnt === 1) {
            best = cand;
            bestCount = 1;
            break;
          }
          if (cnt > 1 && best === null) {
            best = cand;
            bestCount = cnt;
          }
        } catch {}
      }
    } else if (cands.length > 0) {
      best = cands[0];
      bestCount = 0;
    }
    if (!best) continue;
    refCounter += 1;
    const entry = {
      ref: `e${refCounter}`,
      tag: el.tag,
      name: el.name,
      locator: best,
      matchCount: bestCount,
    };
    if (el.type) entry.type = el.type;
    if (el.role) entry.role = el.role;
    if (el.text && el.text !== el.name) entry.text = el.text;
    if (el.placeholder) entry.placeholder = el.placeholder;
    if (el.inOverlay) entry.inOverlay = true;
    if (el.disabled) entry.disabled = true;
    if (el.checked !== undefined) entry.checked = el.checked;
    if (el.value !== undefined) entry.value = el.value;
    verified.push(entry);
  }

  let screenshotB64 = '';
  if (captureScreenshot) {
    try {
      let buf = await page.screenshot({ type: 'jpeg', quality: 60, fullPage: false, timeout: 8000 });
      if (buf.length > 360_000) {
        buf = await page.screenshot({ type: 'jpeg', quality: 38, fullPage: false, timeout: 8000 });
      }
      screenshotB64 = buf.toString('base64');
    } catch {}
  }

  return {
    url: scraped.url || page.url() || '',
    title: scraped.title || '',
    alerts: scraped.alerts || [],
    pageText: scraped.pageText || '',
    collapsedRowGroups: scraped.collapsedRowGroups || [],
    elements: verified,
    screenshotB64,
  };
}

async function pollAssert(timeoutMs, checkFn, intervalMs = 200) {
  const start = Date.now();
  const deadline = start + Math.max(500, timeoutMs);
  let lastFailure = '断言条件未满足';
  while (true) {
    const remaining = Math.max(200, deadline - Date.now());
    try {
      const outcome = await checkFn(Math.min(remaining, 2500));
      if (outcome && outcome.ok) return outcome;
      if (outcome && outcome.message) lastFailure = String(outcome.message);
    } catch (err) {
      lastFailure = String(err?.message || err);
    }
    const now = Date.now();
    if (now >= deadline) {
      throw new Error(`${lastFailure}（已轮询等待 ${now - start}ms）`);
    }
    await new Promise((r) => setTimeout(r, Math.min(intervalMs, Math.max(20, deadline - now))));
  }
}

async function scanSiteApis(page, extraPathsText) {
  const defaultPaths = [
    '/v3/api-docs',
    '/v2/api-docs',
    '/openapi.json',
    '/swagger.json',
    '/swagger-resources',
    '/api/openapi.json',
    '/api/swagger.json',
    '/api-docs',
  ];
  const extras = String(extraPathsText || '')
    .split(/[\s,;]+/)
    .map((s) => s.trim())
    .filter((s) => s.startsWith('/'));
  const probePaths = [...new Set([...extras, ...defaultPaths])].slice(0, 20);

  return await page.evaluate(async ({ probePaths }) => {
    const origin = location.origin;
    const discovered = [];
    const seen = new Set();
    const openApiSources = [];
    let scannedScripts = 0;

    const addItem = (item) => {
      const method = String(item.method || 'GET').toUpperCase();
      let p = String(item.path || '').trim();
      if (!p || !p.startsWith('/')) return;
      p = p.split('?')[0].split('#')[0];
      if (p.length < 2 || p.length > 260) return;
      const key = `${method} ${p}`;
      if (seen.has(key)) return;
      seen.add(key);
      discovered.push({ ...item, method, path: p });
    };

    const resolveRef = (spec, obj, depth = 0) => {
      if (!obj || typeof obj !== 'object' || depth > 4) return obj;
      if (typeof obj.$ref === 'string' && obj.$ref.startsWith('#/')) {
        const parts = obj.$ref.slice(2).split('/');
        let cur = spec;
        for (const seg of parts) {
          if (cur && typeof cur === 'object' && seg in cur) cur = cur[seg];
          else return obj;
        }
        return resolveRef(spec, cur, depth + 1);
      }
      return obj;
    };

    const extractSchemaFields = (spec, schema, depth = 0) => {
      const resolved = resolveRef(spec, schema, depth);
      if (!resolved || typeof resolved !== 'object' || depth > 2) return null;
      const props = resolved.properties && typeof resolved.properties === 'object' ? resolved.properties : null;
      if (!props) return null;
      const reqSet = new Set(Array.isArray(resolved.required) ? resolved.required : []);
      const out = {};
      let cnt = 0;
      for (const [k, rawV] of Object.entries(props)) {
        if (cnt >= 40) break;
        cnt += 1;
        const v = resolveRef(spec, rawV, depth + 1) || {};
        const info = { type: String(v.type || (v.properties ? 'object' : 'any')) };
        if (reqSet.has(k)) info.required = true;
        if (Array.isArray(v.enum) && v.enum.length) info.enum = v.enum.slice(0, 12);
        if (v.description) info.description = String(v.description).slice(0, 120);
        out[k] = info;
      }
      return Object.keys(out).length ? out : null;
    };

    const parseOpenApiDoc = (spec, sourcePath) => {
      if (!spec || typeof spec !== 'object' || !spec.paths || typeof spec.paths !== 'object') return false;
      openApiSources.push(sourcePath);
      const basePath = typeof spec.basePath === 'string' && spec.basePath !== '/' ? spec.basePath.replace(/\/$/, '') : '';
      const METHODS = new Set(['get', 'post', 'put', 'patch', 'delete', 'head', 'options']);
      for (const [rawPath, pathItem] of Object.entries(spec.paths)) {
        if (!pathItem || typeof pathItem !== 'object') continue;
        const fullPath = `${basePath}${rawPath.startsWith('/') ? rawPath : '/' + rawPath}`;
        const sharedParams = Array.isArray(pathItem.parameters) ? pathItem.parameters : [];
        for (const [m, op] of Object.entries(pathItem)) {
          if (!METHODS.has(m.toLowerCase()) || !op || typeof op !== 'object') continue;
          const allParams = [...sharedParams, ...(Array.isArray(op.parameters) ? op.parameters : [])];
          const params = [];
          let reqSchema = null;
          for (const rawP of allParams) {
            const p = resolveRef(spec, rawP) || {};
            if (p.in === 'body' && p.schema) {
              reqSchema = extractSchemaFields(spec, p.schema);
              continue;
            }
            if (!p.name) continue;
            const ps = resolveRef(spec, p.schema) || {};
            const pItem = {
              name: String(p.name).slice(0, 80),
              in: String(p.in || 'query'),
              required: Boolean(p.required),
              type: String(p.type || ps.type || 'string'),
            };
            const enumVals = p.enum || ps.enum;
            if (Array.isArray(enumVals) && enumVals.length) pItem.enum = enumVals.slice(0, 12);
            if (p.description) pItem.description = String(p.description).slice(0, 120);
            params.push(pItem);
          }
          if (!reqSchema && op.requestBody && typeof op.requestBody === 'object') {
            const content = op.requestBody.content || {};
            const jsonMedia = content['application/json'] || content['multipart/form-data'] || Object.values(content)[0];
            if (jsonMedia && jsonMedia.schema) {
              reqSchema = extractSchemaFields(spec, jsonMedia.schema);
            }
          }
          const respCodes = [];
          if (op.responses && typeof op.responses === 'object') {
            for (const [code, r] of Object.entries(op.responses)) {
              const desc = r && typeof r === 'object' && r.description ? String(r.description).slice(0, 80) : '';
              respCodes.push(desc ? `${code}:${desc}` : String(code));
            }
          }
          addItem({
            source: 'openapi',
            method: m.toUpperCase(),
            path: fullPath,
            summary: String(op.summary || op.operationId || '').slice(0, 200),
            description: String(op.description || '').slice(0, 500),
            params: params.slice(0, 30),
            requestSchema: reqSchema,
            responseCodes: respCodes.slice(0, 12),
          });
        }
      }
      return true;
    };

    const fetchJsonWithTimeout = async (url, ms = 2500) => {
      const ctrl = new AbortController();
      const timer = setTimeout(() => ctrl.abort(), ms);
      try {
        const res = await fetch(url, { credentials: 'include', signal: ctrl.signal });
        if (!res.ok) return null;
        const ct = String(res.headers.get('content-type') || '').toLowerCase();
        const text = await res.text();
        if (!ct.includes('json') && !text.trim().startsWith('{') && !text.trim().startsWith('[')) return null;
        return JSON.parse(text);
      } catch {
        return null;
      } finally {
        clearTimeout(timer);
      }
    };

    // 1. 探测 OpenAPI / Swagger 文档（含 swagger-resources 分组跳转）
    const extraSpecPaths = [];
    for (const p of probePaths) {
      const doc = await fetchJsonWithTimeout(`${origin}${p}`);
      if (!doc) continue;
      if (Array.isArray(doc) && p.includes('swagger-resources')) {
        for (const grp of doc.slice(0, 8)) {
          const u = grp && (grp.url || grp.location);
          if (typeof u === 'string' && u.startsWith('/')) extraSpecPaths.push(u);
        }
        continue;
      }
      parseOpenApiDoc(doc, p);
    }
    for (const gp of [...new Set(extraSpecPaths)]) {
      const doc = await fetchJsonWithTimeout(`${origin}${gp}`);
      if (doc) parseOpenApiDoc(doc, gp);
    }

    // 2. 扫描同源已加载前端 JS 资源中的静态接口路径（扫出即补全，扫不出不影响）
    const scriptUrls = new Set();
    for (const s of document.querySelectorAll('script[src]')) {
      try {
        const u = new URL(s.getAttribute('src'), origin);
        if (u.origin === origin && /\.m?js(?:$|\?)/i.test(u.pathname)) scriptUrls.add(u.toString());
      } catch {}
    }
    for (const entry of performance.getEntriesByType('resource')) {
      try {
        const u = new URL(entry.name, origin);
        if (u.origin === origin && /\.m?js(?:$|\?)/i.test(u.pathname)) scriptUrls.add(u.toString());
      } catch {}
    }
    const deadline = Date.now() + 4500;
    const API_PATH_RE = /['"`](\/(?:api|v[1-9]\d*|admin|system|auth|user|manage|management|service|server|[a-zA-Z0-9_-]+Server)\/[a-zA-Z0-9_${}:/.-]{2,120})['"`]/g;
    const STATIC_SKIP_RE = /\.(?:js|mjs|css|map|png|jpe?g|gif|webp|svg|ico|woff2?|ttf|eot|html|json)(?:$|\?)/i;
    for (const sUrl of [...scriptUrls].slice(0, 25)) {
      if (Date.now() > deadline) break;
      try {
        const ctrl = new AbortController();
        const timer = setTimeout(() => ctrl.abort(), 1500);
        const res = await fetch(sUrl, { credentials: 'include', signal: ctrl.signal });
        clearTimeout(timer);
        if (!res.ok) continue;
        const text = await res.text();
        if (text.length > 2_500_000) continue;
        scannedScripts += 1;
        let match;
        while ((match = API_PATH_RE.exec(text)) !== null) {
          const rawP = match[1];
          if (STATIC_SKIP_RE.test(rawP) || rawP.includes('..') || rawP.includes('//')) continue;
          const ctxWindow = text.slice(Math.max(0, match.index - 80), Math.min(text.length, match.index + rawP.length + 80));
          let method = 'GET';
          const mHint = ctxWindow.match(/\b(?:method\s*[:=]\s*['"`](GET|POST|PUT|PATCH|DELETE)['"`]|\.(post|put|patch|delete|get)\s*\()/i);
          if (mHint) method = (mHint[1] || mHint[2] || 'GET').toUpperCase();
          addItem({ source: 'js_scan', method, path: rawP });
          if (discovered.length >= 400) break;
        }
      } catch {}
    }

    return {
      discoveredApis: discovered,
      openApiSources,
      scannedScripts,
    };
  }, { probePaths });
}

async function executeOneStep(page, step, variables) {
  const action = String(step.action || '').trim();
  const timeoutMs = Math.max(1000, Math.min(60_000, Number(step.timeoutMs || 12_000)));
  const rawVal = String(step.value ?? '');
  const renderedVal = renderTemplate(rawVal, variables);
  const renderedExpected = renderTemplate(String(step.expected ?? ''), variables);
  const locatorSpec = step.locator && typeof step.locator === 'object' && String(step.locator.value || '').trim()
    ? { strategy: String(step.locator.strategy || 'css'), value: String(step.locator.value).trim() }
    : null;

  const needLocator = () => {
    if (!locatorSpec) throw new Error(`动作 ${action} 需要目标元素定位器（locator 或 ref）。`);
    return buildLocator(page, locatorSpec, variables).first();
  };

  let message = '';
  let extracted = null;

  if (action === 'scan_apis') {
    const scanOut = await scanSiteApis(page, renderedVal);
    return {
      message: `接口路径扫描完成：发现 ${scanOut.discoveredApis.length} 个候选接口（OpenAPI 来源 ${scanOut.openApiSources.length} 个，扫描同源脚本 ${scanOut.scannedScripts} 个）。`,
      extracted: null,
      scanResult: scanOut,
    };
  }

  if (action === 'goto') {
    const targetUrl = renderedVal.startsWith('http://') || renderedVal.startsWith('https://')
      ? renderedVal
      : new URL(renderedVal || '/', baseUrl).toString();
    await page.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: timeoutMs });
    if (String(page.url() || '').startsWith('chrome-error:')) {
      throw new Error(`导航失败，页面落在错误页：${page.url()}`);
    }
    message = `已打开 ${page.url()}`;
  } else if (action === 'click') {
    await needLocator().click({ timeout: timeoutMs });
  } else if (action === 'dblclick') {
    await needLocator().dblclick({ timeout: timeoutMs });
  } else if (action === 'fill') {
    await needLocator().fill(renderedVal, { timeout: timeoutMs });
  } else if (action === 'type') {
    await needLocator().pressSequentially(renderedVal, { timeout: timeoutMs });
  } else if (action === 'clear') {
    await needLocator().clear({ timeout: timeoutMs });
  } else if (action === 'upload') {
    const localPath = String(step.filePath || '').trim();
    if (!localPath) throw new Error('上传步骤缺少节点本地文件路径（服务端未下发 filePath）。');
    await needLocator().setInputFiles(localPath, { timeout: timeoutMs });
    message = `已上传文件 ${String(step.fileName || '')}`;
  } else if (action === 'press') {
    const key = renderedVal || 'Enter';
    if (locatorSpec) {
      await needLocator().press(key, { timeout: timeoutMs });
    } else {
      await page.keyboard.press(key);
    }
  } else if (action === 'select') {
    await needLocator().selectOption(renderedVal, { timeout: timeoutMs });
  } else if (action === 'check') {
    await needLocator().check({ timeout: timeoutMs });
  } else if (action === 'uncheck') {
    await needLocator().uncheck({ timeout: timeoutMs });
  } else if (action === 'hover') {
    await needLocator().hover({ timeout: timeoutMs });
  } else if (action === 'scroll') {
    if (locatorSpec) {
      await needLocator().scrollIntoViewIfNeeded({ timeout: timeoutMs });
    } else {
      const dy = /^-?\d+$/.test(renderedVal) ? Number(renderedVal) : 500;
      await page.mouse.wheel(0, dy);
    }
  } else if (action === 'wait') {
    if (locatorSpec) {
      const state = ['visible', 'hidden', 'attached', 'detached'].includes(renderedVal) ? renderedVal : 'visible';
      await needLocator().waitFor({ state, timeout: timeoutMs });
    } else {
      const ms = Math.max(50, Math.min(30_000, /^\d+$/.test(renderedVal) ? Number(renderedVal) : 1000));
      await page.waitForTimeout(ms);
      message = `等待 ${ms} ms`;
    }
  } else if (action === 'screenshot') {
    message = '已截取当前视口截图';
  } else if (action === 'extract') {
    const src = String(step.extractSource || 'text');
    const varName = String(step.extractVar || '').trim();
    let val = '';
    if (src === 'url') val = String(page.url() || '');
    else if (src === 'title') val = String(await page.title() || '');
    else if (src === 'count') val = String(await buildLocator(page, locatorSpec, variables).count());
    else if (src === 'value') val = String(await needLocator().inputValue({ timeout: timeoutMs }));
    else if (src === 'attr') {
      const attrName = String(step.attrName || 'href').trim() || 'href';
      val = String((await needLocator().getAttribute(attrName, { timeout: timeoutMs })) || '');
    } else {
      val = String((await needLocator().innerText({ timeout: timeoutMs })) || '').trim();
    }
    extracted = { name: varName, value: val.slice(0, 300) };
    message = varName ? `已提取 ${varName}` : '已提取内容';
  } else if (action === 'assert') {
    const atype = String(step.assertType || 'visible');
    if (atype === 'urlContains') {
      const out = await pollAssert(timeoutMs, async () => {
        const actual = String(page.url() || '');
        if (actual.includes(renderedExpected)) return { ok: true, message: `URL 包含 ${renderedExpected}` };
        return { ok: false, message: `URL 未包含预期片段：期望包含 "${renderedExpected}"，实际为 "${actual}"` };
      });
      message = out.message;
    } else if (atype === 'urlEquals') {
      const out = await pollAssert(timeoutMs, async () => {
        const actual = String(page.url() || '');
        if (actual === renderedExpected) return { ok: true, message: `URL 等于 ${renderedExpected}` };
        return { ok: false, message: `URL 不匹配：期望 "${renderedExpected}"，实际为 "${actual}"` };
      });
      message = out.message;
    } else if (atype === 'titleContains') {
      const out = await pollAssert(timeoutMs, async () => {
        const actual = String((await page.title()) || '');
        if (actual.includes(renderedExpected)) return { ok: true, message: `页面标题包含 ${renderedExpected}` };
        return { ok: false, message: `页面标题未包含 "${renderedExpected}"，实际为 "${actual}"` };
      });
      message = out.message;
    } else if (atype === 'visible') {
      await needLocator().waitFor({ state: 'visible', timeout: timeoutMs });
    } else if (atype === 'hidden') {
      await needLocator().waitFor({ state: 'hidden', timeout: timeoutMs });
    } else if (atype === 'enabled') {
      await pollAssert(timeoutMs, async (tickTo) => {
        const ok = await needLocator().isEnabled({ timeout: tickTo });
        return ok ? { ok: true } : { ok: false, message: '元素当前不可用（disabled）。' };
      });
    } else if (atype === 'disabled') {
      await pollAssert(timeoutMs, async (tickTo) => {
        const ok = await needLocator().isDisabled({ timeout: tickTo });
        return ok ? { ok: true } : { ok: false, message: '元素当前处于可用状态（未禁用）。' };
      });
    } else if (atype === 'checked') {
      await pollAssert(timeoutMs, async (tickTo) => {
        const ok = await needLocator().isChecked({ timeout: tickTo });
        return ok ? { ok: true } : { ok: false, message: '复选框/单选框未被选中。' };
      });
    } else if (atype === 'textContains' || atype === 'textEquals') {
      await pollAssert(timeoutMs, async (tickTo) => {
        let actual = String((await needLocator().innerText({ timeout: tickTo })) || '').trim();
        if (!actual) {
          actual = String((await needLocator().textContent({ timeout: Math.min(tickTo, 1000) })) || '').trim();
        }
        const ok = atype === 'textContains' ? actual.includes(renderedExpected) : actual === renderedExpected;
        if (ok) return { ok: true };
        return {
          ok: false,
          message: atype === 'textContains'
            ? `文本未包含预期：期望包含 "${renderedExpected}"，实际为 "${actual.slice(0, 200)}"`
            : `文本不相等：期望 "${renderedExpected}"，实际为 "${actual.slice(0, 200)}"`,
        };
      });
    } else if (atype === 'valueEquals') {
      await pollAssert(timeoutMs, async (tickTo) => {
        const actual = String(await needLocator().inputValue({ timeout: tickTo }));
        if (actual === renderedExpected) return { ok: true };
        return { ok: false, message: `输入值不匹配：期望 "${renderedExpected}"，实际为 "${actual.slice(0, 200)}"` };
      });
    } else if (atype === 'attrEquals') {
      const attrName = String(step.attrName || 'href').trim() || 'href';
      await pollAssert(timeoutMs, async (tickTo) => {
        const actual = String((await needLocator().getAttribute(attrName, { timeout: tickTo })) || '');
        if (actual === renderedExpected) return { ok: true };
        return { ok: false, message: `属性 ${attrName} 不匹配：期望 "${renderedExpected}"，实际为 "${actual.slice(0, 200)}"` };
      });
    } else if (atype === 'countEquals') {
      const exp = Number(renderedExpected);
      await pollAssert(timeoutMs, async () => {
        const actual = await buildLocator(page, locatorSpec, variables).count();
        if (actual === exp) return { ok: true };
        return { ok: false, message: `元素数量不匹配：期望 ${exp}，实际 ${actual}` };
      });
    } else {
      throw new Error(`不支持的断言类型：${atype}`);
    }
  } else {
    throw new Error(`不支持的步骤动作：${action}`);
  }

  // Brief settle for SPA route transitions / Ant Design modals / dropdowns.
  if (['goto', 'click', 'dblclick', 'press', 'select', 'check', 'uncheck'].includes(action)) {
    try { await page.waitForLoadState('domcontentloaded', { timeout: 2500 }); } catch {}
    await page.waitForTimeout(350);
  }

  return { message, extracted };
}

function findInstalledChromiumBinaries() {
  const candidates = [];
  const roots = [];
  if (process.env.PLAYWRIGHT_BROWSERS_PATH && process.env.PLAYWRIGHT_BROWSERS_PATH !== '0') {
    roots.push(process.env.PLAYWRIGHT_BROWSERS_PATH);
  }
  const home = os.homedir();
  if (process.platform === 'win32') {
    if (process.env.LOCALAPPDATA) roots.push(path.join(process.env.LOCALAPPDATA, 'ms-playwright'));
    if (home) roots.push(path.join(home, 'AppData', 'Local', 'ms-playwright'));
  } else if (process.platform === 'darwin') {
    if (home) roots.push(path.join(home, 'Library', 'Caches', 'ms-playwright'));
  } else {
    if (home) roots.push(path.join(home, '.cache', 'ms-playwright'));
  }

  for (const root of roots) {
    if (!root || !fs.existsSync(root)) continue;
    let entries = [];
    try { entries = fs.readdirSync(root); } catch { continue; }
    // Prefer full chromium-* (works in both headed & headless), newest revision first.
    const dirs = entries
      .filter((d) => /^chromium-\d+$/.test(d) || (headless && /^chromium_headless_shell-\d+$/.test(d)))
      .sort((a, b) => {
        const aFull = a.startsWith('chromium-') ? 1 : 0;
        const bFull = b.startsWith('chromium-') ? 1 : 0;
        if (aFull !== bFull) return bFull - aFull;
        return Number(b.split('-').pop() || 0) - Number(a.split('-').pop() || 0);
      });
    for (const d of dirs) {
      const sub = path.join(root, d);
      const relPaths = process.platform === 'win32'
        ? ['chrome-win/chrome.exe', 'chrome-win64/chrome.exe', 'chrome-headless-shell-win64/chrome-headless-shell.exe']
        : process.platform === 'darwin'
          ? ['chrome-mac/Chromium.app/Contents/MacOS/Chromium', 'chrome-mac-arm64/Chromium.app/Contents/MacOS/Chromium']
          : ['chrome-linux/chrome', 'chrome-linux64/chrome', 'chrome-headless-shell-linux64/chrome-headless-shell'];
      for (const rel of relPaths) {
        const full = path.join(sub, rel);
        if (fs.existsSync(full)) candidates.push(full);
      }
    }
  }
  return candidates;
}

async function launchBrowser(pw) {
  // 有头模式先做图形环境自检（与基座引擎 _launch_chromium 同一口径，WHTEST-965）：无图形
  // 显示时 Chromium 只会抛含糊的启动错误，这里先给出可读原因再失败。
  if (!headless && process.platform === 'linux' && !process.env.DISPLAY && !process.env.WAYLAND_DISPLAY) {
    throw new Error(
      '当前运行环境没有图形显示（DISPLAY / WAYLAND_DISPLAY 均未设置），无法以有头模式启动浏览器；'
      + '请改用无头模式（headless）打开探索会话，或选择带图形显示环境的执行节点。'
    );
  }
  const baseArgs = ['--disable-dev-shm-usage', '--disable-gpu', '--disable-quic'];
  const opts = { headless, args: baseArgs };
  let lastErr = null;
  // 1. Default Playwright bundled Chromium
  try {
    return await pw.chromium.launch(opts);
  } catch (err) {
    lastErr = err;
  }
  // 2. Browser executable reported by node env.probe
  if (browserExe && fs.existsSync(browserExe)) {
    try {
      return await pw.chromium.launch({ ...opts, executablePath: browserExe });
    } catch (err) {
      lastErr = err;
    }
  }
  // 3. Other installed Playwright Chromium revisions in ms-playwright cache
  for (const exe of findInstalledChromiumBinaries()) {
    try {
      return await pw.chromium.launch({ ...opts, executablePath: exe });
    } catch (err) {
      lastErr = err;
    }
  }
  // 4. System Chrome / Edge channel fallback
  for (const channel of ['chrome', 'msedge']) {
    try {
      return await pw.chromium.launch({ ...opts, channel });
    } catch (err) {
      lastErr = err;
    }
  }
  throw lastErr || new Error('节点上未找到可用的 Chromium / Chrome / Edge 浏览器。');
}

async function main() {
  const readyPath = path.join(sessionDir, 'ready.json');
  let browser = null;
  let context = null;
  let activePage = null;

  // 捕获本次探索会话触发的 XHR / Fetch / JSON API 响应（自动过滤静态资源并脱敏敏感键），
  // 供全量测试 SOP 沉淀真实接口清单并直接导入接口测试插件。
  const STATIC_EXT_RE = /\.(?:js|mjs|css|map|png|jpe?g|gif|webp|svg|ico|woff2?|ttf|eot|mp4|mp3|pdf)(?:$|\?)/i;
  const SENSITIVE_KEY_RE = /(?:password|passwd|pwd|secret|token|apikey|api_key|credential|private_?key|authorization|cookie)/i;
  const pendingNetwork = [];
  const pendingNetReads = new Set();

  function redactValue(obj, depth = 0) {
    if (depth > 5 || obj === null || obj === undefined) return obj;
    if (Array.isArray(obj)) return obj.slice(0, 20).map((item) => redactValue(item, depth + 1));
    if (typeof obj === 'object') {
      const out = {};
      let count = 0;
      for (const [k, v] of Object.entries(obj)) {
        if (count >= 50) break;
        count += 1;
        out[k] = SENSITIVE_KEY_RE.test(k) ? '***' : redactValue(v, depth + 1);
      }
      return out;
    }
    if (typeof obj === 'string' && obj.length > 300) return obj.slice(0, 300) + '…';
    return obj;
  }

  function previewBody(rawText, contentType) {
    const text = String(rawText || '').trim();
    if (!text) return '';
    if (contentType.includes('json') || text.startsWith('{') || text.startsWith('[')) {
      try {
        const parsed = JSON.parse(text);
        const safe = JSON.stringify(redactValue(parsed));
        return safe.length > 2500 ? safe.slice(0, 2500) + '…' : safe;
      } catch {}
    }
    const compact = text.replace(/\s+/g, ' ');
    return compact.length > 1000 ? compact.slice(0, 1000) + '…' : compact;
  }

  async function flushNetwork() {
    if (pendingNetReads.size > 0) {
      await Promise.race([
        Promise.allSettled([...pendingNetReads]),
        new Promise((resolve) => setTimeout(resolve, 150)),
      ]);
    }
    return pendingNetwork.splice(0, pendingNetwork.length);
  }

  try {
    const pw = loadPlaywright();
    browser = await launchBrowser(pw);
    const ctxOpts = { viewport: { width: 1440, height: 900 }, ignoreHTTPSErrors: true };
    if (storageStatePath && fs.existsSync(storageStatePath)) {
      ctxOpts.storageState = storageStatePath;
    }
    context = await browser.newContext(ctxOpts);
    // 出网白名单在网络层强制（与托管 runner 一致）：route 拦截浏览器发出的每一个请求
    // （document / xhr / fetch / 子资源 / 重定向每一跳），语义与 isHostAllowed 完全一致。
    await context.route('**/*', async (route) => {
      if (!isHostAllowed(route.request().url()).ok) {
        await route.abort('blockedbyclient');
        return;
      }
      await route.continue();
    });
    // WebSocket 握手不走普通请求路由：playwright>=1.48 的 routeWebSocket 可用时同样按
    // 白名单 fail-closed（处理器不调 connectToServer 即阻断）；旧版 Playwright 降级为仅
    // HTTP 出网管控（与托管 runner 的 WS 管控口径分层一致）。
    if (typeof context.routeWebSocket === 'function') {
      await context.routeWebSocket('**/*', (ws) => {
        let wsHost = '';
        try { wsHost = normalizeHost(new URL(ws.url()).hostname); } catch {}
        if (!wsHost || METADATA_HOSTS.has(wsHost) || !isHostAllowed(ws.url()).ok) return;
        ws.connectToServer();
      });
    }
    activePage = await context.newPage();

    context.on('response', (response) => {
      try {
        const req = response.request();
        const urlStr = String(req.url() || '');
        if (!urlStr.startsWith('http://') && !urlStr.startsWith('https://')) return;
        const rtype = String(req.resourceType ? req.resourceType() : '').toLowerCase();
        const resHeaders = response.headers ? response.headers() : {};
        const resCt = String(resHeaders['content-type'] || '').toLowerCase();
        let parsedUrl;
        try { parsedUrl = new URL(urlStr); } catch { return; }
        const isApiLike =
          rtype === 'xhr' ||
          rtype === 'fetch' ||
          (resCt.includes('application/json') && !STATIC_EXT_RE.test(parsedUrl.pathname));
        if (!isApiLike || STATIC_EXT_RE.test(parsedUrl.pathname)) return;
        if (pendingNetwork.length >= 500) return;

        const method = String(req.method ? req.method() : 'GET').toUpperCase();
        const status = Number(response.status ? response.status() : 0);
        const reqHeaders = req.headers ? req.headers() : {};
        const reqCt = String(reqHeaders['content-type'] || '').toLowerCase();
        const NOISY_HEADERS = new Set([
          'accept', 'accept-encoding', 'accept-language', 'cache-control', 'connection',
          'content-length', 'content-type', 'host', 'origin', 'pragma', 'referer', 'user-agent',
        ]);
        const reqHeaderNames = Object.keys(reqHeaders)
          .filter((h) => {
            const lh = String(h || '').toLowerCase();
            return lh && !NOISY_HEADERS.has(lh) && !lh.startsWith('sec-');
          })
          .slice(0, 15);
        const query = [];
        for (const [k, v] of parsedUrl.searchParams.entries()) {
          if (query.length >= 30) break;
          query.push({ key: k, value: SENSITIVE_KEY_RE.test(k) ? '***' : String(v || '').slice(0, 200) });
        }
        let reqBodyPreview = '';
        try {
          reqBodyPreview = previewBody(req.postData ? req.postData() : '', reqCt);
        } catch {}

        const entry = {
          method,
          path: parsedUrl.pathname || '/',
          query,
          status,
          requestContentType: reqCt.split(';')[0].trim(),
          requestHeaderNames: reqHeaderNames,
          requestBodyPreview: reqBodyPreview,
          responseContentType: resCt.split(';')[0].trim(),
          responseBodyPreview: '',
        };
        pendingNetwork.push(entry);

        const skipBody =
          status === 204 ||
          status === 304 ||
          (status >= 300 && status < 400) ||
          resCt.startsWith('image/') ||
          resCt.startsWith('audio/') ||
          resCt.startsWith('video/') ||
          resCt.startsWith('font/') ||
          resCt.includes('octet-stream') ||
          resCt.includes('event-stream');
        if (!skipBody && typeof response.text === 'function') {
          const readPromise = Promise.race([
            response.text().then((txt) => {
              entry.responseBodyPreview = previewBody(txt, resCt);
            }),
            new Promise((resolve) => setTimeout(resolve, 300)),
          ]).catch(() => {});
          pendingNetReads.add(readPromise);
          readPromise.finally(() => pendingNetReads.delete(readPromise));
        }
      } catch {}
    });

    context.on('page', (newPage) => {
      activePage = newPage;
      newPage.on('close', () => {
        const remaining = context.pages().filter((p) => !p.isClosed());
        if (remaining.length) activePage = remaining[remaining.length - 1];
      });
    });

    await activePage.goto(startUrl, { waitUntil: 'domcontentloaded', timeout: 30_000 });
    // Wait briefly for SPA hydration (React/Vue login forms, etc.) before initial scrape.
    try {
      await activePage
        .locator('button, input:not([type="hidden"]), a[href], [role="button"], textarea, select')
        .first()
        .waitFor({ state: 'visible', timeout: 4000 });
    } catch {}
    await activePage.waitForTimeout(300);
    if (String(activePage.url() || '').startsWith('chrome-error:')) {
      throw new Error(`起始页面导航失败，落在错误页：${activePage.url()}`);
    }
    const snap = await inspectLivePage(activePage, Boolean(config.captureScreenshot));
    const openNetwork = await flushNetwork();
    atomicWriteJson(readyPath, { ok: true, networkRequests: openNetwork, ...snap });
  } catch (err) {
    atomicWriteJson(readyPath, { ok: false, error: String(err?.message || err) });
    if (browser) { try { await browser.close(); } catch {} }
    process.exit(1);
  }

  const closeCmdPath = path.join(sessionDir, 'cmd-close.json');
  const closeResPath = path.join(sessionDir, 'res-close.json');
  const handled = new Set();

  while (true) {
    if (Date.now() - startedAt > maxLifetimeMs) {
      if (storageStatePath && context) {
        try { await context.storageState({ path: storageStatePath }); } catch {}
      }
      break;
    }

    if (fs.existsSync(closeCmdPath)) {
      let saveState = false;
      try {
        const payload = JSON.parse(fs.readFileSync(closeCmdPath, 'utf8'));
        saveState = Boolean(payload.saveState);
      } catch {}
      if (saveState && storageStatePath && context) {
        try { await context.storageState({ path: storageStatePath }); } catch {}
      }
      try { fs.unlinkSync(closeCmdPath); } catch {}
      atomicWriteJson(closeResPath, { ok: true, url: activePage && !activePage.isClosed() ? activePage.url() : '' });
      break;
    }

    let entries = [];
    try {
      entries = fs.readdirSync(sessionDir).filter((f) => /^cmd-\d+\.json$/.test(f) && !handled.has(f));
      entries.sort((a, b) => Number(a.slice(4, -5)) - Number(b.slice(4, -5)));
    } catch {}

    for (const fname of entries) {
      handled.add(fname);
      const seqStr = fname.slice(4, -5);
      const cmdPath = path.join(sessionDir, fname);
      const resPath = path.join(sessionDir, `res-${seqStr}.json`);
      let req;
      try {
        req = JSON.parse(fs.readFileSync(cmdPath, 'utf8'));
      } catch (readErr) {
        atomicWriteJson(resPath, { ok: false, error: `命令解析失败：${readErr?.message || readErr}` });
        continue;
      }
      try { fs.unlinkSync(cmdPath); } catch {}

      if (!activePage || activePage.isClosed()) {
        const pages = context.pages().filter((p) => !p.isClosed());
        activePage = pages.length ? pages[pages.length - 1] : await context.newPage();
      }

      const t0 = Date.now();
      let ok = true;
      let error = '';
      let message = '';
      let extracted = null;
      let scanResult = null;
      let batchResults = null;
      let stoppedAtIndex = null;
      const reqAction = String(req.step?.action || '');

      if (reqAction === 'export_auth') {
        const dest = String(req.step?.targetPath || storageStatePath || '').trim();
        try {
          if (!dest || !context) throw new Error('浏览器上下文或目标路径不可用');
          fs.mkdirSync(path.dirname(dest), { recursive: true });
          await context.storageState({ path: dest });
          message = '已导出当前浏览器登录态。';
        } catch (expErr) {
          ok = false;
          error = String(expErr?.message || expErr).slice(0, 400);
        }
        atomicWriteJson(resPath, { ok, error, message, durationMs: Date.now() - t0 });
        continue;
      }

      if (Array.isArray(req.steps) && req.steps.length > 0) {
        batchResults = [];
        const liveVars = { ...(req.variables || {}) };
        for (let i = 0; i < req.steps.length; i += 1) {
          const sub = req.steps[i] || {};
          const subAction = String(sub.action || '').trim();
          try {
            const out = await executeOneStep(activePage, sub, liveVars);
            if (out.extracted && out.extracted.name) {
              liveVars[out.extracted.name] = String(out.extracted.value ?? '');
            }
            batchResults.push({
              index: i,
              ok: true,
              action: subAction,
              message: out.message || '',
              extracted: out.extracted || null,
            });
          } catch (subErr) {
            const subMsg = String(subErr?.message || subErr).slice(0, 600);
            batchResults.push({
              index: i,
              ok: false,
              action: subAction,
              error: subMsg,
            });
            ok = false;
            error = `批量步骤第 ${i + 1} 步（${subAction}）失败：${subMsg}`;
            stoppedAtIndex = i;
            break;
          }
        }
        if (ok) {
          message = `批量执行完成：共 ${batchResults.length} 步全部通过。`;
        }
      } else {
        try {
          const out = await executeOneStep(activePage, req.step || {}, req.variables || {});
          message = out.message || '';
          extracted = out.extracted || null;
          scanResult = out.scanResult || null;
        } catch (stepErr) {
          ok = false;
          error = String(stepErr?.message || stepErr).slice(0, 600);
        }
      }
      const wantShot = Boolean(req.captureScreenshot) || (reqAction === 'screenshot') || (!ok && Boolean(req.screenshotOnFail));
      const snap = reqAction === 'scan_apis'
        ? { url: activePage.url() || '', title: '', alerts: [], pageText: '', elements: [] }
        : await inspectLivePage(activePage, wantShot);
      const stepNetwork = await flushNetwork();
      atomicWriteJson(resPath, {
        ok,
        error,
        message,
        extracted,
        scanResult,
        batchResults,
        stoppedAtIndex,
        durationMs: Date.now() - t0,
        networkRequests: stepNetwork,
        ...snap,
      });
    }

    await new Promise((r) => setTimeout(r, 50));
  }

  if (browser) {
    try { await browser.close(); } catch {}
  }
}

main().catch((err) => {
  console.error(String(err?.stack || err));
  process.exit(1);
});
""".lstrip()


# ---------------------------------------------------------------------------
# Helpers: path join, URL validation, secret redaction, env variables
# ---------------------------------------------------------------------------

def _join_node_path(cwd: str, *parts: str) -> str:
    sep = "\\" if "\\" in cwd else "/"
    return sep.join((cwd.rstrip("\\/"), *parts))


def _safe_upload_filename(name: Any) -> str:
    """Basename-only node-local name for an uploaded file (no path separators / control chars)."""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch if (ch.isprintable() and ch not in '<>:"|?*') else "_" for ch in base).strip(" ._")
    return (cleaned or "file")[:120]


def _is_sensitive_name(key: str) -> bool:
    return bool(_SENSITIVE_KEY_RE.search(str(key or "")))


def _extract_env_vars_and_secrets(environment: dict[str, Any] | None) -> tuple[dict[str, str], set[str]]:
    values: dict[str, str] = {}
    secrets: set[str] = set()
    if not isinstance(environment, dict):
        return values, secrets
    for item in environment.get("variables") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        val = str(item.get("value") or "")
        values[key] = val
        if (item.get("secret") or _is_sensitive_name(key)) and val:
            secrets.add(val)
    # 测试账号密码同样进清扫集（有意明文给模型，但模型复述时不落对话快照 / 执行记录，WHTEST-1884）。
    for account in environment.get("testAccounts") or []:
        if not isinstance(account, dict):
            continue
        pwd = str(account.get("password") or "")
        if pwd:
            secrets.add(pwd)
    return values, secrets


def _sweep_secrets(text: str, secrets: set[str]) -> str:
    if not text or not secrets:
        return text
    out = text
    for sec in sorted(secrets, key=len, reverse=True):
        if len(sec) >= 3 and sec in out:
            out = out.replace(sec, "***")
    return out


def _sweep_obj(obj: Any, secrets: set[str]) -> Any:
    if not secrets:
        return obj
    if isinstance(obj, str):
        return _sweep_secrets(obj, secrets)
    if isinstance(obj, list):
        return [_sweep_obj(x, secrets) for x in obj]
    if isinstance(obj, dict):
        return {k: _sweep_obj(v, secrets) for k, v in obj.items()}
    return obj


def _validate_browser_url(
    raw_url: str,
    *,
    base_url: str,
    allowed_targets: tuple[str, ...] = (),
) -> str:
    candidate = str(raw_url or "").strip()
    if not candidate:
        candidate = base_url
    if not candidate:
        raise DomainActionError("invalid_url", "缺少有效的目标 URL（请先选择项目环境或提供 http/https 地址）。")
    if any(ch.isspace() or ord(ch) < 0x20 or ch == "\x7f" for ch in candidate):
        raise DomainActionError("invalid_url", "目标 URL 包含非法空白或控制字符。")
    if not candidate.lower().startswith(("http://", "https://")):
        if not base_url:
            raise DomainActionError("invalid_url", "相对路径需要项目环境提供基础地址（baseUrl）。")
        candidate = urljoin(base_url.rstrip("/") + "/", candidate.lstrip("/"))
    parts = urlsplit(candidate)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise DomainActionError("invalid_url", f"仅支持 http/https 绝对地址：{candidate[:120]}")
    host = (parts.hostname or "").strip().lower()
    if not host or host in _METADATA_HOSTS:
        raise DomainActionError("target_blocked", f"目标主机禁止访问：{host or candidate[:80]}")
    if allowed_targets:
        base_host = (urlsplit(base_url).hostname or "").strip().lower() if base_url else ""
        allowed_entries = [t.strip().lower() for t in allowed_targets if str(t or "").strip()]
        if base_host:
            allowed_entries.append(base_host)
        matched = False
        host_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        try:
            host_ip = ipaddress.ip_address(host)
        except ValueError:
            host_ip = None
        for entry in allowed_entries:
            if entry == host:
                matched = True
                break
            if entry.startswith("*.") and host.endswith(entry[1:]) and len(host) > len(entry[1:]):
                matched = True
                break
            if host_ip is not None:
                try:
                    if host_ip in ipaddress.ip_network(entry, strict=False):
                        matched = True
                        break
                except ValueError:
                    pass
        if not matched:
            raise DomainActionError(
                "target_not_allowed",
                f"目标主机 `{host}` 不在当前项目允许出网名单或环境域名范围内，已拒绝访问。",
            )
    return candidate


# 出网白名单下发口径与托管 runner（基座 _run_allow_hosts）同源：只带主机名 / IP 字面量
# （CIDR 无法在逐 URL 主机判定里表达，与 runner 一样丢弃；被测系统自身地址由驱动侧并入
# baseUrl / startUrl 兜底），fail-closed 不放大。
_ALLOW_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ALLOW_HOST_MAX = 32


def _normalize_allow_hosts(allowed_targets: tuple[str, ...]) -> tuple[str, ...]:
    """Normalize the project outbound allowlist into driver-safe allowHosts entries."""
    hosts: list[str] = []
    for raw in allowed_targets or ():
        token = str(raw or "").strip().lower().rstrip(".")
        if token and len(token) <= 253 and _ALLOW_HOST_RE.fullmatch(token):
            hosts.append(token)
    return tuple(dict.fromkeys(hosts[:_ALLOW_HOST_MAX]))


def _probe_runtime_paths(probe_result: dict[str, Any] | None) -> tuple[str, str, str]:
    """Extract (node_exe, playwright_hint, browser_exe) from `env.probe` output."""
    node_exe = "node"
    playwright_hint = ""
    browser_exe = ""
    if not isinstance(probe_result, dict):
        return node_exe, playwright_hint, browser_exe
    for comp in probe_result.get("components") or []:
        if not isinstance(comp, dict):
            continue
        name = str(comp.get("name") or "").strip().lower()
        status = str(comp.get("status") or "").strip().lower()
        cpath = str(comp.get("path") or "").strip()
        if name == "nodejs" and status == "ok" and cpath:
            node_exe = cpath
        elif name == "playwright" and cpath:
            playwright_hint = cpath
    for br in probe_result.get("browsers") or []:
        if not isinstance(br, dict):
            continue
        bpath = str(br.get("path") or "").strip()
        kind = str(br.get("kind") or "").strip().lower()
        if bpath:
            if "playwright" in kind or not browser_exe:
                browser_exe = bpath
            if "playwright" in kind:
                break
    return node_exe, playwright_hint, browser_exe


def _decode_b64_text(raw_b64: Any, *, max_chars: int = 800) -> str:
    if not isinstance(raw_b64, str) or not raw_b64:
        return ""
    try:
        text = base64.b64decode(raw_b64).decode("utf-8", errors="replace").strip()
    except Exception:  # noqa: BLE001
        return ""
    return clean_text(text, max_len=max_chars)


# ---------------------------------------------------------------------------
# Session state & Manager
# ---------------------------------------------------------------------------

@dataclass
class BrowserExploreSession:
    session_id: str
    tenant_id: str
    project_id: str
    user_id: str
    node_id: str
    node_name: str
    os_name: str
    environment_id: str
    base_url: str
    headless: bool
    workdir: str
    session_dir: str
    node_exe: str
    playwright_hint: str
    browser_exe: str
    allowed_targets: tuple[str, ...]
    variables: dict[str, str]
    secrets: set[str]
    exec_id: str
    daemon_task: asyncio.Task[Any]
    daemon_started_at: float
    current_url: str = ""
    last_title: str = ""
    last_elements: list[dict[str, Any]] = field(default_factory=list)
    recorded_steps: list[dict[str, Any]] = field(default_factory=list)
    captured_apis: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    seq: int = 0
    last_active_at: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    closed: bool = False
    casegen_run_key: str = ""
    allow_hosts: tuple[str, ...] = field(default_factory=tuple)


class NodeBrowserSessionManager:
    """Manages active step-by-step Playwright exploration sessions across execution nodes.

    ``max_concurrent`` / ``max_per_user`` 可按用途分池（默认保持探索会话的历史口径）：
    探索用平台默认实例；用例智能体执行用独立实例并放宽上限，避免执行批次与交互探索
    互相驱逐活动会话致用例中途失败（WHTEST-1881）。
    """

    def __init__(
        self,
        *,
        max_concurrent: int = MAX_CONCURRENT_SESSIONS,
        max_per_user: int = MAX_SESSIONS_PER_USER,
        idle_ttl_seconds: float = SESSION_IDLE_TTL_SECONDS,
    ) -> None:
        self._max_concurrent = max(1, int(max_concurrent))
        self._max_per_user = max(1, int(max_per_user))
        # 闲置回收按池用途可调：执行池放宽（模型思考可能远超 4 分钟，回收会杀掉运行中
        # 会话，WHTEST-1886）；≤0 视为不按闲置回收（关闭时仍显式回收）。
        self._idle_ttl_seconds = float(idle_ttl_seconds)
        self._sessions: dict[str, BrowserExploreSession] = {}
        self._registry_lock = asyncio.Lock()

    async def _call_node(
        self,
        node_gateway: Any,
        *,
        node_id: str,
        method: str,
        params: dict[str, Any],
        tenant_id: str,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        res = await node_gateway.call_node(
            node_id,
            method,
            params,
            tenant_id=tenant_id,
            timeout=timeout,
        )
        return res if isinstance(res, dict) else {}

    async def _write_node_file(
        self,
        node_gateway: Any,
        *,
        node_id: str,
        tenant_id: str,
        file_path: str,
        content_bytes: bytes,
        mode: str = "0600",
    ) -> None:
        await self._call_node(
            node_gateway,
            node_id=node_id,
            method="fs.write",
            params={
                "path": file_path,
                "contentB64": base64.b64encode(content_bytes).decode("ascii"),
                "mode": mode,
            },
            tenant_id=tenant_id,
            timeout=20.0,
        )

    async def _read_node_json_if_exists(
        self,
        node_gateway: Any,
        *,
        node_id: str,
        tenant_id: str,
        file_path: str,
    ) -> dict[str, Any] | None:
        try:
            res = await self._call_node(
                node_gateway,
                node_id=node_id,
                method="fs.read",
                params={"path": file_path},
                tenant_id=tenant_id,
                timeout=15.0,
            )
        except Exception:  # noqa: BLE001 — missing file during polling raises ServiceError/node error
            return None
        b64 = res.get("contentB64")
        if not isinstance(b64, str) or not b64:
            return None
        try:
            parsed = json.loads(base64.b64decode(b64).decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            return None
        return parsed if isinstance(parsed, dict) else None

    async def _delete_node_path_best_effort(
        self,
        node_gateway: Any,
        *,
        node_id: str,
        tenant_id: str,
        target_path: str,
    ) -> None:
        try:
            await self._call_node(
                node_gateway,
                node_id=node_id,
                method="fs.delete",
                params={"path": target_path},
                tenant_id=tenant_id,
                timeout=15.0,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _reap_idle_sessions(self, node_gateway: Any) -> None:
        now = time.monotonic()
        stale: list[BrowserExploreSession] = []
        async with self._registry_lock:
            for sid, sess in list(self._sessions.items()):
                idle_expired = (
                    (now - sess.last_active_at) > self._idle_ttl_seconds
                    if self._idle_ttl_seconds > 0
                    else False
                )
                if sess.closed or idle_expired:
                    stale.append(self._sessions.pop(sid))
        for sess in stale:
            await self._shutdown_session_process(node_gateway, sess, delete_dir=True)

    async def _launch_daemon_and_wait_ready(
        self,
        node_gateway: Any,
        *,
        node_id: str,
        tenant_id: str,
        workdir: str,
        session_dir: str,
        session_id: str,
        exec_id: str,
        node_exe: str,
        playwright_hint: str,
        browser_exe: str,
        start_url: str,
        base_url: str,
        headless: bool,
        storage_state_path: str,
        capture_screenshot: bool,
        allow_hosts: tuple[str, ...] = (),
    ) -> tuple[asyncio.Task[Any], dict[str, Any]]:
        driver_path = _join_node_path(session_dir, "driver.mjs")
        config_path = _join_node_path(session_dir, "config.json")
        ready_path = _join_node_path(session_dir, "ready.json")

        await self._delete_node_path_best_effort(
            node_gateway, node_id=node_id, tenant_id=tenant_id, target_path=ready_path
        )
        await self._write_node_file(
            node_gateway,
            node_id=node_id,
            tenant_id=tenant_id,
            file_path=driver_path,
            content_bytes=NODE_DRIVER_MJS.encode("utf-8"),
        )
        config_payload = {
            "sessionDir": session_dir,
            "startUrl": start_url,
            "baseUrl": base_url,
            "headless": headless,
            "playwrightHint": playwright_hint,
            "browserExe": browser_exe,
            "storageStatePath": storage_state_path,
            "captureScreenshot": capture_screenshot,
            "maxLifetimeMs": DAEMON_EXEC_TIMEOUT_MS - 12_000,
            # 出网白名单（WHTEST-826 同源口径）：与托管 runner 一致按项目策略下发主机名 /
            # IP 字面量；驱动在网络层逐请求强制（空表兜底 = 仅 baseUrl / startUrl 自身）。
            "allowHosts": list(allow_hosts),
        }
        await self._write_node_file(
            node_gateway,
            node_id=node_id,
            tenant_id=tenant_id,
            file_path=config_path,
            content_bytes=json.dumps(config_payload, ensure_ascii=False).encode("utf-8"),
        )

        daemon_task = asyncio.create_task(
            self._call_node(
                node_gateway,
                node_id=node_id,
                method="exec.run",
                params={
                    "execId": exec_id,
                    "command": [node_exe, driver_path, config_path],
                    "cwd": workdir,
                    "timeoutMs": DAEMON_EXEC_TIMEOUT_MS,
                },
                tenant_id=tenant_id,
                timeout=DAEMON_EXEC_TIMEOUT_MS / 1000.0 + 20.0,
            ),
            name=f"ui-explore-{session_id}",
        )

        deadline = time.monotonic() + READY_WAIT_SECONDS
        while time.monotonic() < deadline:
            ready = await self._read_node_json_if_exists(
                node_gateway, node_id=node_id, tenant_id=tenant_id, file_path=ready_path
            )
            if ready is not None:
                await self._delete_node_path_best_effort(
                    node_gateway, node_id=node_id, tenant_id=tenant_id, target_path=ready_path
                )
                if ready.get("ok") is True:
                    return daemon_task, ready
                err_msg = clean_text(ready.get("error") or "节点浏览器启动失败。", max_len=600)
                await self._kill_exec_best_effort(node_gateway, node_id=node_id, tenant_id=tenant_id, exec_id=exec_id)
                raise DomainActionError("browser_launch_failed", err_msg)

            if daemon_task.done():
                detail = await self._format_daemon_exit_error(daemon_task)
                raise DomainActionError("browser_launch_failed", detail)

            await asyncio.sleep(POLL_INTERVAL_SECONDS)

        await self._kill_exec_best_effort(node_gateway, node_id=node_id, tenant_id=tenant_id, exec_id=exec_id)
        daemon_task.cancel()
        raise DomainActionError(
            "browser_launch_timeout",
            f"等待节点浏览器启动超过 {int(READY_WAIT_SECONDS)} 秒，请检查节点 Playwright/Chromium 环境。",
        )

    async def _format_daemon_exit_error(self, daemon_task: asyncio.Task[Any]) -> str:
        try:
            res = daemon_task.result()
        except Exception as exc:  # noqa: BLE001
            return clean_text(f"节点浏览器进程异常退出：{exc}", max_len=600)
        if isinstance(res, dict):
            stderr = _decode_b64_text(res.get("stderrB64"), max_chars=500)
            stdout = _decode_b64_text(res.get("stdoutB64"), max_chars=300)
            code = res.get("exitCode")
            hint = stderr or stdout or f"exitCode={code}"
            return clean_text(f"节点浏览器进程提前退出（{hint}）", max_len=600)
        return "节点浏览器进程已提前退出。"

    async def _kill_exec_best_effort(
        self, node_gateway: Any, *, node_id: str, tenant_id: str, exec_id: str
    ) -> None:
        try:
            await self._call_node(
                node_gateway,
                node_id=node_id,
                method="exec.kill",
                params={"execId": exec_id},
                tenant_id=tenant_id,
                timeout=10.0,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _shutdown_session_process(
        self,
        node_gateway: Any,
        session: BrowserExploreSession,
        *,
        save_state: bool = False,
        delete_dir: bool = True,
    ) -> None:
        session.closed = not save_state
        if not session.daemon_task.done():
            close_cmd = _join_node_path(session.session_dir, "cmd-close.json")
            try:
                await self._write_node_file(
                    node_gateway,
                    node_id=session.node_id,
                    tenant_id=session.tenant_id,
                    file_path=close_cmd,
                    content_bytes=json.dumps({"saveState": save_state}).encode("utf-8"),
                )
            except Exception:  # noqa: BLE001
                pass
            try:
                await asyncio.wait_for(asyncio.shield(session.daemon_task), timeout=CLOSE_GRACE_SECONDS)
            except Exception:  # noqa: BLE001
                await self._kill_exec_best_effort(
                    node_gateway,
                    node_id=session.node_id,
                    tenant_id=session.tenant_id,
                    exec_id=session.exec_id,
                )
                session.daemon_task.cancel()
        if delete_dir:
            await self._delete_node_path_best_effort(
                node_gateway,
                node_id=session.node_id,
                tenant_id=session.tenant_id,
                target_path=session.session_dir,
            )

    async def _export_auth_state_to_path(
        self,
        node_gateway: Any,
        source: BrowserExploreSession,
        target_path: str,
    ) -> None:
        """在节点本地把 source 会话的登录态（cookies/localStorage）导出到 target_path（不经 LLM/日志）。"""
        async with source.lock:
            if source.closed:
                raise DomainActionError("explore_session_closed", "来源探索会话已关闭，无法复用登录态。")
            await self._rotate_daemon_if_needed(node_gateway, source)
            source.seq += 1
            seq = source.seq
            cmd_path = _join_node_path(source.session_dir, f"cmd-{seq}.json")
            res_path = _join_node_path(source.session_dir, f"res-{seq}.json")
            await self._write_node_file(
                node_gateway,
                node_id=source.node_id,
                tenant_id=source.tenant_id,
                file_path=cmd_path,
                content_bytes=json.dumps(
                    {"seq": seq, "step": {"action": "export_auth", "targetPath": target_path}},
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
            deadline = time.monotonic() + 15.0
            raw_res: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                raw_res = await self._read_node_json_if_exists(
                    node_gateway,
                    node_id=source.node_id,
                    tenant_id=source.tenant_id,
                    file_path=res_path,
                )
                if raw_res is not None:
                    await self._delete_node_path_best_effort(
                        node_gateway, node_id=source.node_id, tenant_id=source.tenant_id, target_path=res_path
                    )
                    break
                if source.daemon_task.done():
                    detail = await self._format_daemon_exit_error(source.daemon_task)
                    raise DomainActionError("browser_session_crashed", detail)
                await asyncio.sleep(POLL_INTERVAL_SECONDS)
            if raw_res is None or raw_res.get("ok") is not True:
                err = (raw_res or {}).get("error") or "导出登录态超时"
                raise DomainActionError("auth_reuse_failed", f"从源会话复用登录态失败：{err}")

    async def open_session(
        self,
        *,
        node_gateway: Any,
        tenant_id: str,
        project_id: str,
        user_id: str,
        node_id: str,
        node_name: str,
        os_name: str,
        environment: dict[str, Any] | None,
        start_url: str = "",
        headless: bool = True,
        capture_screenshot: bool = False,
        allowed_targets: tuple[str, ...] = (),
        casegen_run_key: str = "",
        reuse_auth_from_session_id: str | None = None,
    ) -> tuple[BrowserExploreSession, dict[str, Any]]:
        await self._reap_idle_sessions(node_gateway)

        source_session: BrowserExploreSession | None = None
        clean_reuse_id = str(reuse_auth_from_session_id or "").strip()
        if clean_reuse_id:
            source_session = await self.get_owned_session(
                clean_reuse_id,
                tenant_id=tenant_id,
                project_id=project_id,
                user_id=user_id,
            )
            if source_session.node_id != node_id:
                raise DomainActionError(
                    "auth_reuse_node_mismatch",
                    f"无法跨执行节点复用登录态：源会话在节点 {source_session.node_id}，当前节点为 {node_id}。",
                )

        # 先校验后启动（fail-closed）：上限判定与逐出在这一步只做「计划」，不改注册表；
        # 全部校验（上限 / URL / 环境）通过后才真正摘除并关闭被逐出会话、再启动新浏览器。
        # 任何一步拒绝都不落浏览器进程：被逐出会话始终留在注册表内、关闭通道完好，
        # 绝不产生「注册表外无人能关」的孤儿浏览器；上限判定把待逐出会话计入腾出额度，
        # 拒绝边界与旧口径一致。
        evict_list: list[BrowserExploreSession] = []
        async with self._registry_lock:
            user_sessions = sorted(
                (s for s in self._sessions.values() if s.tenant_id == tenant_id and s.user_id == user_id),
                key=lambda s: s.last_active_at,
            )
            # 保护即将被复用登录态的源会话不被逐出
            protected_id = source_session.session_id if source_session is not None else ""
            evictable = [s for s in user_sessions if s.session_id != protected_id]
            while len(user_sessions) - len(evict_list) >= self._max_per_user and evictable:
                evict_list.append(evictable.pop(0))
            if len(self._sessions) - len(evict_list) >= self._max_concurrent:
                raise DomainActionError(
                    "browser_busy",
                    f"当前同时打开的探索浏览器已达上限（{self._max_concurrent}），请先关闭不用的探索会话。",
                )

        base_url = str((environment or {}).get("baseUrl") or "").strip()
        resolved_start_url = _validate_browser_url(
            start_url or base_url,
            base_url=base_url,
            allowed_targets=allowed_targets,
        )
        variables, secrets = _extract_env_vars_and_secrets(environment)
        if source_session is not None:
            variables = {**source_session.variables, **variables}
            secrets = set(secrets) | set(source_session.secrets)
        allow_hosts = _normalize_allow_hosts(allowed_targets)

        async with self._registry_lock:
            for old in evict_list:
                self._sessions.pop(old.session_id, None)
        for old in evict_list:
            await self._shutdown_session_process(node_gateway, old, delete_dir=True)

        cwd_res = await self._call_node(
            node_gateway, node_id=node_id, method="fs.getcwd", params={}, tenant_id=tenant_id, timeout=15.0
        )
        workdir = str(cwd_res.get("cwd") or "").strip()
        if not workdir:
            raise DomainActionError("node_exec_failed", "无法获取执行节点授权工作目录（fs.getcwd 为空）。")

        probe_res: dict[str, Any] | None = None
        try:
            probe_res = await self._call_node(
                node_gateway, node_id=node_id, method="env.probe", params={}, tenant_id=tenant_id, timeout=20.0
            )
        except Exception:  # noqa: BLE001
            probe_res = None
        node_exe, playwright_hint, browser_exe = _probe_runtime_paths(probe_res)

        session_id = f"{SESSION_PREFIX}{uuid.uuid4().hex[:12]}"
        exec_id = f"{EXEC_ID_PREFIX}{session_id}"
        session_dir = _join_node_path(workdir, EXPLORE_DIRNAME, session_id)
        storage_state_path = _join_node_path(session_dir, "storage-state.json")

        if source_session is not None:
            await self._export_auth_state_to_path(node_gateway, source_session, storage_state_path)

        daemon_task, ready = await self._launch_daemon_and_wait_ready(
            node_gateway,
            node_id=node_id,
            tenant_id=tenant_id,
            workdir=workdir,
            session_dir=session_dir,
            session_id=session_id,
            exec_id=exec_id,
            node_exe=node_exe,
            playwright_hint=playwright_hint,
            browser_exe=browser_exe,
            start_url=resolved_start_url,
            base_url=base_url,
            headless=headless,
            storage_state_path=storage_state_path,
            capture_screenshot=capture_screenshot,
            allow_hosts=allow_hosts,
        )

        # Record step #1 (opening the start URL) so saved cases always have a reproducible entry step.
        goto_val = resolved_start_url
        if base_url and resolved_start_url.rstrip("/") == base_url.rstrip("/"):
            goto_val = "/"
        elif base_url and resolved_start_url.startswith(base_url.rstrip("/") + "/"):
            goto_val = resolved_start_url[len(base_url.rstrip("/")) :]

        elements = [e for e in (ready.get("elements") or []) if isinstance(e, dict)]
        session = BrowserExploreSession(
            session_id=session_id,
            tenant_id=tenant_id,
            project_id=project_id,
            user_id=user_id,
            node_id=node_id,
            node_name=node_name,
            os_name=os_name,
            environment_id=str((environment or {}).get("id") or ""),
            base_url=base_url,
            headless=headless,
            workdir=workdir,
            session_dir=session_dir,
            node_exe=node_exe,
            playwright_hint=playwright_hint,
            browser_exe=browser_exe,
            allowed_targets=allowed_targets,
            allow_hosts=allow_hosts,
            variables=variables,
            secrets=secrets,
            exec_id=exec_id,
            daemon_task=daemon_task,
            daemon_started_at=time.monotonic(),
            current_url=str(ready.get("url") or resolved_start_url),
            last_title=str(ready.get("title") or ""),
            last_elements=elements,
            recorded_steps=[
                {
                    "stepIndex": 1,
                    "action": "goto",
                    "name": f"打开起始页面（{_sweep_secrets(resolved_start_url, secrets)}）",
                    "value": goto_val,
                    "locator": {"strategy": "css", "value": ""},
                    "observedUrl": str(ready.get("url") or resolved_start_url),
                }
            ],
            casegen_run_key=casegen_run_key,
        )
        async with self._registry_lock:
            self._sessions[session_id] = session

        net_delta = self._record_network_requests(session, ready.get("networkRequests"))
        snap = self._sanitize_snapshot(ready, session.secrets)
        snap["capturedApiCount"] = len(session.captured_apis)
        if net_delta:
            snap["networkRequests"] = net_delta
        return session, snap

    async def get_owned_session(
        self,
        session_id: str,
        *,
        tenant_id: str,
        project_id: str,
        user_id: str,
    ) -> BrowserExploreSession:
        sid = str(session_id or "").strip()
        async with self._registry_lock:
            session = self._sessions.get(sid)
        if (
            session is None
            or session.closed
            or session.tenant_id != tenant_id
            or session.project_id != project_id
            or session.user_id != user_id
        ):
            raise DomainActionError(
                "explore_session_not_found",
                f"未找到活跃的浏览器探索会话 `{sid}`（可能已关闭或超时释放），请先调用 wharttest__ui_browser_open 重新打开。",
            )
        return session

    async def _rotate_daemon_if_needed(
        self,
        node_gateway: Any,
        session: BrowserExploreSession,
    ) -> None:
        age = time.monotonic() - session.daemon_started_at
        if not session.daemon_task.done() and age < DAEMON_ROTATE_AGE_SECONDS:
            return
        # Transparently save storageState & relaunch at session.current_url so long cases don't hit 300s limit.
        storage_state_path = _join_node_path(session.session_dir, "storage-state.json")
        if not session.daemon_task.done():
            await self._shutdown_session_process(
                node_gateway, session, save_state=True, delete_dir=False
            )
        next_exec_id = f"{EXEC_ID_PREFIX}{session.session_id}-r{session.seq + 1}"
        daemon_task, ready = await self._launch_daemon_and_wait_ready(
            node_gateway,
            node_id=session.node_id,
            tenant_id=session.tenant_id,
            workdir=session.workdir,
            session_dir=session.session_dir,
            session_id=session.session_id,
            exec_id=next_exec_id,
            node_exe=session.node_exe,
            playwright_hint=session.playwright_hint,
            browser_exe=session.browser_exe,
            start_url=session.current_url or session.base_url,
            base_url=session.base_url,
            headless=session.headless,
            storage_state_path=storage_state_path,
            capture_screenshot=False,
            allow_hosts=session.allow_hosts,
        )
        session.exec_id = next_exec_id
        session.daemon_task = daemon_task
        session.daemon_started_at = time.monotonic()
        session.current_url = str(ready.get("url") or session.current_url)
        session.last_elements = [e for e in (ready.get("elements") or []) if isinstance(e, dict)]

    async def execute_step(
        self,
        *,
        node_gateway: Any,
        session: BrowserExploreSession,
        action: str,
        name: str = "",
        ref: str = "",
        locator: dict[str, Any] | None = None,
        value: str = "",
        assert_type: str = "",
        expected: str = "",
        attr_name: str = "",
        extract_source: str = "",
        extract_var: str = "",
        timeout_ms: int = DEFAULT_STEP_TIMEOUT_MS,
        capture_screenshot: bool = False,
        screenshot_on_fail: bool = False,
        upload_file: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_action = str(action or "").strip()
        if clean_action not in ALLOWED_STEP_ACTIONS:
            raise DomainActionError(
                "invalid_step_action",
                f"不支持的步骤动作：{clean_action!r}（可选：{', '.join(sorted(ALLOWED_STEP_ACTIONS))}）。",
            )
        clamped_timeout = max(1000, min(MAX_STEP_TIMEOUT_MS, int(timeout_ms or DEFAULT_STEP_TIMEOUT_MS)))

        async with session.lock:
            if session.closed:
                raise DomainActionError("explore_session_closed", "探索会话已关闭。")
            session.last_active_at = time.monotonic()
            if clean_action == "network":
                apis = list(session.captured_apis.values())
                return {
                    "ok": True,
                    "url": _sweep_secrets(clean_text(session.current_url, max_len=500), session.secrets),
                    "title": _sweep_secrets(clean_text(session.last_title, max_len=160), session.secrets),
                    "message": f"已汇总本次浏览器会话捕获的 {len(apis)} 个去重接口（未记入 UI 用例步骤）。",
                    "capturedApiCount": len(apis),
                    "capturedApis": _sweep_obj(apis, session.secrets),
                    "recordedStepIndex": None,
                    "recordedStepsTotal": len(session.recorded_steps),
                }
            await self._rotate_daemon_if_needed(node_gateway, session)

            # Resolve target locator: either from `ref` ("e5") in the latest live element snapshot, or explicit `locator`.
            resolved_loc = {"strategy": "css", "value": ""}
            ref_label = ""
            clean_ref = str(ref or "").strip()
            if clean_ref:
                matched = next(
                    (el for el in session.last_elements if str(el.get("ref") or "") == clean_ref),
                    None,
                )
                if matched is None:
                    raise DomainActionError(
                        "invalid_element_ref",
                        f"元素引用 `{clean_ref}` 不在当前页面最新快照中，请按上一步返回的 elements 重新选择 ref 或提供 locator。",
                    )
                mloc = matched.get("locator") if isinstance(matched.get("locator"), dict) else {}
                resolved_loc = {
                    "strategy": str(mloc.get("strategy") or "css").strip().lower(),
                    "value": str(mloc.get("value") or "").strip(),
                }
                ref_label = str(matched.get("name") or "").strip()
            elif isinstance(locator, dict) and str(locator.get("value") or "").strip():
                strat = str(locator.get("strategy") or "css").strip().lower()
                if strat not in ALLOWED_LOCATOR_STRATEGIES:
                    raise DomainActionError(
                        "invalid_locator_strategy",
                        f"不支持的定位策略：{strat!r}（可选：{', '.join(sorted(ALLOWED_LOCATOR_STRATEGIES))}）。",
                    )
                resolved_loc = {"strategy": strat, "value": str(locator["value"]).strip()}

            # Validate action-specific constraints
            clean_assert = str(assert_type or "").strip()
            if clean_action == "assert":
                if not clean_assert:
                    clean_assert = "visible"
                if clean_assert not in ALLOWED_ASSERT_TYPES:
                    raise DomainActionError(
                        "invalid_assert_type",
                        f"不支持的断言类型：{clean_assert!r}（可选：{', '.join(sorted(ALLOWED_ASSERT_TYPES))}）。",
                    )
                if clean_assert in _ELEMENT_ASSERT_TYPES and not resolved_loc["value"]:
                    raise DomainActionError("missing_locator", f"断言类型 `{clean_assert}` 必须提供目标元素的 ref 或 locator。")
            elif clean_action in _ELEMENT_REQUIRED_ACTIONS and not resolved_loc["value"]:
                raise DomainActionError("missing_locator", f"动作 `{clean_action}` 必须提供目标元素的 ref 或 locator。")

            clean_extract_source = str(extract_source or "").strip()
            clean_extract_var = str(extract_var or "").strip()
            if clean_action == "extract":
                if not clean_extract_source:
                    clean_extract_source = "text"
                if clean_extract_source not in ALLOWED_EXTRACT_SOURCES:
                    raise DomainActionError("invalid_extract_source", f"不支持的提取来源：{clean_extract_source!r}")
                if not clean_extract_var or not _VAR_NAME_RE.match(clean_extract_var):
                    raise DomainActionError("invalid_extract_var", "extract 动作需要合法的变量名（extractVar）。")

            upload_meta: dict[str, str] = {}
            upload_bytes = b""
            upload_node_name = "file"
            if clean_action == "upload":
                if not isinstance(upload_file, dict):
                    raise DomainActionError(
                        "upload_file_required",
                        "upload 动作必须提供 fileId（基座文件服务中已上传的项目文件）；请从可用文件清单中选择或先上传测试文件。",
                    )
                fid = str(upload_file.get("fileId") or "").strip()
                if not _UPLOAD_FILE_ID_RE.match(fid):
                    raise DomainActionError("invalid_file_id", "upload 动作缺少有效的 fileId。")
                raw_content = upload_file.get("content")
                if not isinstance(raw_content, (bytes, bytearray)) or len(raw_content) == 0:
                    raise DomainActionError("invalid_upload_file", "上传文件内容为空或不可用，请重新上传后再试。")
                raw_name = str(upload_file.get("fileName") or "file").strip() or "file"
                upload_meta = {"fileId": fid, "fileName": raw_name[:200]}
                upload_bytes = bytes(raw_content)
                upload_node_name = _safe_upload_filename(raw_name)

            step_value = str(value or "")
            if clean_action == "goto":
                validated_url = _validate_browser_url(
                    step_value,
                    base_url=session.base_url,
                    allowed_targets=session.allowed_targets,
                )
                # Keep relative path in saved step when inside base_url, pass full URL to driver
                exec_value = validated_url
                if session.base_url and validated_url.rstrip("/") == session.base_url.rstrip("/"):
                    record_value = "/"
                elif session.base_url and validated_url.startswith(session.base_url.rstrip("/") + "/"):
                    record_value = validated_url[len(session.base_url.rstrip("/")) :]
                else:
                    record_value = validated_url
            else:
                exec_value = step_value
                record_value = step_value

            upload_file_path = ""
            if clean_action == "upload":
                upload_file_path = _join_node_path(
                    session.session_dir, "files", upload_meta["fileId"], upload_node_name
                )
                await self._write_node_file(
                    node_gateway,
                    node_id=session.node_id,
                    tenant_id=session.tenant_id,
                    file_path=upload_file_path,
                    content_bytes=upload_bytes,
                    mode="0600",
                )

            session.seq += 1
            seq = session.seq
            cmd_path = _join_node_path(session.session_dir, f"cmd-{seq}.json")
            res_path = _join_node_path(session.session_dir, f"res-{seq}.json")

            step_payload: dict[str, Any] = {
                "action": clean_action,
                "locator": resolved_loc,
                "value": exec_value,
                "timeoutMs": clamped_timeout,
            }
            if clean_action == "assert":
                step_payload["assertType"] = clean_assert
                step_payload["expected"] = str(expected or "")
                if attr_name:
                    step_payload["attrName"] = str(attr_name).strip()
            elif clean_action == "extract":
                step_payload["extractSource"] = clean_extract_source
                step_payload["extractVar"] = clean_extract_var
                if attr_name:
                    step_payload["attrName"] = str(attr_name).strip()
            elif clean_action == "upload":
                step_payload["filePath"] = upload_file_path
                step_payload["fileName"] = upload_meta["fileName"]

            await self._write_node_file(
                node_gateway,
                node_id=session.node_id,
                tenant_id=session.tenant_id,
                file_path=cmd_path,
                content_bytes=json.dumps(
                    {
                        "seq": seq,
                        "step": step_payload,
                        "variables": session.variables,
                        "captureScreenshot": capture_screenshot,
                        "screenshotOnFail": screenshot_on_fail,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )

            deadline = time.monotonic() + (clamped_timeout / 1000.0) + STEP_WAIT_PAD_SECONDS
            raw_res: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                raw_res = await self._read_node_json_if_exists(
                    node_gateway,
                    node_id=session.node_id,
                    tenant_id=session.tenant_id,
                    file_path=res_path,
                )
                if raw_res is not None:
                    await self._delete_node_path_best_effort(
                        node_gateway, node_id=session.node_id, tenant_id=session.tenant_id, target_path=res_path
                    )
                    break
                if session.daemon_task.done():
                    detail = await self._format_daemon_exit_error(session.daemon_task)
                    raise DomainActionError("browser_session_crashed", detail)
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

            if raw_res is None:
                raise DomainActionError(
                    "browser_step_timeout",
                    f"步骤 `{clean_action}` 等待节点响应超时（>{int(clamped_timeout / 1000 + STEP_WAIT_PAD_SECONDS)}s）。",
                )

            session.last_active_at = time.monotonic()
            session.current_url = str(raw_res.get("url") or session.current_url)
            session.last_title = str(raw_res.get("title") or session.last_title)
            session.last_elements = [e for e in (raw_res.get("elements") or []) if isinstance(e, dict)]

            # Update session variables if extract succeeded
            extracted = raw_res.get("extracted")
            if raw_res.get("ok") is True and isinstance(extracted, dict):
                vname = str(extracted.get("name") or "").strip()
                vval = str(extracted.get("value") or "")
                if vname:
                    session.variables[vname] = vval
                    if _is_sensitive_name(vname) and vval:
                        session.secrets.add(vval)

            recorded_index: int | None = None
            if (
                raw_res.get("ok") is True
                and clean_action != "scan_apis"
                and len(session.recorded_steps) < MAX_RECORDED_STEPS
            ):
                step_label = clean_text(name, max_len=200).strip() or (
                    f"{clean_action} {ref_label}".strip() if ref_label else clean_action
                )
                rec: dict[str, Any] = {
                    "stepIndex": len(session.recorded_steps) + 1,
                    "action": clean_action,
                    "name": step_label,
                    "locator": copy.deepcopy(resolved_loc),
                    "value": record_value,
                    "timeoutMs": clamped_timeout,
                    "observedUrl": session.current_url,
                }
                if clean_action == "assert":
                    rec["assertType"] = clean_assert
                    rec["expected"] = str(expected or "")
                    if attr_name:
                        rec["attrName"] = str(attr_name).strip()
                elif clean_action == "extract":
                    rec["extractSource"] = clean_extract_source
                    rec["extractVar"] = clean_extract_var
                    if attr_name:
                        rec["attrName"] = str(attr_name).strip()
                elif clean_action == "upload":
                    rec["fileId"] = upload_meta["fileId"]
                    rec["fileName"] = upload_meta["fileName"]
                session.recorded_steps.append(rec)
                recorded_index = rec["stepIndex"]

            net_delta = self._record_network_requests(session, raw_res.get("networkRequests"))
            scan_summary: dict[str, Any] | None = None
            if clean_action == "scan_apis":
                scan_raw = raw_res.get("scanResult")
                if isinstance(scan_raw, dict):
                    merged_count = self._merge_discovered_apis(session, scan_raw.get("discoveredApis"))
                    scan_summary = {
                        "discoveredCount": len(scan_raw.get("discoveredApis") or []),
                        "newlyAddedCount": merged_count,
                        "openApiSources": [
                            clean_text(s, max_len=200)
                            for s in (scan_raw.get("openApiSources") or [])
                            if str(s or "").strip()
                        ],
                        "scannedScripts": int(scan_raw.get("scannedScripts") or 0),
                    }
            sanitized = self._sanitize_snapshot(raw_res, session.secrets)
            sanitized["ok"] = bool(raw_res.get("ok") is True)
            sanitized["error"] = _sweep_secrets(clean_text(raw_res.get("error") or "", max_len=600), session.secrets)
            sanitized["message"] = _sweep_secrets(clean_text(raw_res.get("message") or "", max_len=300), session.secrets)
            sanitized["durationMs"] = int(raw_res.get("durationMs") or 0)
            sanitized["usedLocator"] = resolved_loc if resolved_loc["value"] else None
            if upload_meta:
                sanitized["uploadedFile"] = upload_meta
            sanitized["recordedStepIndex"] = recorded_index
            sanitized["recordedStepsTotal"] = len(session.recorded_steps)
            sanitized["capturedApiCount"] = len(session.captured_apis)
            if net_delta:
                sanitized["networkRequests"] = net_delta
            if scan_summary is not None:
                sanitized["scanResult"] = scan_summary
            return sanitized

    async def execute_batch_steps(
        self,
        *,
        node_gateway: Any,
        session: BrowserExploreSession,
        steps: list[dict[str, Any]],
        capture_screenshot: bool = False,
        screenshot_on_fail: bool = True,
    ) -> dict[str, Any]:
        """在单次节点往返内连续执行 1–20 个微步骤（表单多字段填报 + 提交 + 断言），遇错即停并返回最新快照。"""
        if not steps or len(steps) > MAX_BATCH_MICRO_STEPS:
            raise DomainActionError(
                "invalid_batch_steps",
                f"批量步骤 steps 需包含 1–{MAX_BATCH_MICRO_STEPS} 个微步骤。",
            )

        async with session.lock:
            if session.closed:
                raise DomainActionError("explore_session_closed", "探索会话已关闭。")
            session.last_active_at = time.monotonic()
            await self._rotate_daemon_if_needed(node_gateway, session)

            prepared: list[dict[str, Any]] = []
            node_steps: list[dict[str, Any]] = []
            total_timeout_ms = 0

            for idx, raw in enumerate(steps):
                clean_action = str(raw.get("action") or "").strip()
                if clean_action not in ALLOWED_STEP_ACTIONS or clean_action in ("network", "scan_apis", "upload"):
                    raise DomainActionError(
                        "invalid_step_action",
                        f"批量步骤第 {idx + 1} 步不支持动作 `{clean_action}`（network / scan_apis / upload 请单独调用）。",
                    )
                clamped_timeout = max(
                    1000, min(MAX_STEP_TIMEOUT_MS, int(raw.get("timeoutMs") or DEFAULT_STEP_TIMEOUT_MS))
                )
                total_timeout_ms += clamped_timeout

                resolved_loc = {"strategy": "css", "value": ""}
                ref_label = ""
                clean_ref = str(raw.get("ref") or "").strip()
                locator = raw.get("locator")
                if clean_ref:
                    matched = next(
                        (el for el in session.last_elements if str(el.get("ref") or "") == clean_ref),
                        None,
                    )
                    if matched is None:
                        raise DomainActionError(
                            "unknown_element_ref",
                            f"批量步骤第 {idx + 1} 步的元素引用 `{clean_ref}` 不在当前页最新元素清单中。",
                        )
                    mloc = matched.get("locator")
                    if isinstance(mloc, dict) and str(mloc.get("value") or "").strip():
                        resolved_loc = {
                            "strategy": str(mloc.get("strategy") or "css"),
                            "value": str(mloc.get("value") or "").strip(),
                        }
                    ref_label = str(matched.get("name") or clean_ref)
                elif isinstance(locator, dict) and str(locator.get("value") or "").strip():
                    strat = str(locator.get("strategy") or "css").strip()
                    if strat not in ALLOWED_LOCATOR_STRATEGIES:
                        raise DomainActionError("invalid_locator_strategy", f"不支持的定位策略：{strat!r}。")
                    resolved_loc = {"strategy": strat, "value": str(locator.get("value") or "").strip()[:500]}

                value = str(raw.get("value") or "")
                record_value = value
                if clean_action == "goto":
                    target_url = _validate_browser_url(
                        value or session.base_url,
                        base_url=session.base_url,
                        allowed_targets=session.allowed_targets,
                    )
                    if session.base_url and target_url.startswith(session.base_url.rstrip("/") + "/"):
                        record_value = target_url[len(session.base_url.rstrip("/")) :]
                    elif session.base_url and target_url.rstrip("/") == session.base_url.rstrip("/"):
                        record_value = "/"
                    else:
                        record_value = target_url

                clean_assert = str(raw.get("assertType") or "").strip()
                if clean_action == "assert":
                    clean_assert = clean_assert or "visible"
                    if clean_assert not in ALLOWED_ASSERT_TYPES:
                        raise DomainActionError("invalid_assert_type", f"不支持的断言类型：{clean_assert!r}。")
                clean_extract_source = str(raw.get("extractSource") or "").strip()
                clean_extract_var = str(raw.get("extractVar") or "").strip()
                if clean_action == "extract":
                    clean_extract_source = clean_extract_source or "text"
                    if clean_extract_source not in ALLOWED_EXTRACT_SOURCES:
                        raise DomainActionError(
                            "invalid_extract_source", f"不支持的提取来源：{clean_extract_source!r}。"
                        )
                    if not clean_extract_var or not re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", clean_extract_var):
                        raise DomainActionError(
                            "invalid_extract_var", "提取变量名必须以字母或下划线开头（最多 64 字符）。"
                        )

                expected = str(raw.get("expected") or "")
                attr_name = str(raw.get("attrName") or "").strip()
                step_payload: dict[str, Any] = {
                    "action": clean_action,
                    "locator": resolved_loc,
                    "value": value,
                    "timeoutMs": clamped_timeout,
                }
                if clean_action == "assert":
                    step_payload["assertType"] = clean_assert
                    step_payload["expected"] = expected
                    if attr_name:
                        step_payload["attrName"] = attr_name
                elif clean_action == "extract":
                    step_payload["extractSource"] = clean_extract_source
                    step_payload["extractVar"] = clean_extract_var
                    if attr_name:
                        step_payload["attrName"] = attr_name

                node_steps.append(step_payload)
                prepared.append(
                    {
                        "action": clean_action,
                        "name": str(raw.get("name") or ""),
                        "ref_label": ref_label,
                        "resolved_loc": resolved_loc,
                        "record_value": record_value,
                        "clamped_timeout": clamped_timeout,
                        "clean_assert": clean_assert,
                        "expected": expected,
                        "attr_name": attr_name,
                        "clean_extract_source": clean_extract_source,
                        "clean_extract_var": clean_extract_var,
                    }
                )

            session.seq += 1
            seq = session.seq
            cmd_path = _join_node_path(session.session_dir, f"cmd-{seq}.json")
            res_path = _join_node_path(session.session_dir, f"res-{seq}.json")
            await self._write_node_file(
                node_gateway,
                node_id=session.node_id,
                tenant_id=session.tenant_id,
                file_path=cmd_path,
                content_bytes=json.dumps(
                    {
                        "seq": seq,
                        "steps": node_steps,
                        "variables": session.variables,
                        "captureScreenshot": capture_screenshot,
                        "screenshotOnFail": screenshot_on_fail,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )

            wait_budget = min(180.0, (total_timeout_ms / 1000.0) + STEP_WAIT_PAD_SECONDS)
            deadline = time.monotonic() + wait_budget
            raw_res: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                raw_res = await self._read_node_json_if_exists(
                    node_gateway,
                    node_id=session.node_id,
                    tenant_id=session.tenant_id,
                    file_path=res_path,
                )
                if raw_res is not None:
                    await self._delete_node_path_best_effort(
                        node_gateway, node_id=session.node_id, tenant_id=session.tenant_id, target_path=res_path
                    )
                    break
                if session.daemon_task.done():
                    detail = await self._format_daemon_exit_error(session.daemon_task)
                    raise DomainActionError("browser_session_crashed", detail)
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

            if raw_res is None:
                raise DomainActionError(
                    "browser_step_timeout",
                    f"批量步骤等待节点响应超时（>{int(wait_budget)}s）。",
                )

            session.last_active_at = time.monotonic()
            session.current_url = str(raw_res.get("url") or session.current_url)
            session.last_title = str(raw_res.get("title") or session.last_title)
            session.last_elements = [e for e in (raw_res.get("elements") or []) if isinstance(e, dict)]

            raw_batch = raw_res.get("batchResults") if isinstance(raw_res.get("batchResults"), list) else []
            recorded_indices: list[int] = []
            step_results: list[dict[str, Any]] = []
            for item in raw_batch:
                if not isinstance(item, dict):
                    continue
                idx = int(item.get("index") or 0)
                if not (0 <= idx < len(prepared)):
                    continue
                meta = prepared[idx]
                item_ok = item.get("ok") is True
                extracted = item.get("extracted")
                if item_ok and isinstance(extracted, dict):
                    vname = str(extracted.get("name") or "").strip()
                    vval = str(extracted.get("value") or "")
                    if vname:
                        session.variables[vname] = vval
                        if _is_sensitive_name(vname) and vval:
                            session.secrets.add(vval)
                rec_idx: int | None = None
                if item_ok and len(session.recorded_steps) < MAX_RECORDED_STEPS:
                    step_label = clean_text(meta["name"], max_len=200).strip() or (
                        f"{meta['action']} {meta['ref_label']}".strip() if meta["ref_label"] else meta["action"]
                    )
                    rec: dict[str, Any] = {
                        "stepIndex": len(session.recorded_steps) + 1,
                        "action": meta["action"],
                        "name": step_label,
                        "locator": copy.deepcopy(meta["resolved_loc"]),
                        "value": meta["record_value"],
                        "timeoutMs": meta["clamped_timeout"],
                        "observedUrl": session.current_url,
                    }
                    if meta["action"] == "assert":
                        rec["assertType"] = meta["clean_assert"]
                        rec["expected"] = meta["expected"]
                        if meta["attr_name"]:
                            rec["attrName"] = meta["attr_name"]
                    elif meta["action"] == "extract":
                        rec["extractSource"] = meta["clean_extract_source"]
                        rec["extractVar"] = meta["clean_extract_var"]
                        if meta["attr_name"]:
                            rec["attrName"] = meta["attr_name"]
                    session.recorded_steps.append(rec)
                    rec_idx = rec["stepIndex"]
                    recorded_indices.append(rec_idx)
                step_results.append(
                    {
                        "index": idx,
                        "action": meta["action"],
                        "ok": item_ok,
                        "recordedStepIndex": rec_idx,
                        **(
                            {"error": _sweep_secrets(clean_text(item.get("error") or "", max_len=400), session.secrets)}
                            if not item_ok
                            else {}
                        ),
                    }
                )

            net_delta = self._record_network_requests(session, raw_res.get("networkRequests"))
            sanitized = self._sanitize_snapshot(raw_res, session.secrets)
            sanitized["ok"] = bool(raw_res.get("ok") is True)
            sanitized["batchMode"] = True
            sanitized["executedCount"] = sum(1 for r in step_results if r["ok"])
            sanitized["totalCount"] = len(prepared)
            sanitized["stoppedAtIndex"] = raw_res.get("stoppedAtIndex")
            sanitized["stepResults"] = step_results
            sanitized["error"] = _sweep_secrets(clean_text(raw_res.get("error") or "", max_len=600), session.secrets)
            sanitized["message"] = _sweep_secrets(clean_text(raw_res.get("message") or "", max_len=300), session.secrets)
            sanitized["durationMs"] = int(raw_res.get("durationMs") or 0)
            sanitized["recordedStepIndex"] = recorded_indices[-1] if recorded_indices else None
            sanitized["recordedStepIndices"] = recorded_indices
            sanitized["recordedStepsTotal"] = len(session.recorded_steps)
            sanitized["capturedApiCount"] = len(session.captured_apis)
            if net_delta:
                sanitized["networkRequests"] = net_delta
            return sanitized

    def build_verified_case_steps(
        self,
        session: BrowserExploreSession,
        *,
        step_indices: list[int] | None = None,
        step_names: dict[int, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Assemble UI case steps EXCLUSIVELY from steps that succeeded in `session.recorded_steps`.

        Hard gate:
        - Every emitted step comes verbatim (action + locator + value + assertType + expected)
          from an actually executed & passed step in this session.
        - Rejects saving if there is no real DOM element interaction step (click/fill/etc.),
          enforcing the rule: "only elements actually operated on the live page may be saved".
        """
        by_index = {int(s["stepIndex"]): s for s in session.recorded_steps}
        if step_indices is not None:
            chosen: list[dict[str, Any]] = []
            for raw_idx in step_indices:
                idx = int(raw_idx)
                if idx not in by_index:
                    raise DomainActionError(
                        "unverified_step_index",
                        f"步骤序号 {idx} 不在本次会话已实际执行通过的轨迹中（已记录 1..{len(session.recorded_steps)}），拒绝写入未实操验证的步骤。",
                    )
                chosen.append(by_index[idx])
        else:
            chosen = list(session.recorded_steps)

        if not chosen:
            raise DomainActionError(
                "no_verified_steps",
                "本次探索会话还没有任何实际执行通过的步骤，无法保存为空用例。",
            )

        # 硬兜底：用例首步必须是导航打开页面（goto）。若 AI 传入 stepIndices 时漏选了
        # ui_browser_open 自动记录的 stepIndex=1（goto），自动补回在首步，防止用例回放时停在空白页失败。
        if (
            str(chosen[0].get("action") or "") != "goto"
            and session.recorded_steps
            and str(session.recorded_steps[0].get("action") or "") == "goto"
        ):
            chosen = [session.recorded_steps[0], *chosen]

        has_real_interaction = any(
            (
                str(s.get("action") or "") in ELEMENT_INTERACTION_ACTIONS
                and bool((s.get("locator") or {}).get("value"))
            )
            for s in chosen
        )
        if not has_real_interaction:
            raise DomainActionError(
                "no_real_element_interaction",
                "所选轨迹中没有任何真实操作页面元素的步骤（如 click / fill / select 等），"
                "必须先在节点浏览器里实际操作页面元素并成功通过后才能保存用例。",
            )

        out: list[dict[str, Any]] = []
        overrides = step_names or {}
        for pos, src in enumerate(chosen, start=1):
            idx = int(src["stepIndex"])
            custom_name = clean_text(overrides.get(idx, ""), max_len=200).strip()
            step_obj: dict[str, Any] = {
                "no": pos,
                "name": custom_name or str(src.get("name") or src.get("action") or f"步骤 {pos}"),
                "action": str(src["action"]),
                "locator": copy.deepcopy(src.get("locator") or {"strategy": "css", "value": ""}),
                "value": str(src.get("value") or ""),
                "timeoutMs": int(src.get("timeoutMs") or DEFAULT_STEP_TIMEOUT_MS),
            }
            if src["action"] == "assert":
                step_obj["assertType"] = str(src.get("assertType") or "visible")
                step_obj["expected"] = str(src.get("expected") or "")
                if src.get("attrName"):
                    step_obj["attrName"] = str(src["attrName"])
            elif src["action"] == "extract":
                step_obj["extractSource"] = str(src.get("extractSource") or "text")
                step_obj["extractVar"] = str(src.get("extractVar") or "")
                if src.get("attrName"):
                    step_obj["attrName"] = str(src["attrName"])
            elif src["action"] == "upload":
                step_obj["fileId"] = str(src.get("fileId") or "")
                step_obj["fileName"] = str(src.get("fileName") or "file")
            out.append(step_obj)
        return out

    async def close_session(
        self,
        *,
        node_gateway: Any,
        session_id: str,
        tenant_id: str,
        project_id: str,
        user_id: str,
    ) -> BrowserExploreSession | None:
        sid = str(session_id or "").strip()
        async with self._registry_lock:
            sess = self._sessions.get(sid)
            if (
                sess is None
                or sess.tenant_id != tenant_id
                or sess.project_id != project_id
                or sess.user_id != user_id
            ):
                return None
            self._sessions.pop(sid, None)
        async with sess.lock:
            await self._shutdown_session_process(node_gateway, sess, save_state=False, delete_dir=True)
        return sess

    @staticmethod
    def _infer_json_schema(body_text: str) -> dict[str, str] | None:
        raw = str(body_text or "").strip()
        if not raw.startswith("{"):
            return None
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(parsed, dict) or not parsed:
            return None
        schema: dict[str, str] = {}
        for k, v in list(parsed.items())[:40]:
            key = clean_text(k, max_len=80)
            if not key:
                continue
            if isinstance(v, bool):
                schema[key] = "boolean"
            elif isinstance(v, (int, float)):
                schema[key] = "number"
            elif isinstance(v, list):
                schema[key] = "array"
            elif isinstance(v, dict):
                schema[key] = "object"
            elif v is None:
                schema[key] = "null"
            else:
                schema[key] = "string"
        return schema or None

    @staticmethod
    def _is_error_response(status: int, body_text: str) -> bool:
        if status >= 400:
            return True
        raw = str(body_text or "").strip()
        if not raw.startswith("{"):
            return False
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001
            return False
        if not isinstance(parsed, dict):
            return False
        if parsed.get("ok") is False or parsed.get("success") is False:
            return True
        code = parsed.get("code")
        if code is not None and str(code).strip() not in ("", "0", "200", "201", "204", "ok", "OK", "success", "SUCCESS"):
            return True
        return False

    def _merge_discovered_apis(self, session: BrowserExploreSession, raw_items: Any) -> int:
        """合并 scan_apis 扫描出的 OpenAPI / 前端 JS 静态候选接口进 session.captured_apis。"""
        if not isinstance(raw_items, list) or not raw_items:
            return 0
        added = 0
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            method = clean_text(raw.get("method") or "GET", max_len=12).upper()
            if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
                continue
            path_str = clean_text(raw.get("path") or "/", max_len=300)
            if not path_str.startswith("/"):
                path_str = "/" + path_str
            source = clean_text(raw.get("source") or "scan", max_len=32)
            summary = _sweep_secrets(clean_text(raw.get("summary") or "", max_len=200), session.secrets)
            description = _sweep_secrets(clean_text(raw.get("description") or "", max_len=500), session.secrets)
            req_schema = raw.get("requestSchema") if isinstance(raw.get("requestSchema"), dict) else None
            resp_codes = [
                clean_text(c, max_len=100)
                for c in (raw.get("responseCodes") or [])[:12]
                if str(c or "").strip()
            ]
            params_clean: list[dict[str, Any]] = []
            for p in (raw.get("params") or [])[:30]:
                if not isinstance(p, dict):
                    continue
                pname = clean_text(p.get("name") or "", max_len=80)
                if not pname:
                    continue
                p_entry: dict[str, Any] = {
                    "name": pname,
                    "in": clean_text(p.get("in") or "query", max_len=16),
                    "required": bool(p.get("required")),
                    "type": clean_text(p.get("type") or "string", max_len=32),
                }
                if isinstance(p.get("enum"), list) and p["enum"]:
                    p_entry["enum"] = [clean_text(e, max_len=60) for e in p["enum"][:12]]
                if p.get("description"):
                    p_entry["description"] = clean_text(p.get("description"), max_len=120)
                params_clean.append(p_entry)

            key = (method, path_str)
            existing = session.captured_apis.get(key)
            if existing is None:
                if len(session.captured_apis) >= MAX_CAPTURED_APIS:
                    continue
                entry: dict[str, Any] = {
                    "method": method,
                    "path": path_str,
                    "source": source,
                    "statuses": [],
                    "queryParams": params_clean,
                    "requestContentType": "application/json" if req_schema else "",
                    "requestBodyExample": "",
                    "responseContentType": "",
                    "responseBodyExample": "",
                    "hitCount": 0,
                }
                if summary:
                    entry["summary"] = summary
                if description:
                    entry["description"] = description
                if req_schema:
                    entry["requestSchema"] = _sweep_obj(req_schema, session.secrets)
                if resp_codes:
                    entry["responseCodes"] = resp_codes
                session.captured_apis[key] = entry
                added += 1
            else:
                # 已有实测抓包条目时，用 OpenAPI 的 summary / description / schema / 参数定义做补强，不覆盖实测样例。
                if summary and not existing.get("summary"):
                    existing["summary"] = summary
                if description and not existing.get("description"):
                    existing["description"] = description
                if req_schema and source == "openapi":
                    existing["requestSchema"] = _sweep_obj(req_schema, session.secrets)
                if resp_codes and not existing.get("responseCodes"):
                    existing["responseCodes"] = resp_codes
                if params_clean and source == "openapi":
                    known = {str(q.get("name") or "") for q in (existing.get("queryParams") or [])}
                    for p in params_clean:
                        if p["name"] not in known and len(existing["queryParams"]) < 30:
                            existing["queryParams"].append(p)
                            known.add(p["name"])
        return added

    def _record_network_requests(
        self, session: BrowserExploreSession, raw_items: Any
    ) -> list[dict[str, Any]]:
        """清洗节点 Playwright 捕获的 XHR/Fetch 响应并按 (method, path) 归并到会话级接口目录。"""
        if not isinstance(raw_items, list) or not raw_items:
            return []
        delta: list[dict[str, Any]] = []
        # 全量写入 session.captured_apis（按 (method, path) 去重），避免单步 >MAX_STEP_NETWORK_ITEMS 条时静默丢接口；
        # 返回给模型的单步回显 delta 仍限制在 MAX_STEP_NETWORK_ITEMS 条以控制上下文体积。
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            method = clean_text(raw.get("method") or "GET", max_len=12).upper()
            if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
                continue
            path_str = clean_text(raw.get("path") or "/", max_len=300)
            if not path_str.startswith("/"):
                path_str = "/" + path_str
            status = int(raw.get("status") or 0)
            req_ct = clean_text(raw.get("requestContentType") or "", max_len=80)
            res_ct = clean_text(raw.get("responseContentType") or "", max_len=80)
            req_header_names = [
                clean_text(h, max_len=60)
                for h in (raw.get("requestHeaderNames") or [])[:15]
                if str(h or "").strip()
            ]
            req_body = _sweep_secrets(clean_text(raw.get("requestBodyPreview") or "", max_len=2500), session.secrets)
            res_body = _sweep_secrets(clean_text(raw.get("responseBodyPreview") or "", max_len=2500), session.secrets)
            req_schema = self._infer_json_schema(req_body)
            is_err_resp = self._is_error_response(status, res_body)
            query_clean: list[dict[str, str]] = []
            for q in (raw.get("query") or [])[:30]:
                if not isinstance(q, dict):
                    continue
                qk = clean_text(q.get("key") or "", max_len=80)
                if not qk:
                    continue
                qv = "***" if _is_sensitive_name(qk) else _sweep_secrets(clean_text(q.get("value") or "", max_len=200), session.secrets)
                query_clean.append({"key": qk, "value": qv})

            item: dict[str, Any] = {
                "method": method,
                "path": path_str,
                "status": status,
            }
            if query_clean:
                item["query"] = query_clean
            if req_ct:
                item["requestContentType"] = req_ct
            if req_header_names:
                item["requestHeaderNames"] = req_header_names
            if req_body:
                item["requestBodyPreview"] = req_body
            if res_ct:
                item["responseContentType"] = res_ct
            if res_body:
                item["responseBodyPreview"] = res_body
            if len(delta) < MAX_STEP_NETWORK_ITEMS:
                delta.append(item)

            key = (method, path_str)
            existing = session.captured_apis.get(key)
            if existing is None:
                if len(session.captured_apis) >= MAX_CAPTURED_APIS:
                    continue
                new_entry: dict[str, Any] = {
                    "method": method,
                    "path": path_str,
                    "source": "browser_capture",
                    "statuses": [status] if status else [],
                    "queryParams": [
                        {"name": q["key"], "example": q["value"]} for q in query_clean
                    ],
                    "requestContentType": req_ct or ("application/json" if req_body else ""),
                    "requestBodyExample": req_body,
                    "responseContentType": res_ct,
                    "responseBodyExample": "" if is_err_resp else res_body,
                    "hitCount": 1,
                }
                if is_err_resp and res_body:
                    new_entry["errorResponseExample"] = res_body
                if req_header_names:
                    new_entry["requestHeaderNames"] = list(dict.fromkeys(req_header_names))
                if req_schema:
                    new_entry["requestSchema"] = req_schema
                session.captured_apis[key] = new_entry
            else:
                existing["hitCount"] = int(existing.get("hitCount") or 0) + 1
                if status and status not in existing["statuses"] and len(existing["statuses"]) < 10:
                    existing["statuses"].append(status)
                known_q = {q["name"] for q in existing["queryParams"]}
                for q in query_clean:
                    if q["key"] not in known_q and len(existing["queryParams"]) < 30:
                        existing["queryParams"].append({"name": q["key"], "example": q["value"]})
                        known_q.add(q["key"])
                if req_header_names:
                    prev_h = list(existing.get("requestHeaderNames") or [])
                    for h in req_header_names:
                        if h not in prev_h and len(prev_h) < 20:
                            prev_h.append(h)
                    existing["requestHeaderNames"] = prev_h
                if not existing["requestBodyExample"] and req_body:
                    existing["requestBodyExample"] = req_body
                if req_schema and not existing.get("requestSchema"):
                    existing["requestSchema"] = req_schema
                if not existing["requestContentType"] and req_ct:
                    existing["requestContentType"] = req_ct
                if is_err_resp and res_body and not existing.get("errorResponseExample"):
                    existing["errorResponseExample"] = res_body
                elif not is_err_resp and not existing["responseBodyExample"] and res_body:
                    existing["responseBodyExample"] = res_body
                if not existing["responseContentType"] and res_ct:
                    existing["responseContentType"] = res_ct
        return delta

    def _sanitize_snapshot(self, raw: dict[str, Any], secrets: set[str]) -> dict[str, Any]:
        elements = [e for e in (raw.get("elements") or []) if isinstance(e, dict)]
        alerts = [clean_text(a, max_len=200) for a in (raw.get("alerts") or []) if str(a or "").strip()][:8]
        page_text = clean_text(raw.get("pageText") or "", max_len=1400)
        shot_b64 = str(raw.get("screenshotB64") or "").strip()
        if len(shot_b64) > MAX_SCREENSHOT_B64_CHARS:
            shot_b64 = ""
        collapsed_rows = [
            g for g in (raw.get("collapsedRowGroups") or []) if isinstance(g, dict)
        ][:10]
        out: dict[str, Any] = {
            "url": _sweep_secrets(clean_text(raw.get("url") or "", max_len=500), secrets),
            "title": _sweep_secrets(clean_text(raw.get("title") or "", max_len=160), secrets),
            "alerts": _sweep_obj(alerts, secrets),
            "pageText": _sweep_secrets(page_text, secrets),
            "elementCount": len(elements),
            "elements": _sweep_obj(elements, secrets),
        }
        if collapsed_rows:
            out["collapsedRowGroups"] = collapsed_rows
        if shot_b64:
            out["screenshotB64"] = shot_b64
        return out


# Process-wide manager instance shared across tool invocations (mirrors PLATFORM_TOOL_REGISTRY scope).
DEFAULT_BROWSER_SESSION_MANAGER = NodeBrowserSessionManager()
