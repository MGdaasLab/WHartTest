"""Managed Node.js Playwright steps runner for execution nodes.

Replaces the legacy ``whart-ui steps`` external CLI as the primary execution engine for
``engine=playwright`` (``kind == "steps"``) on execution nodes that have Node.js available.

Key improvements over ``whart-ui steps``:
1. Unified runtime with AI interactive exploration (``ui_browser_session.py``): same
   Playwright module discovery, 4-tier Chromium/Chrome/Edge launch fallback, and SPA
   hydration wait after ``goto``.
2. Playwright ``expect()``-style auto-polling (200 ms interval up to ``timeoutMs``) for
   ALL assertions (``urlContains``, ``urlEquals``, ``titleContains``, ``textContains``,
   ``textEquals``, ``valueEquals``, ``attrEquals``, ``countEquals``, ``enabled``,
   ``disabled``, ``checked``, ``visible``, ``hidden``) — eliminates false failures during
   in-flight login/API redirects.
3. Locator fallback chain + AntD/CJK two-character spaced button auto-healing
   (e.g. ``button:登录`` matching ``登 录`` when primary exact match times out).
4. Zero node binary or ``whart-ui`` CLI upgrade required; self-contained ``runner.mjs``
   is written per case via ``fs.write(0600)`` and cleaned up in ``finally``.
5. Every executed step leaves one JPEG screenshot (WHTEST-2238): a quality ladder for heavy
   pages, a raw CDP capture when the Playwright pipeline times out, retries, and a visible
   ``screenshotError`` on the step when the browser truly cannot produce one — never a
   silent gap.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from wharttest_contracts import ServiceError

# Successful Node.js Playwright runtime probes are cached per (tenant, node) with a TTL
# (J1dwnddM2uDSTswy)：进程级永久缓存会在节点环境损坏（Node 升级 / playwright 包被卸 /
# 浏览器缓存被清）后仍然放行托管 runner，坏一条用例还无法回落旧 whart-ui steps CLI。
# TTL 到期后下一次执行重新探测；托管的托管 runner 失败也会主动失效缓存（见 invalidate）。
# Failed probes are never cached so installing/fixing a node's environment takes effect on
# the next run without restarting the server.
PLAYWRIGHT_PROBE_CACHE_TTL_SECONDS = 300.0
_PLAYWRIGHT_PROBE_CACHE: dict[tuple[str, str], tuple[NodePlaywrightRuntime, float]] = {}

NODE_STEPS_RUNNER_NAME = "node-playwright"


def invalidate_node_playwright_runtime(tenant_id: str, node_id: str) -> None:
    """Drop the cached probe result for one (tenant, node); next run re-probes."""
    _PLAYWRIGHT_PROBE_CACHE.pop((str(tenant_id or ""), str(node_id or "")), None)


@dataclass(frozen=True)
class NodePlaywrightRuntime:
    """Resolved Node.js / Playwright binary hints on an execution node."""

    available: bool
    node_exe: str = ""
    playwright_hint: str = ""
    browser_exe: str = ""


def parse_env_probe_runtime(probe_result: Any) -> NodePlaywrightRuntime:
    """Extract Node.js / Playwright paths from an ``env.probe`` or ``node.envReport`` dict."""
    if not isinstance(probe_result, dict):
        return NodePlaywrightRuntime(available=False)
    node_exe = ""
    has_nodejs = False
    playwright_hint = ""
    browser_exe = ""
    for comp in probe_result.get("components") or []:
        if not isinstance(comp, dict):
            continue
        name = str(comp.get("name") or "").strip().lower()
        status = str(comp.get("status") or "").strip().lower()
        cpath = str(comp.get("path") or "").strip()
        if name == "nodejs" and status == "ok":
            has_nodejs = True
            if cpath:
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
    if not has_nodejs:
        return NodePlaywrightRuntime(available=False)
    return NodePlaywrightRuntime(
        available=True,
        node_exe=node_exe or "node",
        playwright_hint=playwright_hint,
        browser_exe=browser_exe,
    )


async def probe_node_playwright_runtime(
    rt: Any,
    *,
    node: dict[str, Any] | None,
    node_id: str,
    tenant_id: str,
) -> NodePlaywrightRuntime:
    """Detect whether the node can execute the managed Node.js Playwright steps runner.

    Checks ``node["envReport"]`` first (zero extra RPC when the node profile already reports
    ``nodejs: ok``), then falls back to a live ``env.probe`` RPC. Any ``ServiceError`` (such
    as an older node without ``env.probe``) degrades cleanly to ``available=False`` so the
    caller can fall back to legacy ``whart-ui steps`` if available.
    """
    key = (str(tenant_id or ""), str(node_id or ""))
    cached = _PLAYWRIGHT_PROBE_CACHE.get(key)
    if cached is not None:
        # 缓存带 TTL（J1dwnddM2uDSTswy）：到期即重新探测，节点环境损坏后最多一个 TTL 内
        # 自动回落旧 CLI，不再进程级永久有效。
        cached_at = cached[1]
        if time.monotonic() - cached_at < PLAYWRIGHT_PROBE_CACHE_TTL_SECONDS:
            return cached[0]
        _PLAYWRIGHT_PROBE_CACHE.pop(key, None)

    from_profile = parse_env_probe_runtime((node or {}).get("envReport"))
    if from_profile.available:
        _PLAYWRIGHT_PROBE_CACHE[key] = (from_profile, time.monotonic())
        return from_profile

    try:
        probe_res = await rt.node_gateway.call_node(
            node_id,
            "env.probe",
            {},
            tenant_id=tenant_id,
            timeout=20.0,
        )
    except ServiceError:
        return NodePlaywrightRuntime(available=False)

    resolved = parse_env_probe_runtime(probe_res)
    if resolved.available:
        _PLAYWRIGHT_PROBE_CACHE[key] = (resolved, time.monotonic())
    return resolved


# ---------------------------------------------------------------------------
# Step screenshots of the managed runner (WHTEST-2238)
#
# 每个执行过的步骤都必须留一张截图（用例证据的一部分，不再按标记 / 按概率截）。单独成段是为了
# tests/test_ui_steps_node_runner.py 能不起浏览器、拿桩 page 直接执行这段逻辑。
# ---------------------------------------------------------------------------

NODE_STEPS_SHOT_JS = r"""
// ---- step screenshots (WHTEST-2238): every executed step leaves one JPEG shot ----
const SHOT_EXT = '.jpg';
// 超重页面（大图 / 噪点多的画面）逐级降质重截，直到落进产物体积上限。
const SHOT_QUALITIES = [80, 60, 40];
// 产物库（worker store.MAX_ARTIFACT_BYTES）对单张截图的上限是 550 KiB，超限整张拒收；留出余量。
const SHOT_MAX_BYTES = 480 * 1024;
const SHOT_TIMEOUT_MS = 8000;
const SHOT_ATTEMPTS = 3;
const SHOT_RETRY_DELAY_MS = 200;

// Playwright 的截图管线一旦超时过（页面信号等不来），本用例后续步骤直接走 CDP。
let cdpFirst = false;

async function shootWithQualityLadder(take) {
  let image = null;
  for (const quality of SHOT_QUALITIES) {
    image = await take(quality);
    if (image.length <= SHOT_MAX_BYTES) return image;
  }
  return image;
}

async function shootJpeg(page) {
  if (!cdpFirst) {
    try {
      return await shootWithQualityLadder((quality) => page.screenshot({
        type: 'jpeg', quality, fullPage: false, timeout: SHOT_TIMEOUT_MS,
      }));
    } catch {
      // Playwright 截图要等字体 / 渲染帧等页面信号，页面卡住时必然超时；CDP 直接取当前合成帧，
      // 只要渲染进程还活着就能出图。JPEG 而非 PNG：同画面体积只有几分之一，稳定落进产物上限。
      cdpFirst = true;
    }
  }
  const session = await page.context().newCDPSession(page);
  try {
    return await shootWithQualityLadder(async (quality) => {
      const shot = await session.send('Page.captureScreenshot', {
        format: 'jpeg', quality, captureBeyondViewport: false,
      });
      return Buffer.from(String(shot?.data || ''), 'base64');
    });
  } finally {
    try { await session.detach(); } catch {}
  }
}

// 返回空串 = 已落盘；否则返回失败原因（由平台写进步骤结果，绝不静默少一张）。
async function captureStepShot(page, shotsDir, fname) {
  let lastError = '';
  for (let attempt = 1; attempt <= SHOT_ATTEMPTS; attempt += 1) {
    try {
      fs.writeFileSync(path.join(shotsDir, fname), await shootJpeg(page));
      return '';
    } catch (err) {
      lastError = String(err?.message || err).split('\n')[0].slice(0, 200);
    }
    if (attempt < SHOT_ATTEMPTS) {
      await new Promise((resolve) => setTimeout(resolve, SHOT_RETRY_DELAY_MS * attempt));
    }
  }
  return lastError || 'unknown error';
}
"""


# ---------------------------------------------------------------------------
# Self-contained Node.js ESM Playwright steps runner (written to case_dir/runner.mjs)
# ---------------------------------------------------------------------------

NODE_STEPS_RUNNER_MJS = r"""
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';

const configPath = process.argv[2];
if (!configPath) {
  console.error('Missing runner config path');
  process.exit(2);
}

const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
const stepsPath = String(config.stepsPath || '');
const outPath = String(config.outPath || '');
const shotsDir = String(config.shotsDir || '');
const headed = Boolean(config.headed);
const playwrightHint = String(config.playwrightHint || '');
const browserExe = String(config.browserExe || '');
const screenshotMode = String(config.screenshotMode || 'every-step');
// 截图张数上限只是防御值（宿主按单用例最大步骤数下发），不是节省开关。
const maxScreenshots = Math.max(1, Math.min(200, Number(config.maxScreenshots || 100)));
const defaultTimeoutMs = Math.max(2000, Math.min(60_000, Number(config.defaultTimeoutMs || 15_000)));
const allowHostsRaw = Array.isArray(config.allowHosts) ? config.allowHosts : [];

const stepsSpec = JSON.parse(fs.readFileSync(stepsPath, 'utf8'));
const uploadFiles = (config.files && typeof config.files === 'object') ? config.files : {};
const baseUrl = String(config.url || stepsSpec.baseUrl || '').trim();
const variables = { ...(stepsSpec.variables && typeof stepsSpec.variables === 'object' ? stepsSpec.variables : {}) };
const secrets = new Set(
  (Array.isArray(stepsSpec.secrets) ? stepsSpec.secrets : [])
    .map((s) => String(s ?? ''))
    .filter((s) => s.length >= 2),
);
const rawSteps = Array.isArray(stepsSpec.steps) ? stepsSpec.steps : [];

const MASK = '******';
const SENSITIVE_KEY_RE = /(pass|pwd|secret|token|apikey|api_key|auth|cookie|credential|session|private_key)/i;
const SENSITIVE_QUERY_RE = /^(token|access_token|id_token|refresh_token|password|passwd|pwd|secret|api_key|apikey|key|auth|authorization|sig|signature|session|cookie)$/i;
const METADATA_HOSTS = new Set(['169.254.169.254', 'metadata.google.internal', '100.100.100.200']);

// 可视窗口尺寸：launchBrowser 以 --window-size 直接按目标尺寸开窗，newContext 的
// viewport 与它同源（同一常量两处引用，避免数字漂移）。缺了 --window-size 时有头模式
// 会先按 Chromium 默认尺寸开窗、再被 viewport 压小，产生可见的放大放小跳变。
const viewportSize = { width: 1440, height: 900 };
const windowSizeArg = `--window-size=${viewportSize.width},${viewportSize.height}`;

function sweepSecrets(text) {
  let out = String(text ?? '');
  if (!out || secrets.size === 0) return out;
  const sorted = Array.from(secrets).sort((a, b) => b.length - a.length);
  for (const secret of sorted) {
    if (secret && out.includes(secret)) {
      out = out.split(secret).join(MASK);
    }
  }
  return out;
}

function redactUrl(rawUrl) {
  const s = String(rawUrl || '');
  if (!s) return '';
  try {
    const u = new URL(s);
    if (u.username || u.password) {
      u.username = MASK;
      u.password = MASK;
    }
    for (const [k, v] of Array.from(u.searchParams.entries())) {
      if (SENSITIVE_QUERY_RE.test(k) || (v && secrets.has(v))) {
        u.searchParams.set(k, MASK);
      }
    }
    return sweepSecrets(u.toString());
  } catch {
    return sweepSecrets(s);
  }
}

function maskDisplayValue(rawTemplate, renderedVal, fieldHint) {
  const tpl = String(rawTemplate ?? '');
  if (tpl.includes('{{')) {
    const matches = tpl.matchAll(/\{\{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\}\}/g);
    for (const m of matches) {
      if (SENSITIVE_KEY_RE.test(m[1])) return MASK;
    }
  }
  if (SENSITIVE_KEY_RE.test(String(fieldHint || ''))) {
    return renderedVal ? MASK : '';
  }
  return sweepSecrets(renderedVal).slice(0, 500);
}

function normalizeHost(raw) {
  return String(raw || '').trim().toLowerCase().replace(/\.$/, '');
}

const allowedHosts = new Set(allowHostsRaw.map(normalizeHost).filter(Boolean));
if (baseUrl) {
  try {
    const bh = normalizeHost(new URL(baseUrl).hostname);
    if (bh) allowedHosts.add(bh);
  } catch {}
}
// 白名单空表的兜底面：宿主只下发主机名/IP 字面量（CIDR 无法表达被丢弃），此时被测系统
// 自身地址必须仍可访问（提交侧出站预检已按项目策略把关过 baseUrl）。把 baseUrl 并进
// 集合后，空表只剩「仅 baseUrl」这一档，而不是 fail-open 的任意主机（J1dwnddMSVAZmKcc）。

function isHostAllowed(urlStr) {
  let u;
  try {
    u = new URL(urlStr);
  } catch {
    return { ok: false, reason: `非法 URL：${redactUrl(urlStr)}` };
  }
  const scheme = u.protocol.toLowerCase();
  if (scheme === 'about:' || scheme === 'data:' || scheme === 'blob:') {
    return { ok: true, reason: '' };
  }
  if (scheme !== 'http:' && scheme !== 'https:') {
    return { ok: false, reason: `禁止访问非 http/https 协议：${scheme}` };
  }
  const host = normalizeHost(u.hostname);
  if (!host || METADATA_HOSTS.has(host)) {
    return { ok: false, reason: `目标主机禁止访问（元数据保护）：${host || urlStr}` };
  }
  //到这里 allowedHosts 至少含被测系统自身地址（启动期并入 baseUrl）：不再有「空表放行
  // 任意主机」的 fail-open 分支（J1dwnddMSVAZmKcc）。
  if (allowedHosts.size === 0) {
    return { ok: false, reason: '项目未配置出网白名单且未提供被测系统地址，已按 fail-closed 全部拒绝。' };
  }
  for (const entry of allowedHosts) {
    if (entry === host) return { ok: true, reason: '' };
    if (entry.startsWith('*.') && host.endsWith(entry.slice(1)) && host.length > entry.length - 1) {
      return { ok: true, reason: '' };
    }
  }
  return { ok: false, reason: `目标主机 ${host} 不在项目允许出网名单范围内，已拦截。` };
}

function atomicWriteJson(targetPath, obj) {
  fs.mkdirSync(path.dirname(targetPath), { recursive: true });
  const payload = JSON.stringify(obj, null, 2);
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
    '请先在节点页完成 Playwright 环境初始化。',
  );
}

function findCachedChromiumExecutables() {
  const found = [];
  const cacheDirs = new Set();
  if (process.env.PLAYWRIGHT_BROWSERS_PATH && process.env.PLAYWRIGHT_BROWSERS_PATH !== '0') {
    cacheDirs.add(process.env.PLAYWRIGHT_BROWSERS_PATH);
  }
  const home = os.homedir();
  if (home) {
    cacheDirs.add(path.join(home, '.wharttest-node', 'env', 'playwright', 'browsers'));
    cacheDirs.add(path.join(home, '.cache', 'ms-playwright'));
    cacheDirs.add(path.join(home, 'Library', 'Caches', 'ms-playwright'));
    cacheDirs.add(path.join(home, 'AppData', 'Local', 'ms-playwright'));
  }
  if (process.env.LOCALAPPDATA) {
    cacheDirs.add(path.join(process.env.LOCALAPPDATA, 'ms-playwright'));
  }
  const relCandidates = process.platform === 'win32'
    ? [
        ['chrome-win', 'chrome.exe'],
        ['chrome-win64', 'chrome.exe'],
        ['chrome-headless-shell-win64', 'chrome-headless-shell.exe'],
      ]
    : process.platform === 'darwin'
      ? [
          ['chrome-mac', 'Chromium.app', 'Contents', 'MacOS', 'Chromium'],
          ['chrome-mac-arm64', 'Chromium.app', 'Contents', 'MacOS', 'Chromium'],
        ]
      : [
          ['chrome-linux', 'chrome'],
          ['chrome-linux64', 'chrome'],
          ['chrome-headless-shell-linux64', 'chrome-headless-shell'],
        ];

  for (const dir of cacheDirs) {
    if (!dir || !fs.existsSync(dir)) continue;
    let entries;
    try { entries = fs.readdirSync(dir); } catch { continue; }
    entries.sort((a, b) => {
      const aFull = a.startsWith('chromium-') && !a.includes('headless');
      const bFull = b.startsWith('chromium-') && !b.includes('headless');
      if (aFull !== bFull) return aFull ? -1 : 1;
      return b.localeCompare(a);
    });
    for (const entry of entries) {
      if (!entry.startsWith('chromium')) continue;
      for (const rel of relCandidates) {
        const exe = path.join(dir, entry, ...rel);
        if (fs.existsSync(exe)) found.push(exe);
      }
    }
  }
  return Array.from(new Set(found));
}

async function launchBrowser(pw) {
  const headless = !headed;
  const baseArgs = [windowSizeArg, ...(process.platform === 'linux' ? ['--disable-dev-shm-usage'] : [])];
  const attempts = [{ label: 'default', opts: { headless, args: baseArgs } }];
  if (browserExe && fs.existsSync(browserExe)) {
    attempts.push({ label: `probe:${browserExe}`, opts: { headless, args: baseArgs, executablePath: browserExe } });
  }
  for (const cached of findCachedChromiumExecutables()) {
    if (cached !== browserExe) {
      attempts.push({ label: `cache:${cached}`, opts: { headless, args: baseArgs, executablePath: cached } });
    }
  }
  attempts.push({ label: 'channel:chrome', opts: { headless, args: baseArgs, channel: 'chrome' } });
  attempts.push({ label: 'channel:msedge', opts: { headless, args: baseArgs, channel: 'msedge' } });

  const errors = [];
  for (const attempt of attempts) {
    try {
      return await pw.chromium.launch(attempt.opts);
    } catch (err) {
      const msg = String(err?.message || err).split('\n')[0].slice(0, 180);
      errors.push(`${attempt.label}: ${msg}`);
    }
  }
  throw new Error(`无法启动 Chromium 浏览器（已尝试 ${attempts.length} 种方式）：${errors.slice(0, 3).join(' | ')}`);
}

function renderTemplate(text) {
  const raw = String(text ?? '');
  if (!raw || !raw.includes('{{')) return raw;
  return raw.replace(/\{\{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\}\}/g, (full, key) => (
    Object.prototype.hasOwnProperty.call(variables, key) ? String(variables[key]) : full
  ));
}

function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

/**
 * AntD / ElementPlus often insert spaces inside short CJK button labels (e.g. "登 录" for "登录").
 * Build a space-tolerant RegExp for CJK strings as an automatic healing fallback ONLY when the
 * exact primary locator fails.
 */
function buildCjkSpaceTolerantRegex(text) {
  const compact = String(text || '').replace(/\s+/g, '');
  if (compact.length < 2 || compact.length > 8) return null;
  if (!/^[\u4e00-\u9fff]+$/.test(compact)) return null;
  const pattern = compact.split('').map(escapeRegExp).join('\\s*');
  return new RegExp(pattern);
}

function buildLocator(page, locatorSpec) {
  const strategy = String(locatorSpec?.strategy || 'css').toLowerCase();
  const rawValue = renderTemplate(String(locatorSpec?.value || '').trim());
  if (!rawValue) throw new Error('定位器表达式为空。');
  if (strategy === 'css') return page.locator(rawValue);
  if (strategy === 'xpath') {
    return page.locator(rawValue.startsWith('xpath=') ? rawValue : `xpath=${rawValue}`);
  }
  if (strategy === 'testid') return page.getByTestId(rawValue);
  if (strategy === 'text') return page.getByText(rawValue);
  if (strategy === 'text-regex') {
    const rx = buildCjkSpaceTolerantRegex(rawValue);
    return rx ? page.getByText(rx) : page.getByText(rawValue);
  }
  if (strategy === 'label') return page.getByLabel(rawValue);
  if (strategy === 'placeholder') return page.getByPlaceholder(rawValue);
  if (strategy === 'role' || strategy === 'role-regex') {
    const idx = rawValue.indexOf(':');
    if (idx > 0) {
      const roleName = rawValue.slice(0, idx).trim();
      const accName = rawValue.slice(idx + 1).trim();
      if (accName) {
        if (strategy === 'role-regex') {
          const rx = buildCjkSpaceTolerantRegex(accName);
          if (rx) return page.getByRole(roleName, { name: rx });
        }
        return page.getByRole(roleName, { name: accName });
      }
      return page.getByRole(roleName);
    }
    return page.getByRole(rawValue);
  }
  return page.locator(rawValue);
}

function buildLocatorChain(step) {
  const chain = [];
  const seen = new Set();
  const push = (spec, isAutoHeal = false) => {
    if (!spec || typeof spec !== 'object') return;
    const strategy = String(spec.strategy || 'css').trim().toLowerCase();
    const value = String(spec.value || '').trim();
    if (!value) return;
    const key = `${strategy}::${value}`;
    if (seen.has(key)) return;
    seen.add(key);
    chain.push({ strategy, value, _autoHeal: isAutoHeal });
  };

  if (step.locator && typeof step.locator === 'object') {
    push(step.locator, false);
  }
  const fbs = Array.isArray(step.fallbackLocators)
    ? step.fallbackLocators
    : (Array.isArray(step.fallbacks) ? step.fallbacks : []);
  for (const fb of fbs) {
    push(fb, false);
  }

  // Append CJK space-tolerant healing fallback after explicit primary/fallback locators.
  const extras = [];
  for (const item of chain) {
    if (item.strategy === 'role') {
      const rendered = renderTemplate(item.value);
      const idx = rendered.indexOf(':');
      if (idx > 0) {
        const acc = rendered.slice(idx + 1).trim();
        if (buildCjkSpaceTolerantRegex(acc)) {
          extras.push({ strategy: 'role-regex', value: item.value, _reportStrategy: 'role' });
        }
      }
    } else if (item.strategy === 'text') {
      const rendered = renderTemplate(item.value);
      if (buildCjkSpaceTolerantRegex(rendered)) {
        extras.push({ strategy: 'text-regex', value: item.value, _reportStrategy: 'text' });
      }
    }
  }
  for (const ex of extras) {
    const key = `${ex.strategy}::${ex.value}`;
    if (!seen.has(key)) {
      seen.add(key);
      chain.push({ ...ex, _autoHeal: true });
    }
  }
  return chain;
}

function publicLocatorSpec(spec) {
  if (!spec) return null;
  return {
    strategy: String(spec._reportStrategy || spec.strategy || 'css'),
    value: String(spec.value || ''),
  };
}

async function execWithFallback(page, chain, timeoutMs, opFn) {
  if (!chain.length) {
    throw new Error('该步骤需要配置目标元素或定位器。');
  }
  let lastErr = null;
  const total = chain.length;
  for (let idx = 0; idx < total; idx += 1) {
    const spec = chain[idx];
    // Give primary locator generous budget (when fallbacks exist, reserve ~30% for fallbacks).
    let stepTo = timeoutMs;
    if (total > 1) {
      stepTo = idx === 0
        ? Math.max(2500, Math.round(timeoutMs * 0.65))
        : Math.max(1500, Math.min(5000, Math.round((timeoutMs * 0.35) / (total - 1))));
    }
    try {
      const loc = buildLocator(page, spec);
      const res = await opFn(loc, stepTo);
      return { res, usedLocator: publicLocatorSpec(spec), healed: idx > 0 };
    } catch (err) {
      lastErr = err;
      if (idx + 1 >= total) throw err;
    }
  }
  throw lastErr;
}

class AssertionFailure extends Error {
  constructor(message) {
    super(message);
    this.name = 'AssertionFailure';
  }
}

async function pollAssert(timeoutMs, checkFn, intervalMs = 200) {
  const start = Date.now();
  const deadline = start + Math.max(500, timeoutMs);
  let lastFailure = null;
  while (true) {
    const remaining = Math.max(200, deadline - Date.now());
    try {
      const outcome = await checkFn(Math.min(remaining, 2500));
      if (outcome && outcome.ok) {
        return outcome;
      }
      lastFailure = (outcome && outcome.message) ? String(outcome.message) : '断言条件未满足';
    } catch (err) {
      lastFailure = String(err?.message || err);
    }
    const now = Date.now();
    if (now >= deadline) {
      const elapsed = now - start;
      throw new AssertionFailure(`${lastFailure}（已轮询等待 ${elapsed}ms）`);
    }
    await new Promise((r) => setTimeout(r, Math.min(intervalMs, Math.max(20, deadline - now))));
  }
}

async function waitForSpaHydration(page, budgetMs) {
  const maxWait = Math.max(600, Math.min(4000, budgetMs));
  try {
    await page.waitForFunction(
      () => {
        const interactive = document.querySelectorAll(
          'input, button, a[href], textarea, select, [role="button"], [role="textbox"]',
        );
        for (const el of interactive) {
          const r = el.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) return true;
        }
        const txt = (document.body?.innerText || '').trim();
        return txt.length >= 20;
      },
      { timeout: maxWait },
    );
  } catch {}
  await page.waitForTimeout(150);
}

async function settleAfterInteraction(page) {
  try {
    await page.waitForLoadState('domcontentloaded', { timeout: 1500 });
  } catch {}
  await page.waitForTimeout(120);
}
""" + NODE_STEPS_SHOT_JS + r"""

async function captureDomSnapshot(page) {
  try {
    const snap = await page.evaluate(() => {
      const nodes = Array.from(document.querySelectorAll(
        'a[href],button,input,textarea,select,[role="button"],[role="link"],[role="textbox"],[role="tab"],[role="checkbox"],[role="combobox"],[data-testid]',
      ));
      const out = [];
      for (const el of nodes) {
        if (out.length >= 60) break;
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) continue;
        const style = window.getComputedStyle(el);
        if (style.visibility === 'hidden' || style.display === 'none') continue;
        const tag = el.tagName.toLowerCase();
        const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60);
        const attrs = [];
        for (const k of ['id', 'name', 'type', 'role', 'data-testid', 'placeholder', 'aria-label', 'href']) {
          const v = el.getAttribute(k);
          if (v) attrs.push(`${k}=${JSON.stringify(v.slice(0, 60))}`);
        }
        out.push(`<${tag} ${attrs.join(' ')}>${text}</${tag}>`);
      }
      return `URL: ${location.href}\nTITLE: ${document.title}\nELEMENTS:\n${out.join('\n')}`;
    });
    const raw = String(snap || '').slice(0, 4000);
    const nl = raw.indexOf('\n');
    if (nl > 0 && raw.startsWith('URL: ')) {
      return `URL: ${redactUrl(raw.slice(5, nl))}${sweepSecrets(raw.slice(nl))}`;
    }
    return sweepSecrets(raw);
  } catch {
    return '';
  }
}

async function executeOneStep(page, step, stepNo) {
  const t0 = Date.now();
  const action = String(step.action || '').trim();
  const timeoutMs = Math.max(1000, Math.min(60_000, Number(step.timeoutMs || 0) || defaultTimeoutMs));
  const chain = buildLocatorChain(step);
  const rawVal = String(step.value ?? '');
  const renderedVal = renderTemplate(rawVal);
  const renderedExpected = renderTemplate(String(step.expected ?? ''));
  const targetLabel = chain.length ? String(chain[0].value || '') : '';
  const displayVal = maskDisplayValue(rawVal, renderedVal, targetLabel || step.name || rawVal);

  const entry = {
    index: stepNo,
    stepId: String(step.id || ''),
    name: sweepSecrets(String(step.name || '')),
    action,
    target: targetLabel ? sweepSecrets(targetLabel) : null,
    value: displayVal,
    status: 'passed',
    message: '',
    usedLocator: chain.length ? publicLocatorSpec(chain[0]) : null,
    locatorHealed: false,
    screenshot: '',
    screenshotError: '',
    durationMs: 0,
    extracted: null,
    domSnapshot: '',
  };

  if (step.disabled) {
    entry.status = 'skipped';
    entry.message = '步骤已禁用';
    entry.durationMs = Date.now() - t0;
    return entry;
  }

  try {
    let usedLocator = chain.length ? publicLocatorSpec(chain[0]) : null;
    let healed = false;

    if (action === 'goto') {
      let targetUrl = renderedVal;
      if (!targetUrl.startsWith('http://') && !targetUrl.startsWith('https://')) {
        if (!baseUrl) throw new Error('相对路径导航需要项目环境基础地址（baseUrl）。');
        targetUrl = new URL(targetUrl || '/', baseUrl).toString();
      }
      const allowed = isHostAllowed(targetUrl);
      if (!allowed.ok) throw new AssertionFailure(allowed.reason);
      entry.value = redactUrl(targetUrl);
      try {
        await page.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: timeoutMs });
      } catch (err) {
        if (String(err?.message || '').includes('interrupted by another navigation')) {
          await page.waitForTimeout(300);
          await page.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: timeoutMs });
        } else {
          throw err;
        }
      }
      if (String(page.url() || '').startsWith('chrome-error:')) {
        throw new AssertionFailure(`导航失败，页面落在浏览器错误页（${redactUrl(page.url())}）。`);
      }
      await waitForSpaHydration(page, Math.round(timeoutMs / 3));
      entry.message = `已打开 ${redactUrl(page.url())}`;

    } else if (action === 'click') {
      const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().click({ timeout: to }));
      usedLocator = r.usedLocator;
      healed = r.healed;
      await settleAfterInteraction(page);

    } else if (action === 'dblclick') {
      const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().dblclick({ timeout: to }));
      usedLocator = r.usedLocator;
      healed = r.healed;
      await settleAfterInteraction(page);

    } else if (action === 'fill') {
      const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().fill(renderedVal, { timeout: to }));
      usedLocator = r.usedLocator;
      healed = r.healed;

    } else if (action === 'type') {
      const r = await execWithFallback(
        page, chain, timeoutMs, (loc, to) => loc.first().pressSequentially(renderedVal, { timeout: to }),
      );
      usedLocator = r.usedLocator;
      healed = r.healed;

    } else if (action === 'clear') {
      const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().clear({ timeout: to }));
      usedLocator = r.usedLocator;
      healed = r.healed;

    } else if (action === 'upload') {
      const fileId = String(step.fileId || '').trim();
      const fileName = String(step.fileName || 'file').trim() || 'file';
      if (!fileId) throw new AssertionFailure('步骤未选择要上传的文件');
      const saved = uploadFiles[fileId];
      const localPath = typeof saved === 'string' ? saved : String((saved && saved.path) || '');
      if (!localPath) throw new AssertionFailure('节点未收到该步骤的上传文件（文件可能已被删除或不属于当前项目）');
      const r = await execWithFallback(
        page, chain, timeoutMs, (loc, to) => loc.first().setInputFiles(localPath, { timeout: to }),
      );
      usedLocator = r.usedLocator;
      healed = r.healed;
      entry.value = sweepSecrets(fileName).slice(0, 500);
      entry.message = `已上传文件 ${sweepSecrets(fileName)}`;
      await settleAfterInteraction(page);

    } else if (action === 'press') {
      const key = renderedVal || 'Enter';
      if (chain.length) {
        const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().press(key, { timeout: to }));
        usedLocator = r.usedLocator;
        healed = r.healed;
      } else {
        await page.keyboard.press(key);
      }
      if (key.toLowerCase() === 'enter') {
        await settleAfterInteraction(page);
      }

    } else if (action === 'select') {
      const r = await execWithFallback(page, chain, timeoutMs, async (loc, to) => {
        try {
          return await loc.first().selectOption(renderedVal, { timeout: to });
        } catch {
          return await loc.first().selectOption({ label: renderedVal }, { timeout: Math.min(to, 4000) });
        }
      });
      usedLocator = r.usedLocator;
      healed = r.healed;

    } else if (action === 'check') {
      const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().check({ timeout: to }));
      usedLocator = r.usedLocator;
      healed = r.healed;

    } else if (action === 'uncheck') {
      const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().uncheck({ timeout: to }));
      usedLocator = r.usedLocator;
      healed = r.healed;

    } else if (action === 'hover') {
      const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().hover({ timeout: to }));
      usedLocator = r.usedLocator;
      healed = r.healed;

    } else if (action === 'scroll') {
      if (chain.length) {
        const r = await execWithFallback(
          page, chain, timeoutMs, (loc, to) => loc.first().scrollIntoViewIfNeeded({ timeout: to }),
        );
        usedLocator = r.usedLocator;
        healed = r.healed;
      } else {
        const deltaY = /^-?\d+$/.test(renderedVal) ? Number(renderedVal) : 500;
        await page.mouse.wheel(0, deltaY);
      }

    } else if (action === 'wait') {
      if (chain.length) {
        const state = ['visible', 'hidden', 'attached', 'detached'].includes(renderedVal) ? renderedVal : 'visible';
        const r = await execWithFallback(
          page, chain, timeoutMs, (loc, to) => loc.first().waitFor({ state, timeout: to }),
        );
        usedLocator = r.usedLocator;
        healed = r.healed;
        entry.message = `元素已进入 ${state} 状态`;
      } else {
        const ms = Math.max(50, Math.min(30_000, /^\d+$/.test(renderedVal) ? Number(renderedVal) : 1000));
        await page.waitForTimeout(ms);
        entry.message = `等待 ${ms} ms`;
      }

    } else if (action === 'screenshot') {
      entry.message = '已截取当前视口截图';

    } else if (action === 'extract') {
      const src = String(step.extractSource || 'text');
      const varName = String(step.extractVar || '').trim();
      let extractedVal = '';
      if (src === 'url') {
        extractedVal = String(page.url() || '');
      } else if (src === 'title') {
        extractedVal = String((await page.title()) || '');
      } else if (src === 'count') {
        const r = await execWithFallback(page, chain, timeoutMs, (loc) => loc.count());
        extractedVal = String(r.res);
        usedLocator = r.usedLocator;
        healed = r.healed;
      } else if (src === 'value') {
        const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().inputValue({ timeout: to }));
        extractedVal = String(r.res ?? '');
        usedLocator = r.usedLocator;
        healed = r.healed;
      } else if (src === 'attr') {
        const attrName = String(step.attrName || 'href').trim() || 'href';
        const r = await execWithFallback(
          page, chain, timeoutMs, (loc, to) => loc.first().getAttribute(attrName, { timeout: to }),
        );
        extractedVal = String(r.res ?? '');
        usedLocator = r.usedLocator;
        healed = r.healed;
      } else {
        const r = await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().innerText({ timeout: to }));
        extractedVal = String(r.res ?? '').trim();
        usedLocator = r.usedLocator;
        healed = r.healed;
      }
      if (varName) {
        variables[varName] = extractedVal;
        if (SENSITIVE_KEY_RE.test(varName) && extractedVal.length >= 2) {
          secrets.add(extractedVal);
        }
      }
      const shown = SENSITIVE_KEY_RE.test(varName) ? MASK : sweepSecrets(extractedVal);
      entry.extracted = { name: varName, value: shown.slice(0, 300) };
      entry.message = varName ? `已提取 ${varName} = ${shown.slice(0, 120)}` : `已提取内容：${shown.slice(0, 120)}`;

    } else if (action === 'assert') {
      const atype = String(step.assertType || 'visible');
      const expDisplay = sweepSecrets(renderedExpected);
      if (atype === 'urlContains') {
        const out = await pollAssert(timeoutMs, async () => {
          const actual = String(page.url() || '');
          if (actual.includes(renderedExpected)) {
            return { ok: true, message: `URL 包含 ${expDisplay}` };
          }
          return {
            ok: false,
            message: `URL 未包含预期片段：期望包含 "${expDisplay}"，实际为 "${redactUrl(actual)}"`,
          };
        });
        entry.message = out.message;

      } else if (atype === 'urlEquals') {
        const out = await pollAssert(timeoutMs, async () => {
          const actual = String(page.url() || '');
          if (actual === renderedExpected) {
            return { ok: true, message: `URL 等于 ${expDisplay}` };
          }
          return {
            ok: false,
            message: `URL 不匹配：期望 "${expDisplay}"，实际为 "${redactUrl(actual)}"`,
          };
        });
        entry.message = out.message;

      } else if (atype === 'titleContains') {
        const out = await pollAssert(timeoutMs, async () => {
          const actual = String((await page.title()) || '');
          if (actual.includes(renderedExpected)) {
            return { ok: true, message: `页面标题包含 ${expDisplay}` };
          }
          return {
            ok: false,
            message: `页面标题未包含 "${expDisplay}"，实际为 "${sweepSecrets(actual)}"`,
          };
        });
        entry.message = out.message;

      } else if (atype === 'visible') {
        const r = await execWithFallback(
          page, chain, timeoutMs, (loc, to) => loc.first().waitFor({ state: 'visible', timeout: to }),
        );
        usedLocator = r.usedLocator;
        healed = r.healed;

      } else if (atype === 'hidden') {
        const r = await execWithFallback(
          page, chain, timeoutMs, (loc, to) => loc.first().waitFor({ state: 'hidden', timeout: to }),
        );
        usedLocator = r.usedLocator;
        healed = r.healed;

      } else if (atype === 'enabled') {
        const out = await pollAssert(timeoutMs, async (tickTo) => {
          const r = await execWithFallback(page, chain, tickTo, (loc, to) => loc.first().isEnabled({ timeout: to }));
          if (r.res) return { ok: true, usedLocator: r.usedLocator, healed: r.healed };
          return { ok: false, message: '元素当前不可用（disabled）。' };
        });
        usedLocator = out.usedLocator;
        healed = out.healed;

      } else if (atype === 'disabled') {
        const out = await pollAssert(timeoutMs, async (tickTo) => {
          const r = await execWithFallback(page, chain, tickTo, (loc, to) => loc.first().isDisabled({ timeout: to }));
          if (r.res) return { ok: true, usedLocator: r.usedLocator, healed: r.healed };
          return { ok: false, message: '元素当前处于可用状态（未禁用）。' };
        });
        usedLocator = out.usedLocator;
        healed = out.healed;

      } else if (atype === 'checked') {
        const out = await pollAssert(timeoutMs, async (tickTo) => {
          const r = await execWithFallback(page, chain, tickTo, (loc, to) => loc.first().isChecked({ timeout: to }));
          if (r.res) return { ok: true, usedLocator: r.usedLocator, healed: r.healed };
          return { ok: false, message: '复选框/单选框未被选中。' };
        });
        usedLocator = out.usedLocator;
        healed = out.healed;

      } else if (atype === 'textContains' || atype === 'textEquals') {
        const out = await pollAssert(timeoutMs, async (tickTo) => {
          const r = await execWithFallback(page, chain, tickTo, async (loc, to) => {
            const inner = await loc.first().innerText({ timeout: to });
            if (inner && inner.trim()) return inner.trim();
            const tc = await loc.first().textContent({ timeout: Math.min(to, 1000) });
            return String(tc ?? '').trim();
          });
          const actual = String(r.res ?? '').trim();
          const matched = atype === 'textContains' ? actual.includes(renderedExpected) : actual === renderedExpected;
          if (matched) return { ok: true, usedLocator: r.usedLocator, healed: r.healed };
          const actualDisp = sweepSecrets(actual).slice(0, 200);
          return {
            ok: false,
            message: atype === 'textContains'
              ? `文本未包含预期：期望包含 "${expDisplay}"，实际为 "${actualDisp}"`
              : `文本不匹配：期望 "${expDisplay}"，实际为 "${actualDisp}"`,
          };
        });
        usedLocator = out.usedLocator;
        healed = out.healed;

      } else if (atype === 'valueEquals') {
        const out = await pollAssert(timeoutMs, async (tickTo) => {
          const r = await execWithFallback(page, chain, tickTo, (loc, to) => loc.first().inputValue({ timeout: to }));
          const actual = String(r.res ?? '');
          if (actual === renderedExpected) return { ok: true, usedLocator: r.usedLocator, healed: r.healed };
          return {
            ok: false,
            message: `输入值不匹配：期望 "${expDisplay}"，实际为 "${sweepSecrets(actual).slice(0, 200)}"`,
          };
        });
        usedLocator = out.usedLocator;
        healed = out.healed;

      } else if (atype === 'attrEquals') {
        const attrName = String(step.attrName || '').trim() || 'value';
        const out = await pollAssert(timeoutMs, async (tickTo) => {
          const r = await execWithFallback(
            page, chain, tickTo, (loc, to) => loc.first().getAttribute(attrName, { timeout: to }),
          );
          const actual = String(r.res ?? '');
          if (actual === renderedExpected) return { ok: true, usedLocator: r.usedLocator, healed: r.healed };
          return {
            ok: false,
            message: `属性 ${attrName} 不匹配：期望 "${expDisplay}"，实际为 "${sweepSecrets(actual).slice(0, 200)}"`,
          };
        });
        usedLocator = out.usedLocator;
        healed = out.healed;

      } else if (atype === 'countEquals') {
        const expectedN = /^\d+$/.test(renderedExpected) ? Number(renderedExpected) : 1;
        const out = await pollAssert(timeoutMs, async () => {
          if (!chain.length) throw new Error('该步骤需要配置目标元素或定位器。');
          let primaryActual = 0;
          for (let idx = 0; idx < chain.length; idx += 1) {
            const spec = chain[idx];
            const cnt = Number(await buildLocator(page, spec).count());
            if (idx === 0) primaryActual = cnt;
            if (cnt === expectedN && (idx === 0 || expectedN > 0)) {
              return { ok: true, usedLocator: publicLocatorSpec(spec), healed: idx > 0 };
            }
          }
          return {
            ok: false,
            message: `元素数量不匹配：期望 ${expectedN}，实际 ${primaryActual}`,
          };
        });
        usedLocator = out.usedLocator;
        healed = out.healed;

      } else {
        throw new AssertionFailure(`不支持的断言类型：${atype}`);
      }

    } else if (action === 'ai_hint') {
      if (chain.length) {
        const r = renderedVal
          ? await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().fill(renderedVal, { timeout: to }))
          : await execWithFallback(page, chain, timeoutMs, (loc, to) => loc.first().click({ timeout: to }));
        usedLocator = r.usedLocator;
        healed = r.healed;
        entry.message = 'AI 意图步骤已通过定位器执行';
      } else {
        throw new AssertionFailure('该 AI 意图步骤尚未绑定具体定位器，请在执行详情中使用定位修复。');
      }

    } else {
      throw new AssertionFailure(`不支持的步骤动作：${action}`);
    }

    entry.usedLocator = usedLocator;
    entry.locatorHealed = Boolean(healed);
    if (healed && !entry.message) {
      entry.message = '主定位器未命中，已通过备选/自愈定位器执行';
    }
  } catch (err) {
    entry.status = err instanceof AssertionFailure ? 'failed' : 'error';
    const rawMsg = err instanceof AssertionFailure
      ? err.message
      : `${err?.name || 'Error'}: ${err?.message || err}`;
    entry.message = sweepSecrets(rawMsg).slice(0, 1000);
    entry.domSnapshot = await captureDomSnapshot(page);
  } finally {
    entry.durationMs = Math.max(0, Date.now() - t0);
  }
  return entry;
}

async function main() {
  const pw = loadPlaywright();
  const browser = await launchBrowser(pw);
  const stepResults = [];
  const screenshots = [];
  let overallStatus = 'passed';
  let finalUrl = '';

  try {
    if (shotsDir) {
      fs.mkdirSync(shotsDir, { recursive: true });
    }
    const context = await browser.newContext({
      viewport: viewportSize,
      ignoreHTTPSErrors: true,
    });
    // 出网白名单在网络层强制（J1dwnddMVzkii3q2）：Playwright 的 route 拦截浏览器网络栈
    // 发出的每一个请求——document / xhr / fetch / 子资源 / 重定向的每一跳都过同一份判定，
    // 绝不再只拦 document 导航。拦截不区分资源类型，语义与 isHostAllowed 完全一致。
    await context.route('**/*', async (route) => {
      // isHostAllowed 自带协议例外（about/data/blob）与元数据保护判定，这里整份复用：
      // 每一个网络请求（不分资源类型）都必须命中白名单才放行。
      if (!isHostAllowed(route.request().url()).ok) {
        await route.abort('blockedbyclient');
        return;
      }
      await route.continue();
    });
    // WebSocket 握手不走普通请求路由：playwright>=1.48 的 routeWebSocket 可用时同样按
    // 白名单 fail-closed（处理器不调 connectToServer 即阻断）；旧版 Playwright 降级为仅
    // HTTP 出网管控（与基座 outbound_proxy 的 WS 管控口径分层）。
    if (typeof context.routeWebSocket === 'function') {
      await context.routeWebSocket('**/*', (ws) => {
        let wsHost = '';
        try { wsHost = normalizeHost(new URL(ws.url()).hostname); } catch {}
        if (!wsHost || METADATA_HOSTS.has(wsHost) || !isHostAllowed(ws.url()).ok) return;
        ws.connectToServer();
      });
    }
    const page = await context.newPage();
    page.setDefaultTimeout(defaultTimeoutMs);

    // If step 1 is NOT a goto and baseUrl is provided, open baseUrl automatically so
    // legacy cases that omit an initial goto don't start stranded on about:blank.
    const firstActive = rawSteps.find((s) => s && !s.disabled);
    if (firstActive && String(firstActive.action || '').trim() !== 'goto' && baseUrl) {
      const check = isHostAllowed(baseUrl);
      if (check.ok) {
        try {
          await page.goto(baseUrl, { waitUntil: 'domcontentloaded', timeout: defaultTimeoutMs });
          await waitForSpaHydration(page, 3000);
        } catch {}
      }
    }

    let halted = false;
    for (let i = 0; i < rawSteps.length; i += 1) {
      const step = rawSteps[i] || {};
      const stepNo = Number(step.no || (i + 1));
      if (halted) {
        stepResults.push({
          index: stepNo,
          stepId: String(step.id || ''),
          name: sweepSecrets(String(step.name || '')),
          action: String(step.action || ''),
          target: step.locator?.value ? sweepSecrets(String(step.locator.value)) : null,
          value: '',
          status: 'skipped',
          message: '前序步骤失败，本步骤未执行',
          usedLocator: null,
          locatorHealed: false,
          screenshot: '',
          screenshotError: '',
          durationMs: 0,
          extracted: null,
          domSnapshot: '',
        });
        continue;
      }

      const entry = await executeOneStep(page, step, stepNo);
      // every-step：每个执行过的步骤（非 skipped）都截一张；其它模式只给失败步骤、显式截图步骤
      // 与勾了截图标记的步骤截。WHTEST-2238：截不到时把原因记进 screenshotError，由平台在步骤
      // 消息里明示。
      const wantsShot = Boolean(shotsDir) && entry.status !== 'skipped' && screenshots.length < maxScreenshots && (
        screenshotMode === 'every-step'
        || entry.status === 'failed' || entry.status === 'error'
        || entry.action === 'screenshot'
        || Boolean(step.screenshot)
      );
      if (wantsShot) {
        const fname = `step-${String(i + 1).padStart(2, '0')}${SHOT_EXT}`;
        entry.screenshotError = await captureStepShot(page, shotsDir, fname);
        if (!entry.screenshotError) {
          entry.screenshot = fname;
          screenshots.push(fname);
        } else if (entry.action === 'screenshot' && entry.status === 'passed') {
          // 显式「截图」步骤唯一的目的就是出图：截不到即失败，不能报通过。
          entry.status = 'failed';
          entry.message = `截图失败：${entry.screenshotError}`;
        }
      }
      stepResults.push(entry);

      if (entry.status === 'failed' || entry.status === 'error') {
        overallStatus = entry.status;
        if (!step.continueOnFail) {
          halted = true;
        }
      }
    }
    finalUrl = redactUrl(page.url() || '');
    await context.close();
  } finally {
    try { await browser.close(); } catch {}
  }

  const outRecord = {
    runner: 'node-playwright',
    caseId: String(stepsSpec.caseId || ''),
    status: overallStatus,
    finalUrl,
    steps: stepResults,
    screenshots,
  };
  if (outPath) {
    atomicWriteJson(outPath, { results: [outRecord] });
  }
  process.exit(overallStatus === 'passed' ? 0 : 1);
}

main().catch((err) => {
  const msg = sweepSecrets(String(err?.message || err));
  if (outPath) {
    try {
      atomicWriteJson(outPath, {
        results: [
          {
            runner: 'node-playwright',
            caseId: String(stepsSpec.caseId || ''),
            status: 'error',
            finalUrl: '',
            steps: [],
            screenshots: [],
            error: msg,
          },
        ],
      });
    } catch {}
  }
  console.error(msg);
  process.exit(1);
});
"""


__all__ = [
    "NODE_STEPS_RUNNER_MJS",
    "NODE_STEPS_RUNNER_NAME",
    "NODE_STEPS_SHOT_JS",
    "NodePlaywrightRuntime",
    "PLAYWRIGHT_PROBE_CACHE_TTL_SECONDS",
    "_PLAYWRIGHT_PROBE_CACHE",
    "invalidate_node_playwright_runtime",
    "parse_env_probe_runtime",
    "probe_node_playwright_runtime",
]
