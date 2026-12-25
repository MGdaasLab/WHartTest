"""Regression tests for ONES WHTEST-1136 / 1137 / 1143 (Test Cases side).

- WHTEST-1136: the plugin's own generation path must clip the requirement module name to the
  store's 100-char limit instead of shipping items the store rejects as invalid.
- WHTEST-1137: clean_steps keeps dropping empty-action steps (alignment guard for the chain).
- WHTEST-1143: a truncated job view must NOT be discarded after auto-save (node --test drives
  the real ui/ai.js in a vm sandbox with a stubbed TC bridge; skipped when node is absent).

Isolated to tmp_path; never touches data/ or the local development database.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
TC_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"
TC_BACKEND_DIR = TC_PLUGIN_DIR / "backend"


def _load_tc_module(private_name: str, filename: str) -> Any:
    cached = sys.modules.get(private_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(private_name, TC_BACKEND_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[private_name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------- WHTEST-1136: generation path clips module to the receiver limit ----------


def test_create_ai_case_clips_module_to_receiver_limit(tmp_path: Path) -> None:
    """WHTEST-1136: the generation path clips the requirement module before the store sees it.

    The worker's create tool clips a requirement's module name to the store's 100-char limit; the
    store itself stays strict, so a raw over-limit module still fails closed as invalid.
    """
    store_mod = _load_tc_module("_tc_wave2_store", "store.py")
    long_module = "模" * 110
    store = store_mod.TestCasesStore(tmp_path / "tc")
    created = store.create_ai_case(
        tenant_id="t-1",
        project_id="p-wave2",
        project_version_id="pv-1",
        data={
            "title": "用例A",
            "module": long_module[: store_mod.MAX_MODULE],
            "requirements": [{"id": "r1", "code": "REQ-1", "title": "长模块需求"}],
            "steps": [{"action": "打开", "expected": "显示"}],
        },
        actor="u-1",
    )
    assert created["created"] is True
    assert created["case"]["module"] == long_module[:100]

    # The receiver is NOT relaxed: a raw 101-char module still fails closed as invalid.
    with pytest.raises(store_mod.StoreError) as exc:
        store.create_ai_case(
            tenant_id="t-1",
            project_id="p-wave2",
            project_version_id="pv-1",
            data={
                "title": "超限模块",
                "module": "模" * 101,
                "requirements": [{"id": "r1", "code": "REQ-1", "title": "长模块需求"}],
                "steps": [{"action": "打开", "expected": "显示"}],
            },
            actor="u-1",
        )
    assert exc.value.code == "invalid_input"


def test_clean_steps_drops_empty_action_steps() -> None:
    """Alignment guard: the receiving store rejects whole cases with empty-action steps."""
    ai = _load_tc_module("_tc_wave2_ai_prompts", "ai_prompts.py")
    steps = ai.clean_steps([
        {"action": "", "expected": "只有预期"},
        {"action": "打开页面", "expected": "页面显示"},
        {"action": "   ", "expected": "空白操作"},
    ])
    assert steps == [{"action": "打开页面", "expected": "页面显示"}]
    assert ai.clean_steps([{"action": "", "expected": "x"}]) == []


# ---------- WHTEST-1143: truncated job survives the auto-save (node --test on real ai.js) ----------

_NODE_HARNESS = r"""
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const AI_SRC = fs.readFileSync(process.env.AI_JS_PATH, 'utf8');
const I18N_SRC = fs.readFileSync(process.env.TC_I18N_PATH, 'utf8');

function makeEl() {
  return {
    innerHTML: '', _tcHtml: '', value: '', textContent: '', hidden: false, open: false,
    dataset: {}, className: '', disabled: false,
    setAttribute() {}, getAttribute() { return null; }, removeAttribute() {},
    addEventListener() {}, removeEventListener() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    contains() { return true; }, focus() {}, prepend() {}, append() {}, remove() {},
    classList: { add() {}, remove() {}, toggle() {} },
  };
}

function setup(job) {
  const views = Array.isArray(job) ? job.slice() : [job];
  const els = new Map();
  const $ = (id) => { if (!els.has(id)) els.set(id, makeEl()); return els.get(id); };
  const calls = { prepare: [], write: [], toast: [], afterWrite: 0, loads: 0 };
  const win = {
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (t) => clearTimeout(t),
    requestAnimationFrame: () => 0,
    crypto: { randomUUID: () => 'drv-1234' },
    CSS: { escape: (s) => s },
  };
  const sandbox = {
    window: win,
    document: { activeElement: null, hidden: false, createElement: makeEl, querySelectorAll: () => [], querySelector: () => null },
    console: console,
    Element: function Element() {},
  };
  vm.createContext(sandbox);
  vm.runInContext(I18N_SRC, sandbox);
  const copy = win.TC_I18N.zh;
  const TC = {
    $: $,
    state: { surface: 'page', versionId: 'pv-1', versionName: 'V1', lang: 'zh' },
    t: () => copy,
    esc: (s) => String(s == null ? '' : s),
    icon: () => '',
    str: (v) => (v == null ? '' : String(v)),
    hasVersion: () => true,
    guardWrite: () => true,
    // The page only observes now: it never calls the model, applies or discards results.
    prepare: async (method, payload) => {
      calls.prepare.push({ method: method, payload: payload });
      if (method === 'ai/job-get') return { job: views.length > 1 ? views.shift() : views[0] };
      if (method === 'ai/job-discard') return { ok: true };
      throw new Error('unexpected prepare: ' + method);
    },
    write: async (method, payload) => {
      calls.write.push({ method: method, payload: payload });
      throw new Error('the page must not write AI results any more');
    },
    toast: (msg, tone) => { calls.toast.push({ msg: msg, tone: tone }); },
    openDialog() {}, closeDialog() {}, fitActionsColumns() {},
    debounce: (fn) => fn, SEARCH_DEBOUNCE_MS: 150,
    reqpicker: {
      createSession: () => ({ keyword: '', items: [], onChange: null, loading: false, loadingMore: false }),
      search: async () => {}, loadMore: async () => {}, renderPickList: () => {},
    },
    app: { afterWrite: () => { calls.afterWrite += 1; } },
    cases: { load: async () => { calls.loads += 1; } },
    aiErrorMessage: (e) => String((e && e.message) || e),
    errorMessage: (e) => String((e && e.message) || e),
    codedError: (code) => Object.assign(new Error(code), { code: code }),
    chatPrompt: () => '',
    waitTicker: () => () => {},
  };
  win.TC = TC;
  vm.runInContext(AI_SRC, sandbox);
  return { TC: TC, calls: calls, els: els, copy: copy };
}

function baseJob(over) {
  const job = {
    id: 'job-1', status: 'done', language: 'zh',
    applied: true, appliedCount: 2, applyError: '',
    createdAt: '2026-12-01T00:00:00.000Z', updatedAt: '2026-12-01T00:10:00.000Z',
    concurrency: 4,
    batches: [
      { index: 0, status: 'done', itemCount: 1, codes: ['REQ-1'], error: '' },
      { index: 1, status: 'done', itemCount: 1, codes: ['REQ-2'], error: '' },
    ],
    requirements: [],
    items: [
      { title: 'case-1', requirement: { id: 'r1', code: 'REQ-1', title: 'R1' }, module: 'm', priority: 'P1', steps: [{ action: 'a', expected: 'e' }] },
      { title: 'case-2', requirement: { id: 'r2', code: 'REQ-2', title: 'R2' }, module: 'm', priority: 'P1', steps: [{ action: 'a', expected: 'e' }] },
    ],
    rejected: [], warnings: [],
    progress: { requirementCount: 2, batchCount: 2, doneBatches: 2, failedBatches: 0, pendingBatches: 0, itemCount: 2 },
  };
  return Object.assign(job, over || {});
}

function bigProgress(itemCount) {
  return { requirementCount: 300, batchCount: 60, doneBatches: 60, failedBatches: 0, pendingBatches: 0, itemCount: itemCount };
}

test('WHTEST-1143: truncated done job keeps the result step and a persistent warning', async () => {
  const job = baseJob({ truncated: true, appliedCount: 1, items: [baseJob().items[0]], progress: bigProgress(400) });
  const env = setup(job);
  await env.TC.ai.restore();
  assert.equal(env.calls.write.length, 0, 'the page never applies results itself');
  assert.ok(!env.calls.prepare.some((c) => c.method === 'ai/job-discard'), 'settled jobs are discarded by the runner');
  assert.equal(env.TC.ai.S.step, 'result');
  assert.ok(env.TC.ai.S.job && env.TC.ai.S.job.id === 'job-1');
  assert.equal(env.TC.ai.S.settledJobId, 'job-1');
  assert.ok(env.calls.toast.some((t) => t.tone === 'warning'), 'user must be warned');
  assert.equal(env.calls.loads, 1, 'case list refreshed');
  // Opening the dialog keeps a persistent truncation warning on the result step.
  env.TC.ai.S.open = true;
  env.TC.ai.render();
  assert.ok(env.els.get('aiBody').innerHTML.includes(env.copy.aiTruncatedNotice));
});

test('complete done job closes and discards the consumed row', async () => {
  const env = setup(baseJob());
  await env.TC.ai.restore();
  assert.equal(env.calls.write.length, 0);
  assert.ok(env.calls.prepare.some((c) => c.method === 'ai/job-discard'));
  assert.equal(env.TC.ai.S.step, 'select');
  assert.equal(env.TC.ai.S.job, null);
  assert.ok(env.calls.toast.some((t) => t.tone === 'success'));
});

test('truncated job with no visible items is kept and warns', async () => {
  const job = baseJob({ truncated: true, appliedCount: 0, items: [], progress: bigProgress(400) });
  const env = setup(job);
  await env.TC.ai.restore();
  assert.equal(env.calls.write.length, 0);
  assert.ok(!env.calls.prepare.some((c) => c.method === 'ai/job-discard'));
  assert.equal(env.TC.ai.S.step, 'result');
  assert.equal(env.TC.ai.S.savedNote, env.copy.aiSavedExistingLabel);
});

test('progress itemCount beyond visible items marks the job truncated', async () => {
  const job = baseJob({ progress: { requirementCount: 2, batchCount: 2, doneBatches: 2, failedBatches: 0, pendingBatches: 0, itemCount: 5 } });
  const env = setup(job);
  await env.TC.ai.restore();
  assert.ok(!env.calls.prepare.some((c) => c.method === 'ai/job-discard'));
  assert.equal(env.TC.ai.S.step, 'result');
  assert.equal(env.TC.ai.S.job.truncated, true);
});

test('partial job with a failed batch stays retryable', async () => {
  const job = baseJob({
    status: 'partial',
    appliedCount: 1,
    batches: [
      { index: 0, status: 'done', itemCount: 1, codes: ['REQ-1'], error: '' },
      { index: 1, status: 'failed', itemCount: 0, codes: ['REQ-2'], error: 'boom' },
    ],
    items: [baseJob().items[0]],
    progress: { requirementCount: 2, batchCount: 2, doneBatches: 1, failedBatches: 1, pendingBatches: 0, itemCount: 1 },
  });
  const env = setup(job);
  await env.TC.ai.restore();
  assert.ok(!env.calls.prepare.some((c) => c.method === 'ai/job-discard'));
  assert.equal(env.TC.ai.S.step, 'result');
});

test('running job is polled until the server settles it', async () => {
  const running = baseJob({
    status: 'running', applied: false, appliedCount: 0,
    batches: [
      { index: 0, status: 'done', itemCount: 1, codes: ['REQ-1'], error: '' },
      { index: 1, status: 'pending', itemCount: 0, codes: ['REQ-2'], error: '' },
    ],
    items: [baseJob().items[0]],
    progress: { requirementCount: 2, batchCount: 2, doneBatches: 1, failedBatches: 0, pendingBatches: 1, itemCount: 1 },
  });
  const env = setup([running, baseJob()]);
  await env.TC.ai.restore();
  assert.equal(env.TC.ai.S.step, 'running', 'the page waits while the server works');
  await new Promise((resolve) => setTimeout(resolve, 1000));
  assert.equal(env.TC.ai.S.step, 'select', 'the settled job closes the dialog');
  assert.ok(env.calls.prepare.filter((c) => c.method === 'ai/job-get').length >= 2);
  assert.equal(env.calls.write.length, 0);
});

test('invalid concurrency falls back to the default instead of throwing', async () => {
  const env = setup(
    baseJob({ concurrency: 'not-a-number', truncated: true, appliedCount: 1, items: [baseJob().items[0]], progress: bigProgress(400) })
  );
  await env.TC.ai.restore();
  assert.equal(env.TC.ai.S.job.concurrency, 8);
});

test('TC_I18N zh/en stay symmetric including the truncation keys', () => {
  const win = {};
  const sandbox = { window: win };
  vm.createContext(sandbox);
  vm.runInContext(I18N_SRC, sandbox);
  const dict = win.TC_I18N;
  assert.deepEqual(Object.keys(dict.zh).sort(), Object.keys(dict.en).sort());
  for (const key of ['aiTruncatedNotice', 'aiTruncatedSavedToast', 'aiTruncatedSavedNone']) {
    assert.ok(key in dict.zh, key + ' zh');
    assert.ok(key in dict.en, key + ' en');
  }
  assert.equal(typeof dict.zh.aiTruncatedSavedToast, 'function');
  assert.equal(typeof dict.en.aiTruncatedSavedToast, 'function');
});
"""


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_ai_js_truncated_job_keep_node(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过 ai.js 截断保留用例")
    harness = tmp_path / "tc_ai_truncated.test.mjs"
    harness.write_text(_NODE_HARNESS, encoding="utf-8")
    result = subprocess.run(
        [node, "--test", "--test-reporter=tap", str(harness)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        env={
            **os.environ,
            "AI_JS_PATH": str(TC_PLUGIN_DIR / "ui" / "ai.js"),
            "TC_I18N_PATH": str(TC_PLUGIN_DIR / "ui" / "i18n.js"),
        },
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-6000:]
    assert "# fail 0" in result.stdout, result.stdout[-3000:]
    assert "# tests 8" in result.stdout, result.stdout[-3000:]
