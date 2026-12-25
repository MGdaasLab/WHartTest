"""Playwright Chromium execution engine & live URL element inspector for WHartTest UI Automation.

Design notes:
- Automatically detects Playwright's installed Chromium OR existing system Chrome/Chromium/Edge
  binaries (e.g. ``/usr/bin/google-chrome``) so enterprise Linux/Windows/macOS hosts work
  immediately without a 150 MB browser download.
- Enforces ``outbound.validate_url`` before navigation, installs a Playwright ``context.route``
  guard for page-initiated requests, and routes the whole browser through a local enforcing
  proxy (``outbound_proxy.py``): Chromium never fires request interception for server-redirect
  hops and ``page.route`` does not match WebSocket handshakes, so the proxy is what makes the
  project outbound allowlist hold for *every* connection — redirects, ``ws://`` / ``wss://``,
  subresources (WHTEST-948 / 1060 / 1061, fail-closed). Refusals are recorded with redacted
  URLs and surfaced in step/case results (WHTEST-1062).
- Supports multi-locator fallback chains (POM primary + fallbacks), captures compressed JPEG
  screenshots directly to the plugin artifact store (never stuffing raw base64 into run JSON),
  and grabs a compact interactive DOM snapshot on step failure for AI diagnosis & locator healing.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import os
import platform
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from typing import Any

from outbound import (
    OutboundAllowlist,
    OutboundBlockLog,
    OutboundError,
    SubrequestGuard,
    parse_allowlist,
    refusal_reason,
    validate_url,
)
from outbound_proxy import enforcing_proxy
from probe_page import build_login_plan, is_login_page
from redact import MASK, is_sensitive_name, mask_step_value, redact_url, sweep_secrets

_TEMPLATE_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.-]{0,63})\s*\}\}")
_MAX_DOM_SNAPSHOT_CHARS = 12_000
_MAX_INSPECT_ELEMENTS = 100

# ---------- AI 实操验证护栏（J1dwnddMVwn11XFR / J1dwnddMFooANxAL） ----------
#
# 删除 / 提交类危险步骤未经显式确认（confirmDestructive=true）一律不在被测系统真实执行：
# AI 生成的候选步骤是不可信输入，验证阶段的语义是对「能否执行」做实操核验，而不是替用户
# 在真实系统里完成一次不可逆操作。关键词命中 step 的 name / locator / value 文本（小写包含）。
# 名单刻意保守：只收不可逆 / 资金 / 审批类动作，普通表单「提交 / 保存」不算（否则常规
# 登录 / 建单流程会被整体误拦）。
DESTRUCTIVE_STEP_HINTS: tuple[str, ...] = (
    # 删除 / 清理类（zh + en）
    "删除", "删掉", "移除", "清除全部", "清空", "批量删除", "注销", "停用", "销毁", "作废", "撤单",
    "delete", "remove", "destroy", "purge", "truncate", "drop table", "clear all", "deactivate",
    # 不可逆提交 / 资金类
    "提交订单", "确认下单", "提交审核", "提交发布", "支付", "付款", "结算", "打款",
    "place order", "submit order", "checkout", "payment", "confirm purchase",
)


def safe_step_no(value: Any, fallback: int = 0) -> int:
    """Best-effort int for a step number; junk like "第二" / "2a" falls back instead of 500.

    步骤 no / passedStepCount / failedStepNo 可能来自模型输出（不可信）：非数字此前直接
    int() 抛 ValueError，整个动作落成通用内部错误；这里统一收口为回退值。
    """
    if isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    if text.isdigit():
        return int(text)
    return fallback


def _step_is_destructive(step: dict[str, Any]) -> bool:
    """True when a step's text hints at a destructive / irreversible action (see hints above)."""
    haystack_parts = [
        str(step.get("name") or ""),
        str(step.get("value") or ""),
        str(step.get("expected") or ""),
    ]
    locator = step.get("locator")
    if isinstance(locator, dict):
        haystack_parts.append(str(locator.get("value") or ""))
    haystack = " ".join(part.lower() for part in haystack_parts if part)
    return any(hint in haystack for hint in DESTRUCTIVE_STEP_HINTS)


def destructive_steps_in(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Public filter: the steps whose text hints at destructive / irreversible actions.

    供对话修复链路（diagnose/parse-repair）复用同一份名单：AI 修改后的用例里新增 / 变更出
    删除 / 支付 / 提交类危险步骤时，自动重跑被护栏拦截（confirmDestructive 护栏不变）。
    """
    return [dict(s) for s in steps if isinstance(s, dict) and _step_is_destructive(s)]


# ---------- per-case Playwright trace retention (failed-case replay) ----------
#
# Every case context runs with tracing enabled (screenshots + DOM snapshots, no sources); a
# successful case discards its trace when the context closes, while a failed / errored case
# (and a cancelled case that already produced one) is stopped into a zip and stored through
# the plugin artifact channel so the runs detail can offer a replay download.
#
# The per-case size backstop is a storage-budget number, not a transport limit any more:
# "artifacts/get" used to return base64 through a single T1 stdio JSON-RPC frame
# (worker.MAX_FRAME_BYTES < 900 KB, mirroring worker.MAX_EXPORT_BYTES), so a trace beyond
# ~600 KB could be stored but never replayed and was dropped with a warning instead. Chunked
# retrieval (artifacts/get offset/limit paging, worker.CHUNK_MAX_BYTES per slice) removes
# that single-frame ceiling, so the cap only bounds how much one failed case may consume in
# the artifact store (WHTEST trace-replay requirement: warn, keep no trace). The 500 MiB
# budget is the user ruling of 2026-12-13; oversized traces are still dropped with a warning.
MAX_TRACE_BYTES = 500 * 1024 * 1024

_SYSTEM_BROWSER_CANDIDATES: dict[str, tuple[str, ...]] = {
    "Linux": (
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
        "/usr/bin/microsoft-edge",
        "/usr/bin/microsoft-edge-stable",
    ),
    "Darwin": (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ),
    "Windows": (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ),
}

_SYSTEM_WHICH_NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "chrome",
)


class EngineError(Exception):
    """Structured browser/Playwright runtime error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------- browser & Playwright discovery ----------


def _scan_playwright_cache_dirs(data_dir: Path | None = None) -> str | None:
    """Look for a Playwright-managed Chromium executable inside known cache directories."""
    roots: list[Path] = []
    env_path = str(os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if env_path and env_path != "0":
        roots.append(Path(env_path))
    if data_dir is not None:
        roots.append(data_dir / "browsers")
    home = Path.home()
    roots.append(home / ".cache" / "ms-playwright")
    # T1 worker often runs with isolated HOME; check standard Linux user cache via /home if readable.
    xdg = str(os.environ.get("XDG_CACHE_HOME") or "").strip()
    if xdg:
        roots.append(Path(xdg) / "ms-playwright")

    exe_patterns = (
        "chromium-*/chrome-linux*/chrome",
        "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
        "chromium-*/chrome-win*/chrome.exe",
        "chromium_headless_shell-*/chrome-linux*/headless_shell",
    )
    for root in roots:
        if not root.is_dir():
            continue
        for pat in exe_patterns:
            matches = sorted(root.glob(pat), reverse=True)
            for candidate in matches:
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
    return None


def find_browser_executable(data_dir: Path | None = None) -> tuple[str | None, str]:
    """Return ``(executable_path, source)`` where source is ``'system' | 'playwright_cache' | 'none'``."""
    # Prefer system Chrome/Chromium first when present (fast, full codec/font support).
    sys_name = platform.system()
    for path_str in _SYSTEM_BROWSER_CANDIDATES.get(sys_name, ()):
        p = Path(path_str)
        if p.is_file() and (sys_name == "Windows" or os.access(p, os.X_OK)):
            return str(p), "system"
    for name in _SYSTEM_WHICH_NAMES:
        found = shutil.which(name)
        if found:
            return found, "system"
    cached = _scan_playwright_cache_dirs(data_dir)
    if cached:
        return cached, "playwright_cache"
    return None, "none"


def probe_engine_status(data_dir: Path | None = None) -> dict[str, Any]:
    """Inspect whether Playwright Python package and a Chromium/Chrome browser are ready."""
    has_pw = importlib.util.find_spec("playwright") is not None
    pw_version = ""
    if has_pw:
        try:
            pw_version = importlib.metadata.version("playwright")
        except importlib.metadata.PackageNotFoundError:
            pw_version = "installed"
    exe_path, source = find_browser_executable(data_dir)
    # If Playwright is installed and manages its own default browser, mark browserReady=True if exe found.
    browser_ready = bool(exe_path)
    ready = bool(has_pw and browser_ready)
    hint = ""
    if not has_pw:
        hint = "Playwright 依赖尚未安装，请在插件中心点击初始化或在运行环境安装 playwright。"
    elif not browser_ready:
        hint = "未检测到本机 Chrome/Chromium 浏览器，请安装系统 Chrome 或在运行环境执行 playwright install chromium。"
    return {
        "ready": ready,
        "playwrightInstalled": has_pw,
        "playwrightVersion": pw_version,
        "browserReady": browser_ready,
        "browserSource": source,
        "browserPath": exe_path or "",
        "hint": hint,
    }


# ---------- template & locator helpers ----------


def env_variables_and_secrets(environment: dict[str, Any] | None) -> tuple[dict[str, str], set[str]]:
    """Extract runtime variable mapping and secret values from an unmasked environment."""
    values: dict[str, str] = {}
    secrets: set[str] = set()
    if not environment:
        return values, secrets
    for item in environment.get("variables") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        val = str(item.get("value") or "")
        values[key] = val
        if item.get("secret") or is_sensitive_name(key):
            if val:
                secrets.add(val)
    return values, secrets


def render_template(text: str, variables: dict[str, str]) -> str:
    """Replace ``{{var}}`` tokens with runtime variable values."""
    if not text or "{{" not in text:
        return text

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        return variables.get(key, match.group(0))

    return _TEMPLATE_RE.sub(_sub, text)


def resolve_locator_chain(
    step: dict[str, Any], element_map: dict[str, dict[str, Any]]
) -> tuple[list[dict[str, str]], str]:
    """Resolve POM reference + fallbacks or inline locator into an ordered locator list + display label."""
    page_id = str(step.get("pageId") or "").strip()
    el_id = str(step.get("elementId") or "").strip()
    if page_id and el_id:
        ref = element_map.get(f"{page_id}:{el_id}")
        if ref:
            chain: list[dict[str, str]] = []
            primary = ref.get("locator")
            if isinstance(primary, dict) and primary.get("value"):
                chain.append({"strategy": str(primary.get("strategy") or "css"), "value": str(primary["value"])})
            for fb in ref.get("fallbacks") or []:
                if isinstance(fb, dict) and fb.get("value"):
                    chain.append({"strategy": str(fb.get("strategy") or "css"), "value": str(fb["value"])})
            label = f"{ref.get('pageName', '')}.{ref.get('name', '')}".strip(".")
            return chain, label
    inline = step.get("locator")
    if isinstance(inline, dict) and str(inline.get("value") or "").strip():
        return [
            {
                "strategy": str(inline.get("strategy") or "css"),
                "value": str(inline["value"]).strip(),
            }
        ], str(inline["value"]).strip()
    return [], ""


def _build_pw_locator(page: Any, locator: dict[str, str], variables: dict[str, str]) -> Any:
    strategy = str(locator.get("strategy") or "css").lower()
    raw_value = render_template(str(locator.get("value") or "").strip(), variables)
    if not raw_value:
        raise ValueError("定位器表达式为空。")
    if strategy == "css":
        return page.locator(raw_value)
    if strategy == "xpath":
        prefix = "" if raw_value.startswith("xpath=") else "xpath="
        return page.locator(f"{prefix}{raw_value}")
    if strategy == "testid":
        return page.get_by_test_id(raw_value)
    if strategy == "text":
        return page.get_by_text(raw_value)
    if strategy == "label":
        return page.get_by_label(raw_value)
    if strategy == "placeholder":
        return page.get_by_placeholder(raw_value)
    if strategy == "role":
        if ":" in raw_value:
            role_name, acc_name = raw_value.split(":", 1)
            role_name = role_name.strip()
            acc_name = acc_name.strip()
            if acc_name:
                return page.get_by_role(role_name, name=acc_name)
            return page.get_by_role(role_name)
        return page.get_by_role(raw_value)
    return page.locator(raw_value)


def _capture_dom_snapshot(page: Any) -> str:
    """Capture a compact text snapshot of visible interactive elements for AI diagnosis & locator healing."""
    script = """() => {
      const nodes = Array.from(document.querySelectorAll(
        'a[href],button,input,textarea,select,[role="button"],[role="link"],[role="textbox"],[role="tab"],[role="checkbox"],[role="combobox"],[data-testid]'
      ));
      const out = [];
      for (const el of nodes) {
        if (out.length >= 60) break;
        const rect = el.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) continue;
        const style = window.getComputedStyle(el);
        if (style.visibility === 'hidden' || style.display === 'none') continue;
        const tag = el.tagName.toLowerCase();
        const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
        const attrs = [];
        for (const k of ['id','name','type','role','data-testid','placeholder','aria-label','href']) {
          const v = el.getAttribute(k);
          if (v) attrs.push(k + '=' + JSON.stringify(v.slice(0, 60)));
        }
        out.push(`<${tag} ${attrs.join(' ')}>${text}</${tag}>`);
      }
      return `URL: ${location.href}\\nTITLE: ${document.title}\\nELEMENTS:\\n` + out.join('\\n');
    }"""
    try:
        snap = str(page.evaluate(script) or "")
        return snap[:_MAX_DOM_SNAPSHOT_CHARS]
    except Exception:  # noqa: BLE001
        return ""


_SNAPSHOT_URL_PREFIX = "URL: "
# Snapshot attributes are rendered as ``k=JSON.stringify(v)``, so their values are double-quoted.
_SNAPSHOT_HREF_RE = re.compile(r'(href=")([^"]*)"')


def _sweep_inspect_value(value: Any, secrets: Collection[str]) -> Any:
    """Recursively mask every known secret inside a scraped value (strings, lists, dicts)."""
    if isinstance(value, str):
        return sweep_secrets(value, secrets)
    if isinstance(value, list):
        return [_sweep_inspect_value(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: _sweep_inspect_value(item, secrets) for key, item in value.items()}
    return value


def _redact_dom_snapshot(snapshot: str, secrets: Collection[str]) -> str:
    """Mask the page URL embedded in a snapshot by sensitive query-param name, then sweep secrets.

    ``sweep_secrets`` only knows the environment's secret values, whereas the ``URL:`` line and
    ``href`` attributes carry ``location.href`` verbatim: a ``?token=`` the environment never saw
    would survive a value-only sweep (WHTEST-952).
    """
    if not snapshot:
        return snapshot
    head, sep, rest = snapshot.partition("\n")
    if head.startswith(_SNAPSHOT_URL_PREFIX):
        head = _SNAPSHOT_URL_PREFIX + redact_url(head[len(_SNAPSHOT_URL_PREFIX) :], secrets)
        snapshot = head + sep + rest
    snapshot = _SNAPSHOT_HREF_RE.sub(
        lambda m: m.group(1) + redact_url(m.group(2), secrets) + '"', snapshot
    )
    return sweep_secrets(snapshot, secrets)


def _take_screenshot(page: Any) -> bytes:
    """Capture a compressed viewport JPEG screenshot (typically 25–100 KB)."""
    try:
        return bytes(page.screenshot(type="jpeg", quality=70, full_page=False, timeout=5000))
    except Exception:  # noqa: BLE001
        return b""


def _install_route_guard(
    context: Any,
    allowlist: OutboundAllowlist,
    block_log: OutboundBlockLog | None = None,
    guard: SubrequestGuard | None = None,
) -> None:
    """Page-initiated request guard: schemes, cloud metadata and off-whitelist targets.

    This is the first enforcement layer (full URLs, page requests only). Server-redirect
    hops and WebSocket handshakes never reach it in Chromium — the enforcing proxy
    (``outbound_proxy.py``, wired at launch) covers those. ``context.route_web_socket`` is
    deliberately NOT used on top of the proxy: closing a paused WebSocket route before
    ``connect_to_server()`` deadlocks the sync Playwright connection when a browser proxy is
    configured (verified on Playwright 1.61 + Chromium), and the proxy already judges every
    ``ws://`` / ``wss://`` CONNECT before any byte leaves the machine.

    ``guard`` is the engine session's shared DNS cache (WHTEST-1063): every context of one
    run and the enforcing proxy judge with the same cached answers. Absent, this context
    keeps a private guard (legacy / test callers).
    """
    guard = guard if guard is not None else SubrequestGuard(allowlist)

    def _handler(route: Any) -> None:
        url = str(route.request.url or "")
        if guard.allows(url):
            route.continue_()
        else:
            if block_log is not None:
                block_log.record(url, reason=refusal_reason(url), source="route")
            route.abort("blockedbyclient")

    context.route("**/*", _handler)


def _compile_allowlist(allowed_targets: OutboundAllowlist | Sequence[str] | None) -> OutboundAllowlist:
    if isinstance(allowed_targets, OutboundAllowlist):
        return allowed_targets
    return parse_allowlist(allowed_targets)


# ---------- Chromium sandbox (WHTEST-963) ----------

_SANDBOX_OVERRIDE_ENV = "WHARTTEST_UI_CHROMIUM_SANDBOX"
_SANDBOX_FAILURE_MARKERS = (
    "sandbox",
    "namespace",
    "no-sandbox",
    "operation not permitted",
    "setuid",
    "zygote",
)


def _read_sysctl(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None


def _chromium_sandbox_enabled() -> bool:
    """Whether the Chromium OS sandbox can run in this environment (WHTEST-963).

    The sandbox is a real defense-in-depth layer when the browser loads untrusted pages, so
    it is enabled wherever the platform supports it: non-root processes on Linux with
    unprivileged user namespaces available, and Windows / macOS. Root containers (the common
    deployment trade-off) and hosts with userns disabled cannot run it — those keep
    ``--no-sandbox`` and the deployment docs say so explicitly.
    ``WHARTTEST_UI_CHROMIUM_SANDBOX=1/0`` forces the choice for operators.
    """
    override = str(os.environ.get(_SANDBOX_OVERRIDE_ENV) or "").strip().lower()
    if override in ("1", "true", "yes", "on"):
        return True
    if override in ("0", "false", "no", "off"):
        return False
    if platform.system() != "Linux":
        return True
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        # Chromium refuses its sandbox under root; --no-sandbox is the documented fallback.
        return False
    if _read_sysctl("/proc/sys/kernel/unprivileged_userns_clone") == "0":
        return False
    max_ns = _read_sysctl("/proc/sys/user/max_user_namespaces")
    if max_ns is not None and max_ns.isdigit() and int(max_ns) <= 0:
        return False
    return True


def _is_sandbox_failure(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _SANDBOX_FAILURE_MARKERS)


def _launch_chromium(
    pw: Any,
    *,
    headless: bool,
    slow_mo_ms: int,
    data_dir: Path | None,
    proxy_server: str | None = None,
    window_size: tuple[int, int] | None = None,
) -> Any:
    if (
        not headless
        and platform.system() == "Linux"
        and not os.environ.get("DISPLAY")
        and not os.environ.get("WAYLAND_DISPLAY")
    ):
        # WHTEST-965: a headed browser on a display-less host dies with an opaque Chromium
        # error; name the actual cause and the fix instead.
        raise EngineError(
            "browser_launch_failed",
            "当前运行环境没有图形显示（DISPLAY / WAYLAND_DISPLAY 均未设置），无法以有头模式启动浏览器；"
            "请改用无头模式（headless）执行。",
        )
    exe_path, _source = find_browser_executable(data_dir)
    # --disable-quic: HTTP/3 / WebTransport must not sidestep the enforcing proxy over UDP.
    base_args = ["--disable-dev-shm-usage", "--disable-gpu", "--disable-quic"]
    launch_args = list(base_args)
    if window_size is not None:
        # 有头模式开窗即为目标视口尺寸：否则 Chromium 以默认尺寸弹窗、随后 new_context
        # 的 viewport 再把窗口压到目标值，用户看到窗口「放大放小」闪烁（t-1207）。
        # 无头模式没有 OS 窗口且 context 的 viewport 恒显式指定，该参数无副作用。
        w, h = window_size
        launch_args.append(f"--window-size={int(w)},{int(h)}")
    sandbox = _chromium_sandbox_enabled()
    kwargs: dict[str, Any] = {
        "headless": headless,
        "args": launch_args if sandbox else ["--no-sandbox", *launch_args],
        "chromium_sandbox": sandbox,
    }
    if slow_mo_ms > 0:
        kwargs["slow_mo"] = slow_mo_ms
    if exe_path:
        kwargs["executable_path"] = exe_path
    if proxy_server:
        # No bypass list: Playwright's default ``<-loopback>`` override keeps even loopback
        # targets on the proxy, so a whitelisted-looking address cannot slip past the guard.
        kwargs["proxy"] = {"server": proxy_server}
    try:
        return pw.chromium.launch(**kwargs)
    except Exception as exc:  # noqa: BLE001
        if sandbox and _is_sandbox_failure(exc):
            # Detection said the sandbox should work but the kernel / container policy refused
            # it. Fall back once to the legacy behavior (never worse than before WHTEST-963)
            # and make the downgrade visible to operators.
            print(
                "[ui-automation] Chromium 沙箱启动失败，本次回退 --no-sandbox；"
                "建议以非特权用户运行 worker 并启用用户命名空间以恢复沙箱隔离。",
                file=sys.stderr,
                flush=True,
            )
            kwargs["chromium_sandbox"] = False
            kwargs["args"] = ["--no-sandbox", *launch_args]
            try:
                return pw.chromium.launch(**kwargs)
            except Exception as retry_exc:  # noqa: BLE001
                raise EngineError(
                    "browser_launch_failed",
                    f"无法启动 Chromium 浏览器：{retry_exc}",
                ) from retry_exc
        raise EngineError(
            "browser_launch_failed",
            f"无法启动 Chromium 浏览器：{exc}",
        ) from exc


# ---------- step execution ----------


def _exec_with_fallback(
    page: Any,
    chain: list[dict[str, str]],
    variables: dict[str, str],
    timeout_ms: int,
    op: Callable[[Any, int], Any],
    *,
    strict_unique: bool = False,
) -> tuple[Any, dict[str, str], bool]:
    """Try primary locator first, then each fallback. Returns ``(result, used_locator, healed)``."""
    if not chain:
        raise ValueError("该步骤需要配置目标元素或定位器。")
    last_exc: Exception | None = None
    for idx, loc_spec in enumerate(chain):
        step_to = timeout_ms if idx == 0 else max(2000, min(timeout_ms, 5000))
        try:
            pw_loc = _build_pw_locator(page, loc_spec, variables)
            if strict_unique:
                count_fn = getattr(pw_loc, "count", None)
                if callable(count_fn):
                    wait_fn = getattr(getattr(pw_loc, "first", None), "wait_for", None)
                    if callable(wait_fn):
                        wait_fn(state="attached", timeout=step_to)
                    matched = count_fn()
                    if isinstance(matched, int) and matched > 1:
                        raise ValueError(
                            f"定位器不唯一（命中 {matched} 个元素）："
                            f"{loc_spec.get('strategy')}={loc_spec.get('value')}；"
                            "请改用带属性约束的完整 css 或更精确的 role / testid / label。"
                        )
            res = op(pw_loc, step_to)
            return res, loc_spec, idx > 0
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if idx + 1 >= len(chain):
                raise
    assert last_exc is not None
    raise last_exc


def _settle_error_page(page: Any) -> None:
    """Wait for Chromium's asynchronous error-page commit after a failed navigation."""
    try:
        page.wait_for_url("chrome-error://**", timeout=3000)
    except Exception:  # noqa: BLE001
        # Not every failure commits an error page; settling is best-effort and must never
        # mask the original navigation error.
        pass


def _goto_with_recovery(page: Any, url: str, timeout_ms: int) -> None:
    """``goto`` with one retry for the error-page commit race (WHTEST-1062).

    After a failed navigation Chromium commits ``chrome-error://`` asynchronously; a goto
    started before that commit lands is rejected as "interrupted by another navigation"
    even though the target itself is reachable. Settling the error page and retrying once
    keeps a blocked hop from poisoning the next navigation.
    """
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception as exc:  # noqa: BLE001
        _settle_error_page(page)
        if "interrupted by another navigation" not in str(exc):
            raise
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)


def _raise_if_error_page(page: Any, block_log: OutboundBlockLog | None, marker: int) -> None:
    """Fail a navigation that left Chromium on its error page (``chrome-error://``).

    Server redirects only ever pass through the enforcing proxy, and the proxy's refusals of
    Chromium's background hosts are kept out of the step feedback on purpose
    (``OutboundBlockLog``) — so the recorded hint can be empty while the navigation still
    failed (WHTEST-1149). The error page itself is the failure; the hint only names the hosts.
    """
    if not str(page.url or "").startswith("chrome-error:"):
        return
    hint = block_log.summary_since(marker) if block_log is not None else ""
    raise OutboundError(
        "target_not_allowed" if hint else "navigation_failed",
        hint or "页面落在浏览器错误页（chrome-error://），导航未成功：目标无法访问或已被出网策略拒绝。",
    )


def _poll_assert(
    page: Any,
    timeout_ms: int,
    check_fn: Callable[[int], tuple[bool, Any, str]],
    interval_ms: int = 200,
) -> Any:
    """Playwright ``expect()``-style auto-polling assertion loop.

    ``check_fn(tick_timeout_ms)`` returns ``(passed, payload, failure_message)``.
    Returns ``payload`` on the first passing tick; otherwise retries every ``interval_ms``
    until ``timeout_ms`` elapses and raises ``AssertionError`` with the latest detail.
    """
    start = time.monotonic()
    deadline = start + max(0.5, timeout_ms / 1000.0)
    last_failure = "断言条件未满足"
    while True:
        remaining_ms = max(200, int((deadline - time.monotonic()) * 1000))
        try:
            ok, payload, fail_msg = check_fn(min(remaining_ms, 2500))
            if ok:
                return payload
            if fail_msg:
                last_failure = fail_msg
        except Exception as exc:  # noqa: BLE001
            last_failure = str(exc) or type(exc).__name__
        now = time.monotonic()
        if now >= deadline:
            elapsed_ms = int((now - start) * 1000)
            raise AssertionError(f"{last_failure}（已轮询等待 {elapsed_ms}ms）")
        sleep_ms = min(interval_ms, max(20, int((deadline - now) * 1000)))
        wait_fn = getattr(page, "wait_for_timeout", None)
        if callable(wait_fn):
            try:
                wait_fn(sleep_ms)
            except Exception:  # noqa: BLE001
                time.sleep(sleep_ms / 1000.0)
        else:
            time.sleep(sleep_ms / 1000.0)


def _run_single_step(
    page: Any,
    step: dict[str, Any],
    *,
    base_url: str,
    variables: dict[str, str],
    secrets: set[str],
    element_map: dict[str, dict[str, Any]],
    default_timeout_ms: int,
    artifact_saver: Callable[[bytes], str],
    allowlist: OutboundAllowlist,
    block_log: OutboundBlockLog | None = None,
    strict_unique_locators: bool = False,
) -> dict[str, Any]:
    t0 = time.monotonic()
    marker = block_log.marker() if block_log is not None else 0
    action = str(step.get("action") or "")
    timeout_ms = int(step.get("timeoutMs") or 0) or default_timeout_ms
    chain, target_label = resolve_locator_chain(step, element_map)
    raw_val = str(step.get("value") or "")
    rendered_val = render_template(raw_val, variables)
    rendered_expected = render_template(str(step.get("expected") or ""), variables)
    display_val = mask_step_value(rendered_val, field_hint=target_label or raw_val, secrets=secrets)
    if raw_val and "{{" in raw_val:
        for var_name in _TEMPLATE_RE.findall(raw_val):
            if is_sensitive_name(var_name):
                display_val = MASK
                break

    result: dict[str, Any] = {
        "stepId": str(step.get("id") or ""),
        "no": safe_step_no(step.get("no")),
        "name": str(step.get("name") or ""),
        "action": action,
        "target": target_label,
        "value": display_val[:500],
        "status": "passed",
        "durationMs": 0,
        "message": "",
        "screenshotId": "",
        "locatorHealed": False,
        "usedLocator": chain[0] if chain else None,
        "extracted": None,
        "domSnapshot": "",
        "blockedRequests": [],
    }

    if step.get("disabled"):
        result["status"] = "skipped"
        result["message"] = "步骤已禁用"
        return result

    try:
        used_loc: dict[str, str] | None = chain[0] if chain else None
        healed = False

        if action == "goto":
            checked = validate_url(
                rendered_val, base_url=base_url, resolve_dns=True, allowed=allowlist
            )
            result["value"] = redact_url(checked.url, secrets)
            _goto_with_recovery(page, checked.url, timeout_ms)
            # A meta/JS redirect — or a server redirect refused by the proxy — can land the page
            # on chrome-error:// after goto already returned: a failed navigation, never a silent
            # pass, with or without a recorded refusal (WHTEST-1062 / 1149).
            _raise_if_error_page(page, block_log, marker)
            result["message"] = f"已打开 {redact_url(page.url, secrets)}"

        elif action == "click":
            _, used_loc, healed = _exec_with_fallback(
                page,
                chain,
                variables,
                timeout_ms,
                lambda loc, to: loc.first.click(timeout=to),
                strict_unique=strict_unique_locators,
            )

        elif action == "dblclick":
            _, used_loc, healed = _exec_with_fallback(
                page,
                chain,
                variables,
                timeout_ms,
                lambda loc, to: loc.first.dblclick(timeout=to),
                strict_unique=strict_unique_locators,
            )

        elif action == "fill":
            _, used_loc, healed = _exec_with_fallback(
                page,
                chain,
                variables,
                timeout_ms,
                lambda loc, to: loc.first.fill(rendered_val, timeout=to),
                strict_unique=strict_unique_locators,
            )

        elif action == "type":
            _, used_loc, healed = _exec_with_fallback(
                page,
                chain,
                variables,
                timeout_ms,
                lambda loc, to: loc.first.press_sequentially(rendered_val, timeout=to),
            )

        elif action == "clear":
            _, used_loc, healed = _exec_with_fallback(
                page, chain, variables, timeout_ms, lambda loc, to: loc.first.clear(timeout=to)
            )

        elif action == "upload":
            # Persisted upload files are materialized on the execution node by the host
            # orchestrator's managed Node.js runner; the in-process AI verifier has no file store.
            raise ValueError("上传文件步骤需要在执行节点的托管 Playwright 引擎中执行。")

        elif action == "press":
            key = rendered_val or "Enter"
            if chain:
                _, used_loc, healed = _exec_with_fallback(
                    page, chain, variables, timeout_ms, lambda loc, to: loc.first.press(key, timeout=to)
                )
            else:
                page.keyboard.press(key)

        elif action == "select":
            _, used_loc, healed = _exec_with_fallback(
                page,
                chain,
                variables,
                timeout_ms,
                lambda loc, to: loc.first.select_option(rendered_val, timeout=to),
            )

        elif action == "check":
            _, used_loc, healed = _exec_with_fallback(
                page, chain, variables, timeout_ms, lambda loc, to: loc.first.check(timeout=to)
            )

        elif action == "uncheck":
            _, used_loc, healed = _exec_with_fallback(
                page, chain, variables, timeout_ms, lambda loc, to: loc.first.uncheck(timeout=to)
            )

        elif action == "hover":
            _, used_loc, healed = _exec_with_fallback(
                page, chain, variables, timeout_ms, lambda loc, to: loc.first.hover(timeout=to)
            )

        elif action == "scroll":
            if chain:
                _, used_loc, healed = _exec_with_fallback(
                    page,
                    chain,
                    variables,
                    timeout_ms,
                    lambda loc, to: loc.first.scroll_into_view_if_needed(timeout=to),
                )
            else:
                delta_y = int(rendered_val) if rendered_val.lstrip("-").isdigit() else 500
                page.mouse.wheel(0, delta_y)

        elif action == "wait":
            if chain:
                wait_state = rendered_val if rendered_val in ("visible", "hidden", "attached", "detached") else "visible"
                _, used_loc, healed = _exec_with_fallback(
                    page,
                    chain,
                    variables,
                    timeout_ms,
                    lambda loc, to: loc.first.wait_for(state=wait_state, timeout=to),
                )
            else:
                ms = max(50, min(30_000, int(rendered_val) if rendered_val.isdigit() else 1000))
                page.wait_for_timeout(ms)
                result["message"] = f"等待 {ms} ms"

        elif action == "screenshot":
            raw_img = _take_screenshot(page)
            if raw_img:
                result["screenshotId"] = artifact_saver(raw_img)
            result["message"] = "已截取当前视口截图"

        elif action == "extract":
            src = str(step.get("extractSource") or "text")
            var_name = str(step.get("extractVar") or "").strip()
            extracted_val = ""
            if src == "url":
                extracted_val = str(page.url or "")
            elif src == "title":
                extracted_val = str(page.title() or "")
            elif src == "count":
                cnt, used_loc, healed = _exec_with_fallback(
                    page, chain, variables, timeout_ms, lambda loc, _to: loc.count()
                )
                extracted_val = str(cnt)
            elif src == "value":
                extracted_val, used_loc, healed = _exec_with_fallback(
                    page, chain, variables, timeout_ms, lambda loc, to: loc.first.input_value(timeout=to)
                )
            elif src == "attr":
                attr_name = str(step.get("attrName") or "").strip() or "href"
                val, used_loc, healed = _exec_with_fallback(
                    page,
                    chain,
                    variables,
                    timeout_ms,
                    lambda loc, to: loc.first.get_attribute(attr_name, timeout=to) or "",
                )
                extracted_val = str(val)
            else:
                val, used_loc, healed = _exec_with_fallback(
                    page, chain, variables, timeout_ms, lambda loc, to: loc.first.inner_text(timeout=to)
                )
                extracted_val = str(val).strip()
            if var_name:
                variables[var_name] = extracted_val
                if is_sensitive_name(var_name) and extracted_val:
                    secrets.add(extracted_val)
            shown = MASK if is_sensitive_name(var_name) else sweep_secrets(extracted_val, secrets)
            result["extracted"] = {"name": var_name, "value": shown[:300]}
            result["message"] = f"已提取 {var_name} = {shown[:120]}"

        elif action == "assert":
            atype = str(step.get("assertType") or "visible")
            exp_display = sweep_secrets(rendered_expected, secrets)
            if atype == "urlContains":
                def _check_url_contains(_to: int) -> tuple[bool, str, str]:
                    actual = str(page.url or "")
                    if rendered_expected in actual:
                        return True, f"URL 包含 {exp_display}", ""
                    return (
                        False,
                        "",
                        f"URL 未包含预期片段：期望包含 {exp_display!r}，实际为 {redact_url(actual, secrets)!r}",
                    )

                result["message"] = _poll_assert(page, timeout_ms, _check_url_contains)
            elif atype == "urlEquals":
                def _check_url_equals(_to: int) -> tuple[bool, str, str]:
                    actual = str(page.url or "")
                    if actual == rendered_expected:
                        return True, f"URL 等于 {exp_display}", ""
                    return (
                        False,
                        "",
                        f"URL 不匹配：期望 {exp_display!r}，实际为 {redact_url(actual, secrets)!r}",
                    )

                result["message"] = _poll_assert(page, timeout_ms, _check_url_equals)
            elif atype == "titleContains":
                def _check_title(_to: int) -> tuple[bool, str, str]:
                    actual = str(page.title() or "")
                    if rendered_expected in actual:
                        return True, f"页面标题包含 {exp_display}", ""
                    return False, "", f"页面标题未包含 {exp_display!r}，实际为 {actual!r}"

                result["message"] = _poll_assert(page, timeout_ms, _check_title)
            elif atype == "visible":
                _, used_loc, healed = _exec_with_fallback(
                    page, chain, variables, timeout_ms, lambda loc, to: loc.first.wait_for(state="visible", timeout=to)
                )
            elif atype == "hidden":
                _, used_loc, healed = _exec_with_fallback(
                    page, chain, variables, timeout_ms, lambda loc, to: loc.first.wait_for(state="hidden", timeout=to)
                )
            elif atype == "enabled":
                def _check_enabled(tick_to: int) -> tuple[bool, Any, str]:
                    ok, uloc, h = _exec_with_fallback(
                        page, chain, variables, tick_to, lambda loc, to: loc.first.is_enabled(timeout=to)
                    )
                    if ok:
                        return True, (uloc, h), ""
                    return False, None, "元素当前不可用（disabled）。"

                used_loc, healed = _poll_assert(page, timeout_ms, _check_enabled)
            elif atype == "disabled":
                def _check_disabled(tick_to: int) -> tuple[bool, Any, str]:
                    ok, uloc, h = _exec_with_fallback(
                        page, chain, variables, tick_to, lambda loc, to: loc.first.is_disabled(timeout=to)
                    )
                    if ok:
                        return True, (uloc, h), ""
                    return False, None, "元素当前处于可用状态（未禁用）。"

                used_loc, healed = _poll_assert(page, timeout_ms, _check_disabled)
            elif atype == "checked":
                def _check_checked(tick_to: int) -> tuple[bool, Any, str]:
                    ok, uloc, h = _exec_with_fallback(
                        page, chain, variables, tick_to, lambda loc, to: loc.first.is_checked(timeout=to)
                    )
                    if ok:
                        return True, (uloc, h), ""
                    return False, None, "复选框/单选框未被选中。"

                used_loc, healed = _poll_assert(page, timeout_ms, _check_checked)
            elif atype in ("textContains", "textEquals"):
                def _check_text(tick_to: int) -> tuple[bool, Any, str]:
                    actual, uloc, h = _exec_with_fallback(
                        page, chain, variables, tick_to, lambda loc, to: loc.first.inner_text(timeout=to)
                    )
                    actual_str = str(actual or "").strip()
                    if atype == "textContains":
                        if rendered_expected in actual_str:
                            return True, (uloc, h), ""
                        return (
                            False,
                            None,
                            f"文本未包含预期：期望包含 {exp_display!r}，实际为 {sweep_secrets(actual_str, secrets)[:200]!r}",
                        )
                    if actual_str == rendered_expected:
                        return True, (uloc, h), ""
                    return (
                        False,
                        None,
                        f"文本不匹配：期望 {exp_display!r}，实际为 {sweep_secrets(actual_str, secrets)[:200]!r}",
                    )

                used_loc, healed = _poll_assert(page, timeout_ms, _check_text)
            elif atype == "valueEquals":
                def _check_value(tick_to: int) -> tuple[bool, Any, str]:
                    actual, uloc, h = _exec_with_fallback(
                        page, chain, variables, tick_to, lambda loc, to: loc.first.input_value(timeout=to)
                    )
                    if str(actual) == rendered_expected:
                        return True, (uloc, h), ""
                    return (
                        False,
                        None,
                        f"输入值不匹配：期望 {exp_display!r}，实际为 {sweep_secrets(str(actual), secrets)[:200]!r}",
                    )

                used_loc, healed = _poll_assert(page, timeout_ms, _check_value)
            elif atype == "attrEquals":
                attr_name = str(step.get("attrName") or "").strip() or "value"

                def _check_attr(tick_to: int) -> tuple[bool, Any, str]:
                    actual, uloc, h = _exec_with_fallback(
                        page,
                        chain,
                        variables,
                        tick_to,
                        lambda loc, to: loc.first.get_attribute(attr_name, timeout=to) or "",
                    )
                    if str(actual) == rendered_expected:
                        return True, (uloc, h), ""
                    return (
                        False,
                        None,
                        f"属性 {attr_name} 不匹配：期望 {exp_display!r}，实际为 {sweep_secrets(str(actual), secrets)[:200]!r}",
                    )

                used_loc, healed = _poll_assert(page, timeout_ms, _check_attr)
            elif atype == "countEquals":
                expected_n = int(rendered_expected) if rendered_expected.isdigit() else 1

                def _check_count(tick_to: int) -> tuple[bool, Any, str]:
                    actual_n, uloc, h = _exec_with_fallback(
                        page, chain, variables, tick_to, lambda loc, _to: loc.count()
                    )
                    if actual_n == expected_n:
                        return True, (uloc, h), ""
                    return False, None, f"元素数量不匹配：期望 {expected_n}，实际 {actual_n}"

                used_loc, healed = _poll_assert(page, timeout_ms, _check_count)

        elif action == "ai_hint":
            # Hybrid step: if a locator was already filled/healed, execute click/fill deterministically;
            # otherwise capture a DOM snapshot so the user can trigger AI smart-locator resolution.
            if chain:
                if rendered_val:
                    _, used_loc, healed = _exec_with_fallback(
                        page, chain, variables, timeout_ms, lambda loc, to: loc.first.fill(rendered_val, timeout=to)
                    )
                else:
                    _, used_loc, healed = _exec_with_fallback(
                        page, chain, variables, timeout_ms, lambda loc, to: loc.first.click(timeout=to)
                    )
                result["message"] = "AI 意图步骤已通过定位器执行"
            else:
                raise ValueError(
                    "该 AI 意图步骤尚未绑定具体定位器，请在执行详情中点击「AI 诊断与定位修复」自动补全定位器。"
                )

        result["usedLocator"] = used_loc
        result["locatorHealed"] = healed
        if healed and not result["message"]:
            result["message"] = "主定位器未命中，已通过备选定位器自动自愈执行"
        if step.get("screenshot") and not result["screenshotId"]:
            raw_img = _take_screenshot(page)
            if raw_img:
                result["screenshotId"] = artifact_saver(raw_img)

    except (OutboundError, AssertionError, ValueError) as exc:
        result["status"] = "failed"
        result["message"] = sweep_secrets(str(exc), secrets)[:1000]
        raw_img = _take_screenshot(page)
        if raw_img:
            result["screenshotId"] = artifact_saver(raw_img)
        result["domSnapshot"] = sweep_secrets(_capture_dom_snapshot(page), secrets)
    except Exception as exc:  # noqa: BLE001
        result["status"] = "error"
        result["message"] = sweep_secrets(f"{type(exc).__name__}: {exc}", secrets)[:1000]
        raw_img = _take_screenshot(page)
        if raw_img:
            result["screenshotId"] = artifact_saver(raw_img)
        result["domSnapshot"] = sweep_secrets(_capture_dom_snapshot(page), secrets)
    finally:
        result["durationMs"] = max(0, int((time.monotonic() - t0) * 1000))
        if block_log is not None:
            # Step-level data; the admin-facing hint is appended to the *case* failure
            # message with the case-wide window, so a block during an earlier step (e.g. a
            # CDN script refused at goto) still explains a later locator timeout.
            result["blockedRequests"] = block_log.blocks_since(marker)
    return result


def _trace_filename(case_code: str) -> str:
    """Name as "trace-<case code>-<UTC stamp>.zip": system code + time only, never case text or URLs."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(case_code or "").strip()) or "case"
    return f"trace-{safe}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.zip"


def _start_case_tracing(context: Any, title: str) -> Any:
    """Start per-case Playwright tracing when the context supports it (best effort).

    Test fakes and older contexts may not expose tracing; tracing failures must never break
    case execution, so any error here silently disables capture for this case.
    """
    tracing = getattr(context, "tracing", None)
    if tracing is None:
        return None
    try:
        tracing.start(screenshots=True, snapshots=True, sources=False, title=title)
        return tracing
    except Exception:  # noqa: BLE001 — trace capture is additive and must not fail the run
        return None


def _stop_case_tracing(
    tracing: Any,
    *,
    keep: bool,
    case_code: str,
    trace_saver: Callable[[Path, str], str] | None,
    secrets: Collection[str] = (),
) -> str:
    """Stop tracing; when kept, persist the zip via trace_saver and return its artifact id.

    WHTEST-1410: the zip is never read fully into engine memory — the size backstop runs on
    ``stat()`` and the saver receives the temp file path, streaming it onto the artifact
    store in chunks. Oversized traces are dropped with a warning (see MAX_TRACE_BYTES):
    storing a trace the download channel can never deliver would only inflate the artifact
    store. Log text carries the case code and sizes only, swept through sweep_secrets like
    every other engine message.
    """
    if tracing is None:
        return ""
    tmp_path: Path | None = None
    try:
        if keep and trace_saver is not None:
            fd, tmp_name = tempfile.mkstemp(prefix="ua-trace-", suffix=".zip")
            os.close(fd)
            tmp_path = Path(tmp_name)
            tracing.stop(path=str(tmp_path))
            size = tmp_path.stat().st_size
            if size > MAX_TRACE_BYTES:
                safe_code = re.sub(r"[^A-Za-z0-9._-]", "_", str(case_code or "").strip()) or "case"
                warning = sweep_secrets(
                    f"[ui-automation] 用例 {safe_code} 的 Playwright trace 超过单用例上限"
                    f"（{size} > {MAX_TRACE_BYTES} 字节），已丢弃；请精简失败用例步骤后重试。",
                    set(secrets),
                )
                print(warning, file=sys.stderr, flush=True)
                return ""
            return trace_saver(tmp_path, _trace_filename(case_code))
        tracing.stop()
        return ""
    except Exception as exc:  # noqa: BLE001 — a trace failure must never fail the case result
        print(
            f"[ui-automation] trace 保存失败（{type(exc).__name__}: {sweep_secrets(str(exc), set(secrets))[:200]}），已跳过。",
            file=sys.stderr,
            flush=True,
        )
        return ""
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def execute_cases_playwright(
    cases: list[dict[str, Any]],
    *,
    environment: dict[str, Any] | None,
    element_map: dict[str, dict[str, Any]],
    artifact_saver: Callable[[bytes], str],
    cancel_event: threading.Event,
    stop_on_fail: bool = False,
    headless_override: bool | None = None,
    data_dir: Path | None = None,
    on_progress: Callable[[list[dict[str, Any]], int, int, int, int], None] | None = None,
    allowed_targets: OutboundAllowlist | Sequence[str] | None = (),
    trace_saver: Callable[[Path, str], str] | None = None,
) -> tuple[str, list[dict[str, Any]], int, int, int, int, str]:
    """Execute one or more UI cases sequentially with real Playwright Chromium.

    ``allowed_targets`` is the project outbound whitelist (WHTEST-948) as injected by the host
    when the run started; absent or empty denies every navigation target and subrequest.

    ``trace_saver`` (optional) receives ``(zip_bytes, filename)`` for each case whose Playwright
    trace should be kept: failed / errored cases, and a cancelled case whose steps already ran.
    Successful cases discard their trace with the context; without a saver traces are still
    started (per-case title) and then simply dropped when the context closes.
    """
    status_info = probe_engine_status(data_dir)
    if not status_info["playwrightInstalled"]:
        raise EngineError("playwright_missing", status_info["hint"])
    if not status_info["browserReady"]:
        raise EngineError("browser_missing", status_info["hint"])
    allowlist = _compile_allowlist(allowed_targets)

    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    base_url = str((environment or {}).get("baseUrl") or "").strip()
    default_timeout_ms = int((environment or {}).get("timeoutMs") or 15000)
    vp_w = int((environment or {}).get("viewportWidth") or 1440)
    vp_h = int((environment or {}).get("viewportHeight") or 900)
    slow_mo_ms = int((environment or {}).get("slowMoMs") or 0)
    ignore_tls = bool((environment or {}).get("ignoreHttpsErrors"))
    headless = bool((environment or {}).get("headless", True)) if headless_override is None else headless_override

    shared_vars, secrets = env_variables_and_secrets(environment)
    block_log = OutboundBlockLog(secrets)
    # One DNS cache for the whole execution (WHTEST-1063): every case context's route guard
    # and the enforcing proxy share it, so an unreachable third-party host is resolved (and
    # refused) once per execution, not once per context or per resource.
    guard = SubrequestGuard(allowlist)
    results: list[dict[str, Any]] = []
    passed = failed = error = skipped = 0
    cancelled = False
    halted = False

    # The enforcing proxy lives exactly as long as the browser: every connection (redirect
    # hops, WebSocket CONNECTs, subresources) is judged before it leaves the machine.
    with sync_playwright() as pw, enforcing_proxy(allowlist, block_log, guard) as proxy_url:
        browser = _launch_chromium(
            pw,
            headless=headless,
            slow_mo_ms=slow_mo_ms,
            data_dir=data_dir,
            proxy_server=proxy_url,
            window_size=(vp_w, vp_h),
        )
        try:
            for case in cases:
                if cancel_event.is_set():
                    cancelled = True
                    skipped += 1
                    results.append(
                        {
                            "caseId": case["id"],
                            "code": case["code"],
                            "name": case["name"],
                            "status": "skipped",
                            "durationMs": 0,
                            "message": "执行已取消",
                            "steps": [],
                            "lastUrl": "",
                            "screenshotId": "",
                            "traceArtifactId": "",
                            "blockedRequests": [],
                        }
                    )
                    continue
                if halted:
                    skipped += 1
                    results.append(
                        {
                            "caseId": case["id"],
                            "code": case["code"],
                            "name": case["name"],
                            "status": "skipped",
                            "durationMs": 0,
                            "message": "前置用例失败（套件已开启失败即停）",
                            "steps": [],
                            "lastUrl": "",
                            "screenshotId": "",
                            "traceArtifactId": "",
                            "blockedRequests": [],
                        }
                    )
                    continue

                case_t0 = time.monotonic()
                context = browser.new_context(
                    viewport={"width": vp_w, "height": vp_h},
                    ignore_https_errors=ignore_tls,
                )
                _install_route_guard(context, allowlist, block_log, guard)
                # 失败留痕：context 一建好就开启该用例的 Playwright tracing（截图 + DOM 快照、
                # 不采集源码，标题带用例名）；结束时机见 finally——成功默认丢弃避免膨胀。
                tracing = _start_case_tracing(context, str(case.get("name") or case["code"]))
                page = context.new_page()
                page.set_default_timeout(default_timeout_ms)
                case_marker = block_log.marker()
                step_results: list[dict[str, Any]] = []
                case_status = "passed"
                case_msg = ""
                last_shot = ""
                last_url = ""
                case_blocks: list[dict[str, Any]] = []
                trace_art_id = ""
                try:
                    for step in case.get("steps") or []:
                        if cancel_event.is_set():
                            cancelled = True
                            case_status = "skipped"
                            case_msg = "执行已取消"
                            break
                        sres = _run_single_step(
                            page,
                            step,
                            base_url=base_url,
                            variables=shared_vars,
                            secrets=secrets,
                            element_map=element_map,
                            default_timeout_ms=default_timeout_ms,
                            artifact_saver=artifact_saver,
                            allowlist=allowlist,
                            block_log=block_log,
                        )
                        step_results.append(sres)
                        if sres.get("screenshotId"):
                            last_shot = str(sres["screenshotId"])
                        if sres["status"] in ("failed", "error"):
                            case_status = sres["status"]
                            case_msg = str(sres.get("message") or "")
                            if not step.get("continueOnFail"):
                                break
                    last_url = redact_url(str(page.url or ""), secrets)
                    case_blocks = block_log.blocks_since(case_marker)
                    if case_blocks and case_status in ("failed", "error"):
                        hint = block_log.summary_since(case_marker)
                        # A chrome-error goto already carries the hint in its message; do not double it.
                        if hint and "被出网白名单拦截" not in case_msg:
                            case_msg = f"{case_msg}；{hint}" if case_msg else hint
                finally:
                    # 失败 / 错误必存；执行取消时已生成的 trace 尽力保存；成功默认丢弃。
                    # tracing.stop 必须先于 context.close（stop 属于 context 的活动状态）。
                    keep_trace = (
                        trace_saver is not None
                        and (case_status in ("failed", "error") or cancel_event.is_set())
                    )
                    trace_art_id = _stop_case_tracing(
                        tracing,
                        keep=keep_trace,
                        case_code=str(case["code"]),
                        trace_saver=trace_saver,
                        secrets=secrets,
                    )
                    try:
                        context.close()
                    except Exception:  # noqa: BLE001
                        pass

                if case_status == "passed":
                    passed += 1
                elif case_status == "failed":
                    failed += 1
                    if stop_on_fail:
                        halted = True
                elif case_status == "error":
                    error += 1
                    if stop_on_fail:
                        halted = True
                else:
                    skipped += 1

                results.append(
                    {
                        "caseId": case["id"],
                        "code": case["code"],
                        "name": case["name"],
                        "status": case_status,
                        "durationMs": max(0, int((time.monotonic() - case_t0) * 1000)),
                        "message": case_msg,
                        "steps": step_results,
                        "lastUrl": last_url,
                        "screenshotId": last_shot,
                        "traceArtifactId": trace_art_id,
                        "blockedRequests": case_blocks,
                    }
                )
                if on_progress is not None:
                    on_progress(results, passed, failed, error, skipped)
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass

    final_status = "cancelled" if cancelled else "done"
    return final_status, results, passed, failed, error, skipped, ("执行已取消" if cancelled else "")


# ---------- live URL element inspector ----------

_INSPECT_JS = """(maxItems) => {
  const selectors = [
    'button', 'a[href]', 'input:not([type="hidden"])', 'textarea', 'select',
    '[role="button"]', '[role="link"]', '[role="textbox"]', '[role="tab"]',
    '[role="checkbox"]', '[role="radio"]', '[role="combobox"]', '[role="menuitem"]',
    '[data-testid]', '[data-test]'
  ].join(',');
  const nodes = Array.from(document.querySelectorAll(selectors));
  const seen = new Set();
  const items = [];

  function cssEscape(val) {
    if (typeof CSS !== 'undefined' && CSS.escape) return CSS.escape(val);
    return String(val).replace(/[^a-zA-Z0-9_-]/g, '\\\\$&');
  }

  function buildXpath(el) {
    if (el.id) return `//*[@id=${JSON.stringify(el.id)}]`;
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 6) {
      const tag = cur.tagName.toLowerCase();
      let idx = 1;
      let sib = cur.previousElementSibling;
      while (sib) {
        if (sib.tagName === cur.tagName) idx++;
        sib = sib.previousElementSibling;
      }
      parts.unshift(`${tag}[${idx}]`);
      cur = cur.parentElement;
      depth++;
    }
    return '//' + parts.join('/');
  }

  function cleanLabelText(raw) {
    return String(raw || '')
      .replace(/\\s+/g, ' ')
      .trim()
      .replace(/^[\\*＊]\\s*/, '')
      .replace(/[：:]\\s*$/, '')
      .trim();
  }

  function labelFor(el) {
    if (el.id) {
      const lbl = document.querySelector(`label[for="${cssEscape(el.id)}"]`);
      if (lbl) return cleanLabelText(lbl.innerText || lbl.textContent || '');
    }
    const parentLabel = el.closest('label');
    if (parentLabel) return cleanLabelText(parentLabel.innerText || parentLabel.textContent || '');
    return '';
  }

  function isStableId(idVal) {
    if (!idVal || /^[0-9]/.test(idVal)) return false;
    // Skip framework-generated volatile IDs (React :r0:, rc_select_0, ant-/el- auto IDs, pure hex/uuid).
    if (/^:r[0-9a-z]+:$/i.test(idVal)) return false;
    if (/^(rc_|el-id-|mui-|radix-|headlessui-|ant-[a-z]+-[0-9]+)/i.test(idVal)) return false;
    if (/^[0-9a-f]{8,}$/i.test(idVal)) return false;
    return true;
  }

  for (const el of nodes) {
    if (items.length >= maxItems) break;
    if (seen.has(el)) continue;
    seen.add(el);
    const tag = el.tagName.toLowerCase();
    const inputType = (el.getAttribute('type') || '').toLowerCase();
    // Native file inputs are usually hidden behind a styled upload button; keep them visible
    // to the probe snapshot so AI-generated cases can target the real <input type="file">.
    const isFileInput = tag === 'input' && inputType === 'file';
    const rect = el.getBoundingClientRect();
    if (!isFileInput && (rect.width < 4 || rect.height < 4)) continue;
    const style = window.getComputedStyle(el);
    if (!isFileInput && (style.visibility === 'hidden' || style.display === 'none' || Number(style.opacity) === 0)) continue;

    const roleAttr = (el.getAttribute('role') || '').trim();
    const testid = (el.getAttribute('data-testid') || el.getAttribute('data-test') || '').trim();
    const ariaLabel = (el.getAttribute('aria-label') || '').trim();
    const placeholder = (el.getAttribute('placeholder') || '').trim();
    const nameAttr = (el.getAttribute('name') || '').trim();
    const idAttr = (el.id || '').trim();
    const labelText = labelFor(el).slice(0, 60);
    const visibleText = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 60);

    let implicitRole = roleAttr;
    if (!implicitRole) {
      if (tag === 'button' || (tag === 'input' && ['submit','button','reset'].includes(inputType))) implicitRole = 'button';
      else if (tag === 'a' && el.hasAttribute('href')) implicitRole = 'link';
      // HTML/ARIA spec: <input type="password"> / number / date / color have NO textbox role;
      // Playwright getByRole('textbox') never matches them.
      else if (tag === 'textarea' || (tag === 'input' && ['', 'text', 'email', 'search', 'tel', 'url'].includes(inputType))) implicitRole = 'textbox';
      else if (tag === 'input' && inputType === 'checkbox') implicitRole = 'checkbox';
      else if (tag === 'input' && inputType === 'radio') implicitRole = 'radio';
      else if (tag === 'select') implicitRole = 'combobox';
    }

    const candidates = [];
    if (testid) candidates.push({ strategy: 'testid', value: testid });
    if (isFileInput && document.querySelectorAll('input[type="file"]').length === 1) {
      candidates.push({ strategy: 'css', value: 'input[type="file"]' });
    }
    const accName = ariaLabel || visibleText || labelText;
    if (implicitRole && accName && accName.length <= 40) {
      candidates.push({ strategy: 'role', value: `${implicitRole}:${accName}` });
    }
    if (labelText && (tag === 'input' || tag === 'textarea' || tag === 'select')) {
      candidates.push({ strategy: 'label', value: labelText });
    }
    if (placeholder && (tag === 'input' || tag === 'textarea')) {
      candidates.push({ strategy: 'placeholder', value: placeholder });
    }
    // css#id 排在 testid / role / label / placeholder 之后（DK6mXB：与 ai_prompts 定位推荐
    // 提示词「testid > role > label/placeholder > 唯一 css > xpath」同序，消除提示词与
    // 实现漂移）；元素自带 id 对前端重构的抗性弱于语义角色与标签文本。
    if (isStableId(idAttr) && document.querySelectorAll('#' + cssEscape(idAttr)).length === 1) {
      candidates.push({ strategy: 'css', value: '#' + cssEscape(idAttr) });
    }
    if (idAttr && !isStableId(idAttr) && !/^[0-9]/.test(idAttr) && document.querySelectorAll('#' + cssEscape(idAttr)).length === 1) {
      candidates.push({ strategy: 'css', value: '#' + cssEscape(idAttr) });
    }
    if (nameAttr) {
      const sel = `${tag}[name="${nameAttr.replace(/"/g, '\\\\"')}"]`;
      if (document.querySelectorAll(sel).length === 1) {
        candidates.push({ strategy: 'css', value: sel });
      }
    }
    if (visibleText && visibleText.length <= 36 && (tag === 'button' || tag === 'a')) {
      candidates.push({ strategy: 'text', value: visibleText });
    }
    candidates.push({ strategy: 'xpath', value: buildXpath(el) });

    // Deduplicate candidates
    const uniq = [];
    const cKeys = new Set();
    for (const c of candidates) {
      const key = c.strategy + '|' + c.value;
      if (!cKeys.has(key)) {
        cKeys.add(key);
        uniq.push(c);
      }
    }

    const displayName = (
      ariaLabel || labelText || placeholder || visibleText || testid || nameAttr || idAttr || (isFileInput ? '文件上传' : `${tag}_${items.length + 1}`)
    ).slice(0, 80);

    items.push({
      name: displayName,
      tag: inputType ? `${tag}[${inputType}]` : tag,
      locator: uniq[0],
      fallbacks: uniq.slice(1, 4),
      description: [implicitRole ? `role=${implicitRole}` : '', visibleText ? `text="${visibleText.slice(0, 30)}"` : ''].filter(Boolean).join(' · ')
    });
  }
  return {
    title: document.title || '',
    url: location.href || '',
    elements: items
  };
}"""


# ---------- URL inspector: shared core ----------


def prepare_inspect_target(
    url: str,
    *,
    environment: dict[str, Any] | None,
    data_dir: Path | None = None,
    allowed_targets: OutboundAllowlist | Sequence[str] | None = (),
) -> tuple[Any, set[str], OutboundAllowlist, OutboundBlockLog, SubrequestGuard]:
    """Validate an inspection URL and assemble the session's security primitives.

    The only browser sessions this engine opens today are AI page probes: judge the outbound
    whitelist with the exact same criteria (base URL, resolve_dns, project allowlist)
    *before* any browser is probed or launched (fail-closed, WHTEST-948). The
    ``SubrequestGuard`` returned here is the one shared DNS cache for the whole session.
    """
    base_url = str((environment or {}).get("baseUrl") or "").strip()
    # The unmasked environment is only needed to know which values are secrets: everything
    # scraped off the page is masked before it leaves the engine, exactly like a run's
    # step results are.
    _, secrets = env_variables_and_secrets(environment)
    allowlist = _compile_allowlist(allowed_targets)
    checked = validate_url(url, base_url=base_url, resolve_dns=True, allowed=allowlist)
    block_log = OutboundBlockLog(secrets)
    guard = SubrequestGuard(allowlist)

    status_info = probe_engine_status(data_dir)
    if not status_info["playwrightInstalled"]:
        raise EngineError("playwright_missing", status_info["hint"])
    if not status_info["browserReady"]:
        raise EngineError("browser_missing", status_info["hint"])
    return checked, secrets, allowlist, block_log, guard


def _inspect_browser_options(environment: dict[str, Any] | None) -> tuple[int, int, bool, int]:
    """Viewport / TLS / timeout options for an inspector browser context."""
    vp_w = int((environment or {}).get("viewportWidth") or 1440)
    vp_h = int((environment or {}).get("viewportHeight") or 900)
    ignore_tls = bool((environment or {}).get("ignoreHttpsErrors"))
    timeout_ms = min(25_000, max(5000, int((environment or {}).get("timeoutMs") or 15000)))
    return vp_w, vp_h, ignore_tls, timeout_ms


def _verify_scraped_elements(page: Any, elements: list[Any]) -> list[dict[str, Any]]:
    """Verify scraped locator candidates against the live Playwright ``page``.

    Every element's ``[locator, *fallbacks]`` is checked via ``_build_pw_locator(...).count()``
    while the page is still open:
    - Dead locators (``count == 0`` — e.g. invalid ARIA role/name guesses like ``textbox:*邮箱``
      or ``textbox:*密码``) are dropped immediately so the LLM never copies a broken locator;
    - Unique matches (``count == 1``) are promoted ahead of multi-matches (``count > 1``),
      preserving the JS preference order within each tier;
    - Every surviving candidate records its live ``matchCount``：唯一命中的候选已按层优先
      排前，多命中候选保留并标注命中数——提示词口径必须是「实测命中并标注命中数」，
      绝不宣称「唯一命中」（DK6mXB：宣称与实现漂移，以实现标注为准）。
    """
    verified: list[dict[str, Any]] = []
    for raw in elements:
        if not isinstance(raw, dict):
            continue
        candidates: list[dict[str, Any]] = []
        primary = raw.get("locator")
        if isinstance(primary, dict) and str(primary.get("value") or "").strip():
            candidates.append(
                {"strategy": str(primary.get("strategy") or "css"), "value": str(primary["value"])}
            )
        for fb in raw.get("fallbacks") or []:
            if isinstance(fb, dict) and str(fb.get("value") or "").strip():
                candidates.append(
                    {"strategy": str(fb.get("strategy") or "css"), "value": str(fb["value"])}
                )
        if not candidates:
            continue
        unique_hits: list[dict[str, Any]] = []
        multi_hits: list[dict[str, Any]] = []
        for cand in candidates:
            try:
                cnt = int(_build_pw_locator(page, cand, {}).count())
            except Exception:  # noqa: BLE001 - malformed candidate must not abort probe
                continue
            if cnt == 1:
                unique_hits.append({**cand, "matchCount": cnt})
            elif cnt > 1:
                multi_hits.append({**cand, "matchCount": cnt})
        ranked = unique_hits + multi_hits
        if not ranked:
            # No candidate matched live DOM — skip dead element instead of feeding broken locators to AI.
            continue
        updated = dict(raw)
        updated["locator"] = ranked[0]
        updated["fallbacks"] = ranked[1:4]
        verified.append(updated)
    return verified


def scrape_inspect_page(
    page: Any,
    *,
    fallback_url: str,
    secrets: Collection[str],
    block_log: OutboundBlockLog,
    artifact_saver: Callable[[bytes], str],
    capture_screenshot: bool = True,
) -> dict[str, Any]:
    """Scrape the visible interactive elements + screenshot of the current page.

    The single core of every inspection path (headless scrape + AI probe re-scrape):
    settle the page, evaluate ``_INSPECT_JS``, capture the JPEG artifact, then mask every
    known secret and sensitive URL before the result leaves the engine. The AI probe-page
    flow (t-1095) scrapes once *just* to decide whether the page is a login page; passing
    ``capture_screenshot=False`` there avoids burning an artifact on a throwaway snapshot.
    """
    try:
        page.wait_for_load_state("networkidle", timeout=3500)
    except Exception:  # noqa: BLE001
        page.wait_for_timeout(500)
    scraped = page.evaluate(_INSPECT_JS, _MAX_INSPECT_ELEMENTS) or {}
    raw_elements = scraped.get("elements") or []
    verified_elements = (
        _verify_scraped_elements(page, raw_elements) if isinstance(raw_elements, list) else []
    )
    raw_shot = _take_screenshot(page) if capture_screenshot else b""
    shot_id = artifact_saver(raw_shot) if raw_shot else ""
    dom_snapshot = _capture_dom_snapshot(page)
    return {
        "url": redact_url(str(scraped.get("url") or fallback_url), secrets),
        "title": sweep_secrets(str(scraped.get("title") or ""), secrets),
        "elements": _sweep_inspect_value(verified_elements, secrets),
        "screenshotId": shot_id,
        "domSnapshot": _redact_dom_snapshot(dom_snapshot, secrets),
        "blockedRequests": block_log.blocks_since(0),
    }


def _close_quietly(browser: Any) -> None:
    try:
        browser.close()
    except Exception:  # noqa: BLE001
        pass



# ---------- AI probe-page (t-1095): one-shot scrape with an optional login attempt ----------


def _locate_element(page: Any, element: dict[str, Any]) -> Any | None:
    """First matching Playwright locator for a scraped element (primary, then fallbacks)."""
    candidates: list[dict[str, str]] = []
    primary = element.get("locator")
    if isinstance(primary, dict) and str(primary.get("value") or "").strip():
        candidates.append({"strategy": str(primary.get("strategy") or "css"), "value": str(primary["value"])})
    for fb in element.get("fallbacks") or []:
        if isinstance(fb, dict) and str(fb.get("value") or "").strip():
            candidates.append({"strategy": str(fb.get("strategy") or "css"), "value": str(fb["value"])})
    for candidate in candidates:
        try:
            locator = _build_pw_locator(page, candidate, {})
            if locator.count() >= 1:
                return locator.first
        except Exception:  # noqa: BLE001 — a bad selector must never abort the probe
            continue
    return None


def _perform_login_probe(page: Any, plan: dict[str, Any], timeout_ms: int) -> bool:
    """Fill the login form per the derived plan and submit; best-effort, never raises.

    登录尝试是尽力而为：任何一个定位器都推不出来 / 填写或提交抛错时返回 False，由调用方
    按「登录未完成」出警告，探页本身继续。等待用页面的默认超时（与导航同口径），不用固定
    时长猜测登录完成。
    """
    try:
        username_loc = _locate_element(page, plan["username"])
        password_loc = _locate_element(page, plan["password"])
        submit_loc = _locate_element(page, plan["submit"])
        if username_loc is None or password_loc is None or submit_loc is None:
            return False
        username_loc.fill(str(plan["_account"]), timeout=timeout_ms)
        password_loc.fill(str(plan["_password"]), timeout=timeout_ms)
        submit_loc.click(timeout=timeout_ms)
        # 等待 SPA 登录接口返回与路由跳转：优先等密码输入框消失（一旦跳离登录页立即结束，
        # 不傻等也不被 500ms 过早截断）。
        try:
            password_loc.wait_for(state="hidden", timeout=min(timeout_ms, 8000))
        except Exception:  # noqa: BLE001
            pass
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:  # noqa: BLE001 — many SPAs never go idle; the settle below suffices
            pass
        page.wait_for_timeout(500)
        return True
    except Exception:  # noqa: BLE001 — login is best-effort: surface False, keep the snapshot
        return False


def probe_page_playwright(
    url: str,
    *,
    environment: dict[str, Any] | None,
    artifact_saver: Callable[[bytes], str],
    data_dir: Path | None = None,
    allowed_targets: OutboundAllowlist | Sequence[str] | None = (),
    account: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One-shot AI page probe: open ``url`` headless, optionally log in, scrape elements.

    与既有 inspect 抓取管道同一条安全装配（出网白名单先裁决、本地强制代理、
    route 守卫、定位链推荐），差别只有两点：登录页检测 + 环境测试账号的自动登录尝试，
    以及登录成功后的二次抓取（截图只留最终态）。返回 scrape 结果并附加 ``loginDetected``
    与 ``loginAttempted`` 两个布尔标记，供 worker 侧拼装可读警告。
    """
    checked, secrets, allowlist, block_log, guard = prepare_inspect_target(
        url, environment=environment, data_dir=data_dir, allowed_targets=allowed_targets
    )
    vp_w, vp_h, ignore_tls, timeout_ms = _inspect_browser_options(environment)
    headless = bool((environment or {}).get("headless", True))

    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    with sync_playwright() as pw, enforcing_proxy(allowlist, block_log, guard) as proxy_url:
        browser = _launch_chromium(
            pw,
            headless=headless,
            slow_mo_ms=0,
            data_dir=data_dir,
            proxy_server=proxy_url,
            window_size=(vp_w, vp_h),
        )
        try:
            context = browser.new_context(
                viewport={"width": vp_w, "height": vp_h},
                ignore_https_errors=ignore_tls,
            )
            _install_route_guard(context, allowlist, block_log, guard)
            page = context.new_page()
            page.set_default_timeout(timeout_ms)
            _goto_with_recovery(page, checked.url, timeout_ms)
            _raise_if_error_page(page, block_log, 0)
            # 先做一次不留截图的探测抓取：只为判断是否登录页（元素形状判定，纯函数）。
            first = scrape_inspect_page(
                page,
                fallback_url=checked.url,
                secrets=secrets,
                block_log=block_log,
                artifact_saver=artifact_saver,
                capture_screenshot=False,
            )
            login_detected = is_login_page(first.get("elements"))
            login_attempted = False
            if login_detected:
                plan = build_login_plan(first.get("elements"), account)
                if plan is not None:
                    plan["_account"] = str((account or {}).get("account") or "")
                    plan["_password"] = str((account or {}).get("password") or "")
                    login_attempted = _perform_login_probe(page, plan, timeout_ms)
            if login_attempted:
                # 登录后的最终态才是给 AI 用的快照：重新抓元素 + 这一次才留截图。
                # 同时保留登录页实测通过的表单元素（loginUrl / loginElements），这样无论生成
                # 「登录用例」还是「登录后业务用例」，AI 都拥有登录表单与登录后页面的全套真实定位器。
                result = scrape_inspect_page(
                    page,
                    fallback_url=checked.url,
                    secrets=secrets,
                    block_log=block_log,
                    artifact_saver=artifact_saver,
                )
                if not is_login_page(result.get("elements")):
                    result["loginUrl"] = first.get("url") or ""
                    result["loginElements"] = (first.get("elements") or [])[:12]
            else:
                result = first
            result["loginDetected"] = login_detected
            result["loginAttempted"] = login_attempted
            context.close()
        finally:
            _close_quietly(browser)

    return result


# ---------- AI generated-case live verification (must click/operate real DOM before apply) ----------

_ELEMENT_INTERACTION_ACTIONS = frozenset(
    {
        "click",
        "dblclick",
        "fill",
        "type",
        "clear",
        "select",
        "check",
        "uncheck",
        "hover",
        "press",
        "upload",
        "ai_hint",
    }
)
_ELEMENT_ASSERT_TYPES = frozenset(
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
        "countEquals",
    }
)


def _step_touches_dom_element(step: dict[str, Any]) -> bool:
    action = str(step.get("action") or "").strip()
    if action in _ELEMENT_INTERACTION_ACTIONS:
        return True
    if action == "assert":
        atype = str(step.get("assertType") or "visible").strip()
        return atype in _ELEMENT_ASSERT_TYPES
    return False


def _blocked_verify_result(
    idx: int,
    case_name: str,
    total_steps: int,
    error: str,
    *,
    failed_step_no: int = 0,
    failed_step_name: str = "",
    failed_action: str = "",
    failed_locator: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One fail-closed verification result produced without ever opening a browser."""
    result: dict[str, Any] = {
        "index": idx,
        "name": case_name,
        "verified": False,
        "status": "failed",
        "passedStepCount": 0,
        "totalSteps": total_steps,
        "verifiedElementSteps": 0,
        "failedStepNo": failed_step_no,
        "failedStepName": failed_step_name,
        "failedAction": failed_action,
        "failedLocator": failed_locator,
        "error": error,
        "finalUrl": "",
        "pageSnapshot": None,
    }
    if extra:
        result.update(extra)
    return result


def verify_cases_playwright(
    cases: Sequence[dict[str, Any]],
    *,
    environment: dict[str, Any] | None,
    data_dir: Path | None = None,
    allowed_targets: OutboundAllowlist | Sequence[str] | None = (),
    headless: bool = True,
    step_timeout_ms: int = 8000,
    indexes: Sequence[int] | None = None,
    time_budget_seconds: float | None = None,
    confirm_destructive: bool = False,
) -> dict[str, Any]:
    """Execute every AI-generated candidate case step-by-step in real Playwright Chromium.

    Hard gate ("必须操作页面实际点击过的元素，才能写入用例"):
    - Every step runs live with ``disabled=False`` and ``continueOnFail=False`` so no broken
      selector or hallucinated button can slip through;
    - A case passes ONLY when all steps pass AND at least one real DOM element step actually
      matched and executed on the live page;
    - When a step fails, the live page is scraped *on the spot* via ``scrape_inspect_page``
      (which runs ``_verify_scraped_elements``) so the caller can feed the real current-page
      locators back to the model for closed-loop repair before retrying.

    护栏（J1dwnddM38SzBhif / J1dwnddMVwn11XFR / J1dwnddM2WeBM4J5）：
    - indexes：用例在调用方原始 candidate_items 里的下标——worker 先过滤非 dict 项会把位置
      压扁，结果行必须按原始下标回传，否则修复轮次把结果对到错误的候选上；
    - confirm_destructive：删除 / 提交类危险步骤未经显式确认绝不在真实系统执行（fail-closed）；
    - time_budget_seconds：整轮墙钟预算——单次 T1 RPC ≤90s，超预算的剩余用例按「未验证=
      不通过」收口并带可读原因，绝不静默通过，也绝不再把整个 worker 队列拖到假死。
    """
    base_url = str((environment or {}).get("baseUrl") or "").strip()
    base_vars, secrets = env_variables_and_secrets(environment)
    allowlist = _compile_allowlist(allowed_targets)
    if base_url:
        validate_url(base_url, base_url=base_url, resolve_dns=True, allowed=allowlist)
    block_log = OutboundBlockLog(secrets)
    guard = SubrequestGuard(allowlist)
    # 整轮墙钟预算（J1dwnddM2WeBM4J5）：T1 单次 RPC 上限 90s（manifest entry.timeout），
    # 预算缺省由 worker 注入（WHARTTEST_UI_VERIFY_TIME_BUDGET_SECONDS，钳制见 worker 侧）；
    # 超预算的用例一律按「未实操验证 = 不通过」收口（fail-closed），绝不静默放行。
    deadline = (time.monotonic() + float(time_budget_seconds)) if time_budget_seconds else None
    budget_exceeded = False
    result_indexes = tuple(indexes) if indexes is not None else tuple(range(len(cases)))

    # 第一遍护栏（不碰浏览器）：无步骤 / 未确认危险步骤的候选在这里直接出结果；全部候选
    # 都被拦下时整轮完全不启动 Playwright——护栏判定不需要浏览器，也不该为它起一次进程。
    guard_results: dict[int, dict[str, Any]] = {}
    for pos, case in enumerate(cases):
        idx = result_indexes[pos] if pos < len(result_indexes) else pos
        case_name = str(case.get("name") or f"用例 #{idx + 1}").strip()
        raw_steps = case.get("steps") if isinstance(case.get("steps"), list) else []
        if not raw_steps:
            guard_results[pos] = _blocked_verify_result(
                idx, case_name, 0, "用例不包含任何可执行步骤。"
            )
            continue
        dangerous = [
            step for step in raw_steps if isinstance(step, dict) and _step_is_destructive(step)
        ]
        if dangerous and not confirm_destructive:
            first_no = safe_step_no(dangerous[0].get("no"), 1)
            first_name = str(dangerous[0].get("name") or "").strip()[:80]
            guard_results[pos] = _blocked_verify_result(
                idx,
                case_name,
                len(raw_steps),
                f"用例包含删除/提交类危险步骤（第 {first_no} 步「{first_name}」），未经显式确认（confirmDestructive=true）不允许在真实系统执行；已拒绝实操验证该用例。",
                failed_step_no=first_no,
                failed_step_name=first_name,
                failed_action=str(dangerous[0].get("action") or ""),
                failed_locator=dangerous[0].get("locator") if isinstance(dangerous[0].get("locator"), dict) else None,
                extra={"destructiveBlocked": True},
            )

    if not any(pos not in guard_results for pos in range(len(cases))):
        return {
            "allPassed": False,
            "passedCount": 0,
            "failedCount": len(guard_results),
            "results": [guard_results[pos] for pos in sorted(guard_results)],
            "timeBudgetExceeded": False,
            "destructiveConfirmed": bool(confirm_destructive),
        }

    status_info = probe_engine_status(data_dir)
    if not status_info["playwrightInstalled"]:
        raise EngineError("playwright_missing", status_info["hint"])
    if not status_info["browserReady"]:
        raise EngineError("browser_missing", status_info["hint"])

    vp_w, vp_h, ignore_tls, env_timeout_ms = _inspect_browser_options(environment)
    effective_timeout = max(3000, min(int(step_timeout_ms or 8000), env_timeout_ms, 12000))

    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    def _noop_artifact(_raw: bytes) -> str:
        return ""

    results: list[dict[str, Any]] = []
    passed_count = 0
    failed_count = 0

    with sync_playwright() as pw, enforcing_proxy(allowlist, block_log, guard) as proxy_url:
        browser = _launch_chromium(
            pw,
            headless=headless,
            slow_mo_ms=0,
            data_dir=data_dir,
            proxy_server=proxy_url,
            window_size=(vp_w, vp_h),
        )
        try:
            for pos, case in enumerate(cases):
                # 首遍护栏已出结果的候选（无步骤 / 未确认危险步骤）：按序补进结果集，
                # 不再进入浏览器，也不重复计数（计数已在护栏判定时累计）。
                if pos in guard_results:
                    failed_count += 1
                    results.append(guard_results[pos])
                    continue
                # 结果行下标 = 调用方原始 candidate_items 的下标（J1dwnddM38SzBhif）：
                # worker 先过滤非 dict 候选会把位置压扁，没有原始下标映射时修复轮次会把
                # 第 i 个结果对到错误的候选上。
                idx = result_indexes[pos] if pos < len(result_indexes) else pos
                case_name = str(case.get("name") or f"用例 #{idx + 1}").strip()
                raw_steps = case.get("steps") if isinstance(case.get("steps"), list) else []

                # 时间预算用尽（J1dwnddM2WeBM4J5）：本轮剩余候选按「未实操验证 = 不通过」收口，
                # 带可读原因让调用方分批重试，绝不静默通过、也不再把单次 RPC 拖过 90s 上限。
                if deadline is not None and time.monotonic() > deadline:
                    budget_exceeded = True
                    failed_count += 1
                    results.append(
                        {
                            "index": idx,
                            "name": case_name,
                            "verified": False,
                            "status": "failed",
                            "passedStepCount": 0,
                            "totalSteps": len(raw_steps),
                            "verifiedElementSteps": 0,
                            "failedStepNo": 0,
                            "failedStepName": "",
                            "failedAction": "",
                            "failedLocator": None,
                            "error": "验证时间预算已用尽：本轮剩余候选未实操验证，按未通过处理；请减少单次候选数量后重试。",
                            "finalUrl": "",
                            "pageSnapshot": None,
                            "budgetExceeded": True,
                        }
                    )
                    continue

                context = browser.new_context(
                    viewport={"width": vp_w, "height": vp_h},
                    ignore_https_errors=ignore_tls,
                )
                _install_route_guard(context, allowlist, block_log, guard)
                page = context.new_page()
                page.set_default_timeout(effective_timeout)
                shared_vars = dict(base_vars)
                passed_steps = 0
                verified_element_steps = 0
                failed_info: dict[str, Any] | None = None
                page_snapshot: dict[str, Any] | None = None

                try:
                    for step_idx, raw_step in enumerate(raw_steps, start=1):
                        if not isinstance(raw_step, dict):
                            continue
                        # 验证阶段禁止用 disabled / continueOnFail 绕过真实点击检查。
                        # 时间预算中途兜底：单条用例步骤数不受控（模型输出），预算用尽即中止，
                        # 该用例按「第 N 步未执行」的失败收口（fail-closed）。
                        if deadline is not None and time.monotonic() > deadline:
                            budget_exceeded = True
                            failed_info = {
                                "failedStepNo": step_idx,
                                "failedStepName": str(raw_step.get("name") or "").strip()[:160],
                                "failedAction": str(raw_step.get("action") or "").strip(),
                                "failedLocator": raw_step.get("locator") if isinstance(raw_step.get("locator"), dict) else None,
                                "error": "验证时间预算已用尽，本用例中止执行；未执行的步骤按未验证处理。",
                                "budgetExceeded": True,
                            }
                            break
                        step_to_run = {
                            **raw_step,
                            "no": safe_step_no(raw_step.get("no"), step_idx),
                            "disabled": False,
                            "continueOnFail": False,
                            "screenshot": False,
                        }
                        sres = _run_single_step(
                            page,
                            step_to_run,
                            base_url=base_url,
                            variables=shared_vars,
                            secrets=secrets,
                            element_map={},
                            default_timeout_ms=effective_timeout,
                            artifact_saver=_noop_artifact,
                            allowlist=allowlist,
                            block_log=block_log,
                            strict_unique_locators=True,
                        )
                        if sres.get("status") == "passed":
                            passed_steps += 1
                            if _step_touches_dom_element(step_to_run):
                                verified_element_steps += 1
                            continue

                        failed_info = {
                            "failedStepNo": int(step_to_run["no"]),
                            "failedStepName": str(step_to_run.get("name") or "").strip()[:160],
                            "failedAction": str(step_to_run.get("action") or "").strip(),
                            "failedLocator": step_to_run.get("locator")
                            if isinstance(step_to_run.get("locator"), dict)
                            else None,
                            "error": str(sres.get("message") or "步骤执行失败")[:600],
                        }
                        # 趁浏览器停在失败当下的真实页面，立刻抓一份经过 Playwright 实测验活的实时元素快照。
                        try:
                            live_scrape = scrape_inspect_page(
                                page,
                                fallback_url=str(page.url or base_url),
                                secrets=secrets,
                                block_log=block_log,
                                artifact_saver=_noop_artifact,
                                capture_screenshot=False,
                            )
                            page_snapshot = {
                                "url": str(live_scrape.get("url") or ""),
                                "title": str(live_scrape.get("title") or ""),
                                "elements": (live_scrape.get("elements") or [])[:25],
                            }
                        except Exception:  # noqa: BLE001
                            page_snapshot = None
                        break

                    final_url = redact_url(str(page.url or ""), secrets)
                finally:
                    try:
                        context.close()
                    except Exception:  # noqa: BLE001
                        pass

                if failed_info is None and verified_element_steps == 0:
                    failed_info = {
                        "failedStepNo": len(raw_steps),
                        "failedStepName": "",
                        "failedAction": "",
                        "failedLocator": None,
                        "error": "用例未实际操作或验证任何页面元素（至少需要 1 个在真实页面命中的交互或元素断言步骤）。",
                    }

                if failed_info is None:
                    passed_count += 1
                    results.append(
                        {
                            "index": idx,
                            "name": case_name,
                            "verified": True,
                            "status": "passed",
                            "passedStepCount": passed_steps,
                            "totalSteps": len(raw_steps),
                            "verifiedElementSteps": verified_element_steps,
                            "failedStepNo": 0,
                            "failedStepName": "",
                            "failedAction": "",
                            "failedLocator": None,
                            "error": "",
                            "finalUrl": final_url,
                            "pageSnapshot": None,
                        }
                    )
                else:
                    failed_count += 1
                    results.append(
                        {
                            "index": idx,
                            "name": case_name,
                            "verified": False,
                            "status": "failed",
                            "passedStepCount": passed_steps,
                            "totalSteps": len(raw_steps),
                            "verifiedElementSteps": verified_element_steps,
                            **failed_info,
                            "finalUrl": final_url,
                            "pageSnapshot": page_snapshot,
                        }
                    )
        finally:
            _close_quietly(browser)

    return {
        "allPassed": failed_count == 0 and passed_count > 0,
        "passedCount": passed_count,
        "failedCount": failed_count,
        "results": results,
        # 轮级护栏回执（J1dwnddM2WeBM4J5 / J1dwnddMVwn11XFR）：预算是否触顶、整轮是否被
        # 显式确认放行危险步骤——调用方据此决定分批重试或在响应里明示危险步骤已放行。
        "timeBudgetExceeded": budget_exceeded,
        "destructiveConfirmed": bool(confirm_destructive),
    }
