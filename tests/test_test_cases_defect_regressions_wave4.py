"""Regression tests for ONES WHTEST-1338 (Test Cases UI).

- WHTEST-1338: after a fully successful AI generation the page closes the dialog and
  discards the settled job row without entering the result step.  That exit is the only
  "settled" path that renders nothing, so "btnAiGenerate" kept the "aria-busy" set while
  the run was in flight and its CSS spinner never stopped.

Pinned as behaviour: "node --test" drives the REAL "ui/i18n.js" / "ui/ai.js" inside a "vm"
sandbox over a small stubbed TC bridge (the same shape as wave2's harness), so the polling
timer, the page state machine and the header button attribute all run through the shipped
code. Skipped when node is absent.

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

const AI_SRC = fs.readFileSync(process.env.AI_JS_PATH, 'utf8');
const I18N_SRC = fs.readFileSync(process.env.TC_I18N_PATH, 'utf8');

/** 最小元素：够 run / restore / render 跑完，并记下 aria-busy 这类属性。 */
function makeEl() {
  const attrs = new Map();
  return {
    innerHTML: '', _tcHtml: '', value: '', textContent: '', hidden: false, open: false,
    dataset: {}, className: '', disabled: false, checked: false, indeterminate: false,
    attrs,
    setAttribute(name, value) { attrs.set(name, String(value)); },
    getAttribute(name) { return attrs.has(name) ? attrs.get(name) : null; },
    removeAttribute(name) { attrs.delete(name); },
    addEventListener() {}, removeEventListener() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    contains() { return true; }, focus() {}, prepend() {}, append() {}, remove() {},
    classList: { add() {}, remove() {}, toggle() {} },
  };
}

/** 观察一次任务：第一次 job-get 回 running（页面开始在跑），之后回落定的 done。 */
function setup() {
  const els = new Map();
  const $ = (id) => { if (!els.has(id)) els.set(id, makeEl()); return els.get(id); };
  const calls = { prepare: [], toast: [], afterWrite: 0, loads: 0, closeDialog: 0 };
  let jobGetCalls = 0;
  const runningJob = {
    id: 'job-1', status: 'running', applied: false, appliedCount: 0, applyError: '',
    concurrency: 4,
    batches: [{ index: 0, status: 'pending', itemCount: 0, codes: ['REQ-1'], error: '' }],
    requirements: [], items: [], rejected: [], warnings: [],
    progress: { requirementCount: 1, batchCount: 1, doneBatches: 0, failedBatches: 0, pendingBatches: 1, itemCount: 0 },
  };
  const doneJob = {
    id: 'job-1', status: 'done', applied: true, appliedCount: 1, applyError: '',
    concurrency: 4,
    batches: [{ index: 0, status: 'done', itemCount: 1, codes: ['REQ-1'], error: '' }],
    requirements: [], rejected: [], warnings: [],
    items: [{ title: 'case-1', requirement: { id: 'r1', code: 'REQ-1', title: 'R1' }, module: 'm', priority: 'P1', steps: [{ action: 'a', expected: 'e' }] }],
    progress: { requirementCount: 1, batchCount: 1, doneBatches: 1, failedBatches: 0, pendingBatches: 0, itemCount: 1 },
  };
  const win = {
    setTimeout: (fn) => setTimeout(fn, 0),
    clearTimeout: (t) => clearTimeout(t),
    requestAnimationFrame: () => 0,
    CSS: { escape: (s) => s },
  };
  const sandbox = {
    window: win,
    document: { hidden: false, activeElement: null, createElement: makeEl, querySelectorAll: () => [], querySelector: () => null },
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
    prioHtml: () => '',
    hasVersion: () => true,
    guardWrite: () => true,
    prepare: async (method, payload) => {
      calls.prepare.push({ method: method, payload: payload });
      if (method === 'ai/job-get') {
        // 恢复 / 打开时的第一读是 running：页头按钮进入转圈；轮询与补拉全量视图都拿 done。
        return { job: jobGetCalls++ === 0 ? runningJob : doneJob };
      }
      if (method === 'ai/job-discard') return { ok: true };
      throw new Error('unexpected prepare: ' + method);
    },
    toast: (msg, tone) => { calls.toast.push({ msg: msg, tone: tone }); },
    openDialog() {}, closeDialog() { calls.closeDialog += 1; }, fitActionsColumns() {},
    debounce: (fn) => fn, SEARCH_DEBOUNCE_MS: 150,
    reqpicker: {
      createSession: () => ({ keyword: '', items: [], onChange: null, loading: false, loadingMore: false }),
      search: async () => {}, loadMore: async () => {}, renderPickList: () => {},
      syncGroupChecks: () => {}, toggleGroup: () => {},
    },
    app: { afterWrite: () => { calls.afterWrite += 1; } },
    cases: { load: async () => { calls.loads += 1; } },
    aiErrorMessage: (e) => String((e && e.message) || e),
    codedError: (code) => Object.assign(new Error(code), { code: code }),
    waitTicker: () => () => {},
  };
  win.TC = TC;
  vm.runInContext(AI_SRC, sandbox);
  return {
    TC: TC,
    calls: calls,
    busy: () => els.get('btnAiGenerate') && els.get('btnAiGenerate').getAttribute('aria-busy'),
  };
}

const flush = async (rounds = 8) => {
  for (let i = 0; i < rounds; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
};

test('WHTEST-1338 dialog open: a fully successful run stops the header spinner', async () => {
  const env = setup();
  await env.TC.ai.openGenerate();
  // 轮询还没跑（定时器在下一轮宏任务）：页头按钮此刻正处于转圈态
  assert.equal(env.TC.ai.S.running, true);
  assert.equal(env.busy(), 'true', 'the header button spins while the server drives the job');

  await flush();
  assert.equal(env.TC.ai.S.step, 'select', 'the success path returns to the picker step');
  assert.equal(env.TC.ai.S.open, false, 'the dialog is closed');
  assert.equal(env.busy(), 'false', 'WHTEST-1338: the spinner must stop once the run is settled');
  assert.ok(env.calls.toast.some((t) => t.tone === 'success'));
  assert.ok(env.calls.prepare.some((c) => c.method === 'ai/job-discard'));
});

test('WHTEST-1338 dialog closed: the background run still clears the header spinner', async () => {
  const env = setup();
  await env.TC.ai.openGenerate();
  assert.equal(env.busy(), 'true');
  // 生成中把弹窗关掉（close 事件只把 S.open 置 false，轮询在后台继续）
  env.TC.ai.S.open = false;
  await flush();
  assert.equal(env.TC.ai.S.running, false);
  assert.equal(env.busy(), 'false', 'WHTEST-1338: closing the dialog must not leave the spinner on');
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
        env={
            **os.environ,
            "AI_JS_PATH": str(TC_PLUGIN_DIR / "ui" / "ai.js"),
            "TC_I18N_PATH": str(TC_PLUGIN_DIR / "ui" / "i18n.js"),
        },
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-8000:]
    assert "# fail 0" in result.stdout, result.stdout[-4000:]
    assert f"# pass {expected_pass}" in result.stdout, result.stdout[-4000:]


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_ai_generate_spinner_clears_when_job_settles_node(tmp_path: Path) -> None:
    """WHTEST-1338: the header button's aria-busy follows the settled run."""
    _run_node(tmp_path, "ai_generate_spinner_whtest1338", "WHTEST-1338", expected_pass=2)
