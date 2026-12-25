"""Unit & real-Playwright E2E tests for the managed Node.js Playwright steps runner.

Verifies the exact failure class observed in production (UIR-0054: async login redirect
failing immediate `urlContains` assertion), AntD CJK spaced-button healing, delayed SPA
hydration / async text / count / enabled polling, secret redaction, `allowHosts` guard,
`disabled` / `continueOnFail` / failure `domSnapshot`, and `browser_engine._poll_assert`.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from wharttest_server.runtime.ui_steps_node_runner import (
    NODE_STEPS_RUNNER_MJS,
    NODE_STEPS_SHOT_JS,
    NodePlaywrightRuntime,
    parse_env_probe_runtime,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation" / "backend"


def _load_backend_module(name: str) -> Any:
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    mod_name = f"ua_test_{name}"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, BACKEND_DIR / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _has_node_playwright() -> bool:
    if not shutil.which("node"):
        return False
    if shutil.which("whart-ui") or shutil.which("playwright"):
        return True
    env_pw = Path.home() / ".wharttest-node" / "env" / "playwright" / "current" / "node_modules" / "playwright"
    if env_pw.exists():
        return True
    probe = subprocess.run(
        [
            "node",
            "-e",
            "try { require('playwright'); process.exit(0); } catch { try { require('playwright-core'); process.exit(0); } catch { process.exit(1); } }",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return probe.returncode == 0


# ---------------------------------------------------------------------------
# Minimal local async SPA test server (delayed hydration + delayed login API)
# ---------------------------------------------------------------------------

_LOGIN_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>登录 - WHartTest</title></head>
<body>
  <div id="root"></div>
  <script>
    // Simulate SPA hydration delay (300ms after DOMContentLoaded)
    setTimeout(() => {
      document.getElementById('root').innerHTML = `
        <form id="loginForm">
          <input id="loginEmail" placeholder="邮箱" />
          <input id="loginPassword" type="password" placeholder="密码" />
          <button id="submitBtn" type="submit">登 录</button>
        </form>
      `;
      document.getElementById('loginForm').addEventListener('submit', (e) => {
        e.preventDefault();
        const email = document.getElementById('loginEmail').value;
        const pw = document.getElementById('loginPassword').value;
        // Simulate async POST /api/login taking 650ms before SPA navigates to /projects
        setTimeout(() => {
          if (email === 'admin@example.com' && pw === 'SuperSecretPw!') {
            window.location.assign('/projects?token=SecretToken999');
          } else {
            const err = document.createElement('div');
            err.setAttribute('role', 'alert');
            err.textContent = '账号或密码错误';
            document.body.appendChild(err);
          }
        }, 650);
      });
    }, 300);
  </script>
</body>
</html>
"""

_PROJECTS_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>加载中...</title></head>
<body>
  <h1 id="banner">加载中...</h1>
  <button id="createBtn" disabled>新建项目</button>
  <input id="searchInput" data-role="filter" value="" />
  <ul id="projList"></ul>
  <script>
    setTimeout(() => {
      document.title = '项目管理 - WHartTest';
      document.getElementById('banner').textContent = '欢迎回来，管理员';
      document.getElementById('createBtn').disabled = false;
      document.getElementById('projList').innerHTML =
        '<li class="proj-item">Alpha项目</li><li class="proj-item">Beta项目</li><li class="proj-item">Gamma项目</li>';
    }, 500);
  </script>
</body>
</html>
"""


class _SpaHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/", "/login"):
            body = _LOGIN_HTML.encode("utf-8")
        elif path == "/projects":
            body = _PROJECTS_HTML.encode("utf-8")
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def spa_base_url() -> str:
    class _ReusableServer(socketserver.TCPServer):
        allow_reuse_address = True

    server = _ReusableServer(("127.0.0.1", 0), _SpaHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Pure unit tests (no browser required)
# ---------------------------------------------------------------------------


def test_parse_env_probe_runtime_extracts_paths() -> None:
    rt = parse_env_probe_runtime(
        {
            "components": [
                {"name": "nodejs", "status": "ok", "path": "/opt/node/bin/node"},
                {"name": "playwright", "status": "ok", "path": "/opt/pw/bin/playwright"},
            ],
            "browsers": [
                {"kind": "system-chrome", "path": "/usr/bin/google-chrome"},
                {"kind": "playwright-chromium", "path": "/opt/ms-playwright/chrome"},
            ],
        }
    )
    assert rt == NodePlaywrightRuntime(
        available=True,
        node_exe="/opt/node/bin/node",
        playwright_hint="/opt/pw/bin/playwright",
        browser_exe="/opt/ms-playwright/chrome",
    )
    assert parse_env_probe_runtime({"components": [{"name": "nodejs", "status": "missing"}]}).available is False
    assert parse_env_probe_runtime(None).available is False


def test_browser_engine_poll_assert_retries_until_ready() -> None:
    mod = _load_backend_module("browser_engine")
    state = {"url": "http://example.com/login"}

    class _FakePage:
        @property
        def url(self) -> str:
            return state["url"]

        def wait_for_timeout(self, ms: int) -> None:
            time.sleep(ms / 1000.0)

    def _flip() -> None:
        time.sleep(0.25)
        state["url"] = "http://example.com/projects"

    t = threading.Thread(target=_flip, daemon=True)
    t.start()
    page = _FakePage()
    msg = mod._poll_assert(
        page,
        2000,
        lambda _to: (
            (True, "URL 包含 /projects", "")
            if "/projects" in page.url
            else (False, "", f"URL 未包含 /projects，实际 {page.url}")
        ),
        interval_ms=80,
    )
    assert msg == "URL 包含 /projects"

    with pytest.raises(AssertionError) as excinfo:
        mod._poll_assert(
            page,
            500,
            lambda _to: (False, "", "始终不匹配"),
            interval_ms=80,
        )
    assert "始终不匹配" in str(excinfo.value) and "已轮询等待" in str(excinfo.value)


def test_launch_attempts_pin_window_size_to_context_viewport() -> None:
    """有头模式开窗尺寸与 context viewport 同源（本地 win 放大放小跳变的回归）。

    launchBrowser 的每个 launch attempt 都带 baseArgs，其中必须含与 newContext viewport
    同一常量派生的 ``--window-size=1440,900``；否则有头浏览器先按 Chromium 默认尺寸开窗、
    再被 viewport 压到 1440×900，每次启动都有可见的放大放小跳变。
    """
    # viewport 常量唯一声明，两处（launch 参数与 newContext viewport）引用同一来源。
    assert "const viewportSize = { width: 1440, height: 900 };" in NODE_STEPS_RUNNER_MJS
    assert (
        "const windowSizeArg = `--window-size=${viewportSize.width},${viewportSize.height}`;"
        in NODE_STEPS_RUNNER_MJS
    )
    # baseArgs 在全部 launch attempts（default/probe/cache/channel:chrome/msedge）间共享。
    assert (
        "const baseArgs = [windowSizeArg, ..."
        "(process.platform === 'linux' ? ['--disable-dev-shm-usage'] : [])];"
        in NODE_STEPS_RUNNER_MJS
    )
    assert "viewport: viewportSize," in NODE_STEPS_RUNNER_MJS
    assert "viewport: { width: 1440, height: 900 }," not in NODE_STEPS_RUNNER_MJS


# ---------------------------------------------------------------------------
# Every executed step leaves one screenshot (WHTEST-2238)
# ---------------------------------------------------------------------------


def test_every_executed_step_leaves_one_jpeg_shot_source_pins() -> None:
    """每步必留截图的接线钉子：JPEG 而非 PNG、不静默吞失败、上限只是防御值、显式截图步骤截不到即失败。"""
    assert NODE_STEPS_SHOT_JS in NODE_STEPS_RUNNER_MJS
    # PNG 同画面体积是 JPEG 的好几倍，常超产物库 550 KB 上限被整张拒收——这是「有概率没截图」的一层根因。
    assert "type: 'png'" not in NODE_STEPS_RUNNER_MJS
    assert "const SHOT_EXT = '.jpg';" in NODE_STEPS_SHOT_JS
    assert "type: 'jpeg', quality, fullPage: false, timeout: SHOT_TIMEOUT_MS," in NODE_STEPS_SHOT_JS
    # 产物库 worker store.MAX_ARTIFACT_BYTES = 550 KiB：超重页面降质重截，留出余量。
    assert "const SHOT_MAX_BYTES = 480 * 1024;" in NODE_STEPS_SHOT_JS
    assert "const SHOT_QUALITIES = [80, 60, 40];" in NODE_STEPS_SHOT_JS
    # 旧的写法（PNG、6 秒超时、失败 catch {} 静默吞掉）不得回来。
    assert "timeout: 6000" not in NODE_STEPS_RUNNER_MJS
    assert "entry.screenshotError = await captureStepShot(page, shotsDir, fname);" in NODE_STEPS_RUNNER_MJS
    assert (
        "if (!entry.screenshotError) {\n"
        "          entry.screenshot = fname;\n"
        "          screenshots.push(fname);" in NODE_STEPS_RUNNER_MJS
    )
    # every-step：每个非 skipped 的步骤都截，不再以「是否失败 / 是否勾了标记」为条件。
    assert (
        "screenshots.length < maxScreenshots && (\n"
        "        screenshotMode === 'every-step'\n"
        "        || entry.status === 'failed' || entry.status === 'error'\n"
        "        || entry.action === 'screenshot'\n"
        "        || Boolean(step.screenshot)\n"
        "      );" in NODE_STEPS_RUNNER_MJS
    )
    # 宿主按平台最大步数下发上限（步骤用例 ≤ 100 步、goal ≤ 200 步），runner 缺省也覆盖单用例最大步骤数。
    assert "Number(config.maxScreenshots || 100)" in NODE_STEPS_RUNNER_MJS
    assert "Math.min(200, Number(config.maxScreenshots" in NODE_STEPS_RUNNER_MJS
    # 显式「截图」步骤的唯一目的就是出图：截不到即失败。
    assert "entry.action === 'screenshot' && entry.status === 'passed'" in NODE_STEPS_RUNNER_MJS
    # 结果行形状：每条步骤都带 screenshotError（没截到时是原因）。
    assert NODE_STEPS_RUNNER_MJS.count("screenshotError: '',") == 2


def _run_shot_helper(tmp_path: Path, scenario_js: str) -> dict[str, Any]:
    """在 Node 里只执行截图助手这一段（不起浏览器）：page 用场景脚本给的桩。"""
    harness = tmp_path / "shot-helper.mjs"
    harness.write_text(
        "import fs from 'node:fs';\nimport path from 'node:path';\n"
        + NODE_STEPS_SHOT_JS
        + "\nconst shotsDir = process.argv[2];\nfs.mkdirSync(shotsDir, { recursive: true });\n"
        + scenario_js,
        encoding="utf-8",
    )
    proc = subprocess.run(
        ["node", str(harness), str(tmp_path / "shots")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} stdout={proc.stdout}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


_FAKE_PAGE_JS = """
const calls = { playwright: [], cdp: [], detached: 0 };
const page = {
  screenshot: async (opts) => {
    calls.playwright.push(opts.quality);
    return await behaviour.playwright(opts);
  },
  context: () => ({
    newCDPSession: async () => ({
      send: async (method, params) => {
        calls.cdp.push(params.quality);
        return await behaviour.cdp(method, params);
      },
      detach: async () => { calls.detached += 1; },
    }),
  }),
};
"""


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not available in this environment")
def test_capture_step_shot_writes_one_jpeg_on_the_first_attempt(tmp_path: Path) -> None:
    out = _run_shot_helper(
        tmp_path,
        _FAKE_PAGE_JS
        + """
const seen = [];
const behaviour = {
  playwright: async (opts) => { seen.push([opts.type, opts.quality, opts.fullPage, opts.timeout]); return Buffer.from('jpeg-80'); },
  cdp: async () => { throw new Error('cdp must not be used'); },
};
const err = await captureStepShot(page, shotsDir, 'step-01.jpg');
console.log(JSON.stringify({ err, saved: fs.readFileSync(path.join(shotsDir, 'step-01.jpg'), 'utf8'), seen, calls }));
""",
    )
    assert out["err"] == ""
    assert out["saved"] == "jpeg-80"
    assert out["seen"] == [["jpeg", 80, False, 8000]]
    assert out["calls"]["playwright"] == [80] and out["calls"]["cdp"] == []


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not available in this environment")
def test_capture_step_shot_lowers_quality_for_heavy_pages(tmp_path: Path) -> None:
    """超重画面逐级降质重截，直到落进产物上限（550 KB）之下。"""
    out = _run_shot_helper(
        tmp_path,
        _FAKE_PAGE_JS
        + """
const behaviour = {
  playwright: async (opts) => (opts.quality === 80 ? Buffer.alloc(500 * 1024) : Buffer.from(`jpeg-${opts.quality}`)),
  cdp: async () => { throw new Error('cdp must not be used'); },
};
const err = await captureStepShot(page, shotsDir, 'step-02.jpg');
console.log(JSON.stringify({ err, saved: fs.readFileSync(path.join(shotsDir, 'step-02.jpg'), 'utf8'), calls }));
""",
    )
    assert out["err"] == ""
    assert out["saved"] == "jpeg-60"
    assert out["calls"]["playwright"] == [80, 60]


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not available in this environment")
def test_capture_step_shot_falls_back_to_cdp_when_playwright_times_out(tmp_path: Path) -> None:
    """Playwright 截图管线超时（页面信号等不来）时直接走 CDP 取当前帧，之后本用例优先走 CDP。"""
    out = _run_shot_helper(
        tmp_path,
        _FAKE_PAGE_JS
        + """
const behaviour = {
  playwright: async () => { throw new Error('Page.screenshot: Timeout 8000ms exceeded.\\nCall log:'); },
  cdp: async (method, params) => ({ data: Buffer.from(`cdp-${params.quality}-${method}`).toString('base64') }),
};
const first = await captureStepShot(page, shotsDir, 'step-03.jpg');
const second = await captureStepShot(page, shotsDir, 'step-04.jpg');
console.log(JSON.stringify({
  first, second,
  saved: fs.readFileSync(path.join(shotsDir, 'step-03.jpg'), 'utf8'),
  saved2: fs.readFileSync(path.join(shotsDir, 'step-04.jpg'), 'utf8'),
  calls,
}));
""",
    )
    assert out["first"] == "" and out["second"] == ""
    assert out["saved"] == "cdp-80-Page.captureScreenshot" and out["saved2"] == "cdp-80-Page.captureScreenshot"
    # Playwright 只试了一次（失败后本用例不再等它），CDP 会话用完即 detach。
    assert out["calls"]["playwright"] == [80]
    assert out["calls"]["cdp"] == [80, 80] and out["calls"]["detached"] == 2


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not available in this environment")
def test_capture_step_shot_retries_transient_failures(tmp_path: Path) -> None:
    out = _run_shot_helper(
        tmp_path,
        _FAKE_PAGE_JS
        + """
let cdpCalls = 0;
const behaviour = {
  playwright: async () => { throw new Error('Execution context was destroyed'); },
  cdp: async (method, params) => {
    cdpCalls += 1;
    if (cdpCalls < 2) throw new Error('node is closed');
    return { data: Buffer.from(`cdp-${params.quality}`).toString('base64') };
  },
};
const err = await captureStepShot(page, shotsDir, 'step-05.jpg');
console.log(JSON.stringify({ err, cdpCalls, calls }));
""",
    )
    assert out["err"] == ""
    # 第一次两条路都失败，第二次 CDP 成功。
    assert out["cdpCalls"] == 2 and out["calls"]["cdp"] == [80, 80]


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not available in this environment")
def test_capture_step_shot_reports_persistent_failure_instead_of_staying_silent(tmp_path: Path) -> None:
    """两条路都截不到：重试到上限后回原因（首行、截长），不落半截文件，也不抛出打断用例。"""
    out = _run_shot_helper(
        tmp_path,
        _FAKE_PAGE_JS
        + """
const behaviour = {
  playwright: async () => { throw new Error('Page.screenshot: Target page, context or browser has been closed'); },
  cdp: async () => { throw new Error('Session closed. ' + 'x'.repeat(400) + '\\nmore context'); },
};
const err = await captureStepShot(page, shotsDir, 'step-06.jpg');
console.log(JSON.stringify({ err, len: err.length, exists: fs.existsSync(path.join(shotsDir, 'step-06.jpg')), calls }));
""",
    )
    assert out["err"].startswith("Session closed.")
    assert out["len"] <= 200 and "\n" not in out["err"]
    assert out["exists"] is False
    assert out["calls"]["playwright"] == [80] and out["calls"]["cdp"] == [80, 80, 80]


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js not available in this environment")
def test_capture_step_shot_reports_unwritable_directory(tmp_path: Path) -> None:
    """截到了但写不下（节点目录不可写）：同样回原因，不抛出。"""
    out = _run_shot_helper(
        tmp_path,
        _FAKE_PAGE_JS
        + """
const behaviour = {
  playwright: async () => Buffer.from('jpeg-80'),
  cdp: async () => { throw new Error('cdp must not be used'); },
};
const err = await captureStepShot(page, path.join(shotsDir, 'step-01.jpg'), 'step-07.jpg');
console.log(JSON.stringify({ err }));
""",
    )
    assert out["err"] != ""


# ---------------------------------------------------------------------------
# Real Node.js + Playwright + Chromium E2E tests
# ---------------------------------------------------------------------------


def _run_node_steps(
    tmp_path: Path,
    *,
    base_url: str,
    steps_spec: dict[str, Any],
    allow_hosts: list[str] | None = None,
    default_timeout_ms: int = 8000,
    max_screenshots: int = 20,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any], Path]:
    runner_path = tmp_path / "runner.mjs"
    steps_path = tmp_path / "steps.json"
    config_path = tmp_path / "config.json"
    out_path = tmp_path / "out.json"
    shots_dir = tmp_path / "shots"

    runner_path.write_text(NODE_STEPS_RUNNER_MJS, encoding="utf-8")
    steps_path.write_text(json.dumps(steps_spec, ensure_ascii=False), encoding="utf-8")
    config = {
        "stepsPath": str(steps_path),
        "url": base_url,
        "headed": False,
        "outPath": str(out_path),
        "shotsDir": str(shots_dir),
        "allowHosts": allow_hosts or [],
        "screenshotMode": "every-step",
        "maxScreenshots": max_screenshots,
        "defaultTimeoutMs": default_timeout_ms,
    }
    config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run(
        ["node", str(runner_path), str(config_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert out_path.exists(), f"out.json missing; stderr={proc.stderr} stdout={proc.stdout}"
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    return proc, payload["results"][0], shots_dir


@pytest.mark.skipif(not _has_node_playwright(), reason="Node.js Playwright not available in this environment")
def test_e2e_async_login_redirect_and_polling_assertions_without_explicit_wait(
    tmp_path: Path, spa_base_url: str
) -> None:
    """Reproduces UIR-0054 end-to-end: async SPA + 650ms login redirect + AntD spaced button + ZERO waits."""
    steps_spec = {
        "caseId": "case-login-e2e",
        "code": "UIC-E2E-1",
        "name": "管理员异步登录并校验项目页",
        "baseUrl": spa_base_url,
        "variables": {"ADMIN_EMAIL": "admin@example.com", "ADMIN_PASSWORD": "SuperSecretPw!"},
        "secrets": ["SuperSecretPw!", "SecretToken999"],
        "steps": [
            {"id": "s1", "no": 1, "name": "打开登录页", "action": "goto", "value": "/login"},
            {"id": "s2", "no": 2, "name": "输入邮箱", "action": "fill", "locator": {"strategy": "css", "value": "#loginEmail"}, "value": "{{ADMIN_EMAIL}}"},
            {"id": "s3", "no": 3, "name": "输入密码", "action": "fill", "locator": {"strategy": "css", "value": "#loginPassword"}, "value": "{{ADMIN_PASSWORD}}"},
            # AntD renders "登 录" with a space; locator uses "button:登录" -> auto-heals!
            {"id": "s4", "no": 4, "name": "点击登录", "action": "click", "locator": {"strategy": "role", "value": "button:登录"}},
            # NO explicit wait! Redirect takes 650ms -> pollAssert waits automatically!
            {"id": "s5", "no": 5, "name": "断言跳转项目页", "action": "assert", "assertType": "urlContains", "expected": "/projects"},
            {"id": "s6", "no": 6, "name": "断言标题异步更新", "action": "assert", "assertType": "titleContains", "expected": "项目管理"},
            {"id": "s7", "no": 7, "name": "断言欢迎文本异步加载", "action": "assert", "assertType": "textContains", "locator": {"strategy": "css", "value": "#banner"}, "expected": "欢迎回来"},
            {"id": "s8", "no": 8, "name": "断言项目列表数量为3", "action": "assert", "assertType": "countEquals", "locator": {"strategy": "css", "value": ".proj-item"}, "expected": "3"},
            {"id": "s9", "no": 9, "name": "断言新建按钮变为可用", "action": "assert", "assertType": "enabled", "locator": {"strategy": "css", "value": "#createBtn"}},
            {"id": "s10", "no": 10, "name": "提取首个项目名", "action": "extract", "extractSource": "text", "extractVar": "FIRST_PROJ", "locator": {"strategy": "css", "value": ".proj-item"}},
            {"id": "s11", "no": 11, "name": "填入搜索框", "action": "fill", "locator": {"strategy": "css", "value": "#searchInput"}, "value": "{{FIRST_PROJ}}"},
            {"id": "s12", "no": 12, "name": "断言输入框值", "action": "assert", "assertType": "valueEquals", "locator": {"strategy": "css", "value": "#searchInput"}, "expected": "Alpha项目"},
            {"id": "s13", "no": 13, "name": "断言输入框属性", "action": "assert", "assertType": "attrEquals", "attrName": "data-role", "locator": {"strategy": "css", "value": "#searchInput"}, "expected": "filter"},
        ],
    }
    proc, record, shots_dir = _run_node_steps(
        tmp_path,
        base_url=spa_base_url,
        steps_spec=steps_spec,
        allow_hosts=["127.0.0.1"],
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} record={record}"
    assert record["runner"] == "node-playwright"
    assert record["status"] == "passed"
    assert len(record["steps"]) == 13
    assert all(s["status"] == "passed" for s in record["steps"]), record["steps"]
    # AntD CJK spaced button auto-healed cleanly!
    assert record["steps"][3]["locatorHealed"] is True
    # Secrets redacted in finalUrl and password step value!
    assert "SecretToken999" not in record["finalUrl"]
    assert "SuperSecretPw!" not in json.dumps(record, ensure_ascii=False)
    assert record["steps"][2]["value"] == "******"
    assert record["steps"][9]["extracted"] == {"name": "FIRST_PROJ", "value": "Alpha项目"}
    # WHTEST-2238：13 个执行过的步骤 13 张截图——JPEG（不再是体积常超产物上限的 PNG），每张都是合法
    # 图片且落进 480 KB 之内，每一步的结果行都指向自己那一张、没有截图失败标记。
    assert record["screenshots"] == [f"step-{i:02d}.jpg" for i in range(1, 14)]
    assert all(s["screenshot"].endswith(".jpg") and s["screenshotError"] == "" for s in record["steps"])
    assert not list(shots_dir.glob("*.png"))
    for name in record["screenshots"]:
        raw = (shots_dir / name).read_bytes()
        assert raw[:3] == b"\xff\xd8\xff" and len(raw) <= 480 * 1024

    # Verify full mapping through whart_ui_engine.build_node_steps_row!
    whart_mod = _load_backend_module("whart_ui_engine")
    refs = [
        {"artifactId": f"art-{i}", "name": f"shot-{i}.jpg", "srcName": name}
        for i, name in enumerate(record["screenshots"], start=1)
    ]
    row = whart_mod.build_node_steps_row(
        {"id": "case-login-e2e", "code": "UIC-E2E-1", "name": "管理员异步登录"},
        status="passed",
        duration_ms=2500,
        checked_url=spa_base_url,
        headed=False,
        node_name="本地win",
        exit_code=0,
        timed_out=False,
        node_output="",
        record=record,
        record_warning="",
        secrets={"SuperSecretPw!", "SecretToken999"},
        landing_url=spa_base_url,
        screenshot_refs=refs,
    )
    assert row["status"] == "passed"
    assert "Playwright 步骤引擎（Node.js）" in row["message"]
    assert row["steps"][0]["no"] == 1 and row["steps"][0]["action"] == "goto" and row["steps"][0]["name"] == "打开登录页"
    assert row["steps"][3]["locatorHealed"] is True
    # 每一步都有自己那一张截图（第 i 步 → 第 i 张），没有「截图保存失败」注记。
    assert [s["screenshotId"] for s in row["steps"]] == [f"art-{i}" for i in range(1, 14)]
    assert row["screenshotIds"] == [f"art-{i}" for i in range(1, 14)]
    assert all("截图" not in s["message"] for s in row["steps"])


@pytest.mark.skipif(not _has_node_playwright(), reason="Node.js Playwright not available in this environment")
def test_e2e_failure_polls_then_skips_and_captures_dom_snapshot(
    tmp_path: Path, spa_base_url: str
) -> None:
    steps_spec = {
        "caseId": "case-fail-e2e",
        "baseUrl": spa_base_url,
        "variables": {},
        "secrets": [],
        "steps": [
            {"id": "s1", "no": 1, "name": "打开登录页", "action": "goto", "value": "/login"},
            {"id": "s2", "no": 2, "name": "禁用步骤", "action": "wait", "value": "100", "disabled": True},
            {"id": "s3", "no": 3, "name": "必然超时的URL断言", "action": "assert", "assertType": "urlContains", "expected": "/never-matches", "timeoutMs": 1000},
            {"id": "s4", "no": 4, "name": "后续跳过步骤", "action": "screenshot"},
        ],
    }
    proc, record, shots_dir = _run_node_steps(
        tmp_path, base_url=spa_base_url, steps_spec=steps_spec, default_timeout_ms=3000
    )
    assert proc.returncode == 1
    assert record["status"] == "failed"
    assert [s["status"] for s in record["steps"]] == ["passed", "skipped", "failed", "skipped"]
    assert "步骤已禁用" in record["steps"][1]["message"]
    assert "已轮询等待" in record["steps"][2]["message"]
    assert record["steps"][2]["durationMs"] >= 900
    assert record["steps"][2]["domSnapshot"].startswith("URL: ")
    # WHTEST-2238：截图只给执行过的步骤——禁用的第 2 步与被跳过的第 4 步没有；失败的第 3 步照留现场。
    assert sorted(p.name for p in shots_dir.iterdir()) == ["step-01.jpg", "step-03.jpg"]
    assert [s["screenshot"] for s in record["steps"]] == ["step-01.jpg", "", "step-03.jpg", ""]
    assert "前序步骤失败" in record["steps"][3]["message"]


@pytest.mark.skipif(not _has_node_playwright(), reason="Node.js Playwright not available in this environment")
def test_e2e_every_step_leaves_a_shot_beyond_the_old_50_cap(tmp_path: Path, spa_base_url: str) -> None:
    """WHTEST-2238：第 51 步起同样有截图（旧实现单用例截到 50 张就停，后面的步骤全都没有）。"""
    steps = [{"id": "s1", "no": 1, "name": "打开登录页", "action": "goto", "value": "/login"}]
    steps += [
        {"id": f"s{i}", "no": i, "name": f"读标题 {i}", "action": "extract", "extractSource": "title", "extractVar": f"T{i}"}
        for i in range(2, 58)
    ]
    proc, record, shots_dir = _run_node_steps(
        tmp_path,
        base_url=spa_base_url,
        steps_spec={"caseId": "case-many-steps", "baseUrl": spa_base_url, "variables": {}, "secrets": [], "steps": steps},
        allow_hosts=["127.0.0.1"],
        max_screenshots=200,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr} record={record}"
    assert len(record["steps"]) == 57
    assert record["screenshots"] == [f"step-{i:02d}.jpg" for i in range(1, 58)]
    assert len(list(shots_dir.glob("*.jpg"))) == 57


@pytest.mark.skipif(not _has_node_playwright(), reason="Node.js Playwright not available in this environment")
def test_e2e_allow_hosts_blocks_off_whitelist_and_metadata(
    tmp_path: Path, spa_base_url: str
) -> None:
    steps_spec = {
        "caseId": "case-guard-e2e",
        "baseUrl": spa_base_url,
        "variables": {},
        "secrets": [],
        "steps": [
            {"id": "s1", "no": 1, "name": "尝试访问元数据地址", "action": "goto", "value": "http://169.254.169.254/latest/meta-data", "continueOnFail": True},
            {"id": "s2", "no": 2, "name": "尝试访问非白名单主机", "action": "goto", "value": "http://evil.example.com/"},
        ],
    }
    proc, record, _shots_dir = _run_node_steps(
        tmp_path,
        base_url=spa_base_url,
        steps_spec=steps_spec,
        allow_hosts=["127.0.0.1"],
        default_timeout_ms=3000,
    )
    assert proc.returncode == 1
    assert record["status"] == "failed"
    assert record["steps"][0]["status"] == "failed" and "元数据保护" in record["steps"][0]["message"]
    assert record["steps"][1]["status"] == "failed" and "不在项目允许出网名单" in record["steps"][1]["message"]
