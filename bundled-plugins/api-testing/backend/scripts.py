"""JavaScript hook runtime (Postman-style ``pm`` API) for pre / post hooks.

Each hook script runs in a short-lived child process (``scripts_runner.py``) against a fresh
quickjs Context: memory and stack are capped by the engine, and the parent kills the child when
the wall-clock limit is exceeded. A child process is required because quickjs-ng refuses to call
Python host callables while its CPU time limit is active; the parent-side deadline still bounds
runaway loops and slow ``pm.sendRequest`` calls.

The only network capability exposed to JS is ``pm.sendRequest``, which goes through the same
``sender`` and project outbound allowlist as the test's own request (empty allowlist denies all).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from outbound import OutboundAllowlist, OutboundError, PreparedRequest, send

MAX_SCRIPT_CHARS = 20000
SCRIPT_MEMORY_LIMIT_BYTES = 32 * 1024 * 1024
SCRIPT_STACK_LIMIT_BYTES = 512 * 1024
# Wall-clock budget of one hook script (includes pm.sendRequest calls and child startup).
SCRIPT_WALL_LIMIT_SECONDS = 10.0
SCRIPT_SPAWN_GRACE_SECONDS = 5.0
# How often the parent checks for cancellation while the sandbox child is running.
SCRIPT_POLL_INTERVAL_SECONDS = 0.1
SCRIPT_MAX_SEND_REQUESTS = 10
SCRIPT_MAX_LOGS = 100
SCRIPT_LOG_CHARS = 500
SCRIPT_MAX_VAR_CHARS = 4096
# A script may write only a bounded set of variables: post-hook sets land in the result's
# extracts preview, which has to stay well under the 1 MiB RPC frame.
SCRIPT_MAX_VARS = 50
SCRIPT_MAX_VAR_TOTAL_CHARS = 64 * 1024
SCRIPT_RESPONSE_BODY_CHARS = 1 * 1024 * 1024

_MISSING_NOTE = "运行环境缺少 quickjs 依赖"
_METHOD_RE = re.compile(r"^[A-Za-z]{3,10}$")
# Same placeholder syntax as executor.render_template; kept local so scripts.py stays free of
# an executor import (the executor imports scripts itself).
_VAR_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_RUNNER = Path(__file__).resolve().with_name("scripts_runner.py")


def _render_template(text: str, variables: dict[str, str]) -> str:
    def _sub(match: re.Match[str]) -> str:
        value = variables.get(match.group(1).strip())
        return match.group(0) if value is None else str(value)

    return _VAR_RE.sub(_sub, str(text or ""))


class ScriptError(Exception):
    """A hook script could not run: syntax error, throw, timeout, OOM or missing engine."""

    def __init__(self, message: str, *, logs: list[dict[str, str]] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.logs = list(logs or [])


_ENGINE: Any = None
_ENGINE_PROBED = False


def missing_note() -> str:
    return _MISSING_NOTE


def load_engine() -> Any:
    """Probe quickjs once; None when not provisioned (callers fail closed)."""
    global _ENGINE, _ENGINE_PROBED
    if not _ENGINE_PROBED:
        try:
            import quickjs as module  # declared in requires.packages (quickjs-ng)

            probe = module.Context()
            if probe.eval("1 + 1") != 2:
                raise ImportError("quickjs probe failed")
            _ENGINE = module
        except Exception:  # noqa: BLE001 - probe: any failure treats the engine as missing
            _ENGINE = None
        _ENGINE_PROBED = True
    return _ENGINE


def _valid_var_name(name: str) -> bool:
    """Mirror executor.is_valid_variable_name (kept local so scripts.py needs no executor import)."""
    text = str(name or "").strip()
    if not text or len(text) > 64 or text.startswith("."):
        return False
    head, *rest = text
    return (head.isalpha() or head == "_") and all(ch.isalnum() or ch in "_.-" for ch in rest)


def _allowlist_entries(allowed: Sequence[str] | OutboundAllowlist | None) -> list[str]:
    if allowed is None:
        return []
    if isinstance(allowed, OutboundAllowlist):
        entries = [str(addr) for addr in allowed.addresses]
        entries += [str(net) for net in allowed.networks]
        entries += [str(host) for host in allowed.hostnames]
        return entries
    return [str(entry) for entry in allowed]


# ES5-style bootstrap: it builds the Postman-like surface over JSON-string host callables.
# Host callables only receive/return strings, numbers and booleans, so no Python object ever
# becomes a JS object and add_callable's conversion limits never leak an internals error.
_BOOTSTRAP = r"""
(function () {
  function bag(pairs) {
    var map = {};
    (pairs || []).forEach(function (pair) {
      if (!pair || !pair[0]) return;
      map[String(pair[0]).toLowerCase()] =
        pair[1] === undefined || pair[1] === null ? '' : String(pair[1]);
    });
    return {
      get: function (name, fallback) {
        var key = String(name).toLowerCase();
        return Object.prototype.hasOwnProperty.call(map, key)
          ? map[key]
          : (fallback === undefined ? undefined : fallback);
      },
      has: function (name) {
        return Object.prototype.hasOwnProperty.call(map, String(name).toLowerCase());
      },
      all: function () {
        var out = {};
        Object.keys(map).forEach(function (k) { out[k] = map[k]; });
        return out;
      }
    };
  }

  function stringify(value) {
    if (typeof value === 'string') return value;
    if (value === undefined || value === null) return '';
    try { return JSON.stringify(value); } catch (e) { return String(value); }
  }

  var vars = {
    get: function (name) {
      var value = __wt_host_var_get(String(name));
      return value === null ? undefined : value;
    },
    has: function (name) { return __wt_host_var_get(String(name)) !== null; },
    set: function (name, value) {
      var problem = __wt_host_var_set(String(name), stringify(value));
      if (problem) throw new Error(problem);
    },
    unset: function (name) { __wt_host_var_unset(String(name)); },
    replaceIn: function (text) { return __wt_host_render(stringify(text)); },
    toObject: function () { return JSON.parse(__wt_host_vars()); }
  };

  var reqInfo = JSON.parse(__wt_host_request());
  var request = {
    method: reqInfo.method,
    path: reqInfo.path,
    url: reqInfo.path,
    headers: bag(reqInfo.headers),
    query: bag(reqInfo.query),
    body: { raw: reqInfo.body || '' }
  };

  var respInfo = JSON.parse(__wt_host_response());
  var response;
  if (respInfo) {
    response = {
      code: respInfo.code,
      status: respInfo.status,
      responseTime: respInfo.responseTime,
      headers: bag(respInfo.headers),
      text: function () { return respInfo.body || ''; },
      json: function () { return JSON.parse(respInfo.body || ''); }
    };
  }

  function pairs(raw) {
    var out = [];
    if (!raw) return out;
    if (Array.isArray(raw)) {
      raw.forEach(function (item) {
        if (!item || item.enabled === false) return;
        var key = item.key === undefined || item.key === null ? '' : String(item.key);
        if (key === '') return;
        out.push([key, stringify(item.value)]);
      });
    } else if (typeof raw === 'object') {
      Object.keys(raw).forEach(function (key) {
        if (raw[key] === undefined || raw[key] === null) return;
        out.push([String(key), stringify(raw[key])]);
      });
    }
    return out;
  }

  function sendRequest(options, callback) {
    var opts = typeof options === 'string' ? { url: options } : (options || {});
    if (typeof callback !== 'function') callback = null;
    var body = null;
    if (opts.body !== undefined && opts.body !== null) {
      if (typeof opts.body === 'string') body = opts.body;
      else if (typeof opts.body === 'object' && opts.body.mode !== undefined) {
        if (opts.body.mode === 'raw' || opts.body.raw !== undefined) {
          body = stringify(opts.body.raw);
        } else if (opts.body.mode === 'urlencoded' && Array.isArray(opts.body.urlencoded)) {
          body = pairs(opts.body.urlencoded).map(function (p) {
            return encodeURIComponent(p[0]) + '=' + encodeURIComponent(p[1]);
          }).join('&');
        } else if (opts.body.mode === 'formdata' && Array.isArray(opts.body.formdata)) {
          body = pairs(opts.body.formdata).map(function (p) {
            return encodeURIComponent(p[0]) + '=' + encodeURIComponent(p[1]);
          }).join('&');
        } else {
          body = stringify(opts.body);
        }
      } else {
        body = stringify(opts.body);
      }
    }
    var payload = {
      url: opts.url === undefined || opts.url === null ? '' : String(opts.url),
      method: opts.method ? String(opts.method) : 'GET',
      headers: pairs(opts.headers !== undefined ? opts.headers : opts.header),
      body: body
    };
    var result = JSON.parse(__wt_host_send(JSON.stringify(payload)));
    if (!result.ok) {
      var error = new Error(result.error || 'sendRequest failed');
      if (callback) { callback(error, null); return undefined; }
      throw error;
    }
    var data = result.response;
    var reply = {
      code: data.code,
      status: data.status,
      responseTime: data.responseTime,
      headers: bag(data.headers),
      text: function () { return data.body || ''; },
      json: function () { return JSON.parse(data.body || ''); }
    };
    if (callback) callback(null, reply);
    return reply;
  }

  function format(value) {
    if (typeof value === 'string') return value;
    if (value === undefined) return 'undefined';
    if (value === null) return 'null';
    try { return JSON.stringify(value); } catch (e) { return String(value); }
  }

  function makeLog(level) {
    return function () {
      var parts = [];
      for (var i = 0; i < arguments.length; i++) parts.push(format(arguments[i]));
      __wt_host_log(level, parts.join(' '));
    };
  }

  var root = typeof globalThis !== 'undefined' ? globalThis : this;
  root.pm = {
    variables: vars,
    environment: vars,
    globals: vars,
    request: request,
    response: response,
    sendRequest: sendRequest
  };
  root.console = {
    log: makeLog('log'),
    info: makeLog('info'),
    warn: makeLog('warn'),
    error: makeLog('error')
  };
})();
"""


def run_script(
    code: str,
    *,
    variables: dict[str, str],
    request_info: dict[str, Any],
    response_info: dict[str, Any] | None = None,
    allowed_targets: Sequence[str] | OutboundAllowlist | None = (),
    insecure_skip_verify: bool = False,
    base_url: str = "",
    redact: Any = None,
    timeout_seconds: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run one hook script in the sandbox child against ``variables``.

    Returns ``{"sets": {name: value}, "unsets": [name], "logs": [{"level", "message"}]}`` and
    applies the variable changes to ``variables``. Raises ScriptError for syntax errors, thrown
    errors, timeouts, memory limits or a missing engine.

    ``timeout_seconds`` is the wall-clock allowance left by the caller's hook budget (capped at
    the per-script limit); with ``cancelled`` the parent kills the child within one poll slice
    and returns ``{"cancelled": True, "sets": {}, "unsets": [], "logs": []}`` (WHTEST-1525).
    """
    text = str(code or "")
    if len(text) > MAX_SCRIPT_CHARS:
        raise ScriptError(f"脚本过长（上限 {MAX_SCRIPT_CHARS} 字符）")
    if cancelled is not None and cancelled():
        return {"sets": {}, "unsets": [], "logs": [], "cancelled": True}
    if load_engine() is None:
        raise ScriptError(_MISSING_NOTE)
    safe = redact or (lambda value: value)
    payload = {
        "code": text,
        "variables": {str(k): str(v) for k, v in variables.items()},
        "request_info": request_info,
        "response_info": response_info,
        "base_url": base_url,
        "allowed_targets": _allowlist_entries(allowed_targets),
        "insecure_skip_verify": bool(insecure_skip_verify),
    }
    wall_limit = SCRIPT_WALL_LIMIT_SECONDS
    if timeout_seconds is not None:
        wall_limit = max(0.0, min(float(timeout_seconds), SCRIPT_WALL_LIMIT_SECONDS))
    if wall_limit <= 0:
        raise ScriptError("脚本执行超时（钩子时间预算不足）")
    kill_after = wall_limit + SCRIPT_SPAWN_GRACE_SECONDS
    if timeout_seconds is not None:
        # A hook budget tighter than the per-script limit is a hard cap: no spawn grace on top,
        # so a stack of scripts cannot overshoot the exchange budget.
        kill_after = min(kill_after, max(0.0, float(timeout_seconds)))
    timeout_message = f"脚本执行超时（超过 {wall_limit:g} 秒）"
    payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        stdin_file = tempfile.TemporaryFile()
    except OSError as exc:
        raise ScriptError("脚本临时文件不可用") from exc
    try:
        stdout_file = tempfile.TemporaryFile()
    except OSError as exc:
        stdin_file.close()
        raise ScriptError("脚本临时文件不可用") from exc
    with stdin_file, stdout_file:
        try:
            stdin_file.write(payload_bytes)
            stdin_file.seek(0)
        except OSError as exc:
            raise ScriptError("脚本临时文件不可用") from exc
        try:
            # -I 隔离模式会忽略 PYTHON* 环境变量（含 PYTHONDONTWRITEBYTECODE），必须显式 -B：
            # 否则子进程 import 同目录模块会在插件版本目录写出 __pycache__，导致重启复验的
            # 目录内容指纹失配（local_package_content_mismatch）而跳过装载。
            proc = subprocess.Popen(
                [sys.executable, "-B", "-I", str(_RUNNER)],
                stdin=stdin_file,
                stdout=stdout_file,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise ScriptError("脚本运行器无法启动") from exc
        outcome = _wait_child(proc, kill_after, cancelled)
        if outcome == "cancelled":
            return {"sets": {}, "unsets": [], "logs": [], "cancelled": True}
        if outcome == "timeout":
            raise ScriptError(timeout_message)
        try:
            stdout_file.seek(0)
            stdout = stdout_file.read()
        except OSError as exc:
            raise ScriptError("脚本输出读取失败") from exc
        returncode = proc.returncode
    raw = _parse_child_output(stdout)
    if raw is None:
        if returncode != 0:
            raise ScriptError("脚本执行失败（运行器异常退出）")
        raise ScriptError("脚本执行失败")
    logs = _clean_logs(raw.get("logs"), safe)
    if not raw.get("ok"):
        error = safe(str(raw.get("error") or "脚本执行失败"))[:SCRIPT_LOG_CHARS]
        raise ScriptError(error, logs=logs)
    raw_sets = raw.get("sets") if isinstance(raw.get("sets"), dict) else {}
    sets: dict[str, str] = {}
    for key, value in raw_sets.items():
        if len(sets) >= SCRIPT_MAX_VARS:
            break
        key_text = str(key)
        value_text = str(value)
        if not _valid_var_name(key_text) or len(value_text) > SCRIPT_MAX_VAR_CHARS:
            continue
        sets[key_text] = value_text
    raw_unsets = raw.get("unsets") if isinstance(raw.get("unsets"), list) else []
    unsets = [str(name) for name in raw_unsets if str(name)]
    # Apply every unset before reporting them: truncating the list first left variables the child
    # had removed in the parent's table (WHTEST-1532).
    for name in unsets:
        variables.pop(name, None)
    variables.update(sets)
    return {"sets": sets, "unsets": unsets, "logs": logs}


def _wait_child(
    proc: subprocess.Popen,
    timeout_seconds: float,
    cancelled: Callable[[], bool] | None,
) -> str:
    """Wait for the sandbox child, killing it on cancellation or at the wall-clock deadline.

    Returns ``"done"``, ``"cancelled"`` or ``"timeout"``. Polling (instead of
    ``subprocess.run(timeout=...)``) is what lets a cancelled batch stop a running script within
    one slice instead of holding the worker thread for the whole wall limit (WHTEST-1525).
    """
    deadline = time.monotonic() + timeout_seconds
    while True:
        if cancelled is not None and cancelled():
            _kill_child(proc)
            return "cancelled"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _kill_child(proc)
            return "timeout"
        try:
            proc.wait(timeout=min(SCRIPT_POLL_INTERVAL_SECONDS, remaining))
            return "done"
        except subprocess.TimeoutExpired:
            continue


def _kill_child(proc: subprocess.Popen) -> None:
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=SCRIPT_SPAWN_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _parse_child_output(stdout: bytes) -> dict[str, Any] | None:
    text = stdout.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    for line in reversed(text.splitlines()):
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and "ok" in parsed:
            return parsed
    return None


def _clean_logs(raw: Any, safe: Any) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        if len(out) >= SCRIPT_MAX_LOGS:
            break
        level = str(entry.get("level") or "log").lower()
        if level not in ("log", "info", "warn", "error"):
            level = "log"
        out.append({"level": level, "message": safe(str(entry.get("message") or ""))[:SCRIPT_LOG_CHARS]})
    return out


def run_child(payload: dict[str, Any]) -> dict[str, Any]:
    """Entry point used by ``scripts_runner.py`` inside the sandbox child process.

    No quickjs CPU time limit is set here (calling host callables with one is forbidden by the
    binding); the parent enforces the wall-clock deadline and kills this process on expiry.
    """
    code = str(payload.get("code") or "")
    variables = {
        str(key): str(value)
        for key, value in (payload.get("variables") or {}).items()
        if isinstance(key, str)
    }
    request_info = payload.get("request_info")
    if not isinstance(request_info, dict):
        request_info = {}
    response_info = payload.get("response_info")
    if not isinstance(response_info, dict):
        response_info = None
    base_url = str(payload.get("base_url") or "")
    allowed = payload.get("allowed_targets")
    if not isinstance(allowed, list):
        allowed = []
    insecure = bool(payload.get("insecure_skip_verify"))

    engine = load_engine()
    if engine is None:
        return {"ok": False, "error": _MISSING_NOTE, "logs": []}

    ctx = engine.Context()
    ctx.set_memory_limit(SCRIPT_MEMORY_LIMIT_BYTES)
    ctx.set_max_stack_size(SCRIPT_STACK_LIMIT_BYTES)

    logs: list[dict[str, str]] = []
    touched: dict[str, str] = {}
    unsets: set[str] = set()
    started = time.monotonic()
    send_calls = 0

    def var_get(name: Any) -> str | None:
        return variables.get(str(name))

    def var_set(name: Any, value: Any) -> str:
        key = str(name or "").strip()
        raw = "" if value is None else str(value)
        if not _valid_var_name(key) or len(raw) > SCRIPT_MAX_VAR_CHARS:
            return f"变量名或变量值不合法：{key}"
        if key not in touched and len(touched) >= SCRIPT_MAX_VARS:
            return f"变量数量超过上限 {SCRIPT_MAX_VARS}：{key}"
        other_chars = sum(len(text) for name_key, text in touched.items() if name_key != key)
        if other_chars + len(raw) > SCRIPT_MAX_VAR_TOTAL_CHARS:
            return f"变量总量超过上限 {SCRIPT_MAX_VAR_TOTAL_CHARS // 1024} KB：{key}"
        variables[key] = raw
        touched[key] = raw
        unsets.discard(key)
        return ""

    def var_unset(name: Any) -> bool:
        key = str(name or "").strip()
        if not key:
            return True
        existed = key in variables or key in touched
        variables.pop(key, None)
        touched.pop(key, None)
        if existed:
            unsets.add(key)
        return True

    def var_all() -> str:
        return json.dumps(variables, ensure_ascii=False)

    def log(level: Any, message: Any) -> None:
        label = str(level or "log").lower()
        if label not in ("log", "info", "warn", "error"):
            label = "log"
        if len(logs) >= SCRIPT_MAX_LOGS:
            return
        logs.append(
            {"level": label, "message": ("" if message is None else str(message))[:SCRIPT_LOG_CHARS]}
        )

    def request_json() -> str:
        return json.dumps(request_info, ensure_ascii=False)

    def response_json() -> str:
        return json.dumps(response_info, ensure_ascii=False) if response_info is not None else "null"

    def render_text(value: Any) -> str:
        return _render_template("" if value is None else str(value), variables)

    def fail(message: str) -> str:
        return json.dumps({"ok": False, "error": message}, ensure_ascii=False)

    def send_options(raw: Any) -> str:
        nonlocal send_calls
        send_calls += 1
        if send_calls > SCRIPT_MAX_SEND_REQUESTS:
            return fail(f"pm.sendRequest 最多调用 {SCRIPT_MAX_SEND_REQUESTS} 次")
        if time.monotonic() - started > SCRIPT_WALL_LIMIT_SECONDS:
            return fail(f"脚本执行超时（累计超过 {SCRIPT_WALL_LIMIT_SECONDS:g} 秒）")
        try:
            options = json.loads(str(raw))
        except (TypeError, ValueError):
            return fail("pm.sendRequest 参数不是合法 JSON")
        if not isinstance(options, dict):
            return fail("pm.sendRequest 参数必须是对象")
        url = _render_template(str(options.get("url") or "").strip(), variables)
        if url.startswith("/"):
            base = _render_template(base_url.strip(), variables).rstrip("/")
            if not base:
                return fail("pm.sendRequest 需要完整 URL（当前没有环境 Base URL）")
            url = f"{base}{url}"
        if not re.match(r"^https?://", url, flags=re.IGNORECASE):
            return fail("pm.sendRequest 的 url 必须以 http:// 或 https:// 开头")
        method = str(options.get("method") or "GET").strip().upper()
        if not _METHOD_RE.match(method):
            return fail("pm.sendRequest 的 method 不合法")
        headers: list[tuple[str, str]] = []
        raw_headers = options.get("headers")
        if isinstance(raw_headers, list):
            for pair in raw_headers:
                if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                    continue
                key = _render_template(str(pair[0] or "").strip(), variables)
                value = _render_template("" if pair[1] is None else str(pair[1]), variables)
                if key:
                    headers.append((key, value))
        body_bytes: bytes | None = None
        if options.get("body") is not None:
            body_text = _render_template(str(options.get("body")), variables)
            body_bytes = body_text.encode("utf-8")
            if not any(key.lower() == "content-type" for key, _value in headers):
                try:
                    json.loads(body_text)
                    headers.append(("Content-Type", "application/json"))
                except ValueError:
                    headers.append(("Content-Type", "text/plain; charset=utf-8"))
        try:
            response = send(
                PreparedRequest(method, url, headers, body_bytes),
                allowed_targets=allowed,
                insecure_skip_verify=insecure,
            )
        except OutboundError as exc:
            detail = (
                f"{exc.code}：{exc.message}"
                if exc.code in ("target_blocked", "target_not_allowed")
                else exc.message
            )
            return fail(detail)
        except Exception as exc:  # noqa: BLE001 - host callables must not throw: quickjs hides the reason
            return fail(f"请求发送失败：{type(exc).__name__}")
        if response.get("error"):
            return fail(f"响应未完整接收：{response.get('error')}")
        reply_body = str(response.get("body") or "")
        payload_out = {
            "ok": True,
            "response": {
                "code": response.get("statusCode"),
                "status": str(response.get("statusText") or ""),
                "responseTime": int(response.get("durationMs") or 0),
                "headers": [[str(k), str(v)] for k, v in (response.get("headers") or {}).items()],
                "body": reply_body[:SCRIPT_RESPONSE_BODY_CHARS],
                "truncated": bool(response.get("truncated"))
                or len(reply_body) > SCRIPT_RESPONSE_BODY_CHARS,
            },
        }
        return json.dumps(payload_out, ensure_ascii=False)

    ctx.add_callable("__wt_host_var_get", var_get)
    ctx.add_callable("__wt_host_var_set", var_set)
    ctx.add_callable("__wt_host_var_unset", var_unset)
    ctx.add_callable("__wt_host_vars", var_all)
    ctx.add_callable("__wt_host_render", render_text)
    ctx.add_callable("__wt_host_log", log)
    ctx.add_callable("__wt_host_request", request_json)
    ctx.add_callable("__wt_host_response", response_json)
    ctx.add_callable("__wt_host_send", send_options)

    try:
        ctx.eval(_BOOTSTRAP)
        ctx.eval(f"(function () {{\n{code}\n}})();")
    except Exception as exc:  # noqa: BLE001 - quickjs failures all mean "the script failed"
        return {
            "ok": False,
            "error": _error_text(exc),
            "sets": touched,
            "unsets": sorted(unsets),
            "logs": logs,
        }
    return {"ok": True, "sets": touched, "unsets": sorted(unsets), "logs": logs}


def _error_text(exc: BaseException) -> str:
    text = str(exc).strip()
    first = text.splitlines()[0] if text else ""
    lowered = first.lower()
    if "interrupted" in lowered:
        return f"脚本执行超时（超过 {SCRIPT_WALL_LIMIT_SECONDS:g} 秒）"
    if "out of memory" in lowered:
        return "脚本内存超限"
    if "maximum call stack" in lowered or type(exc).__name__ == "StackOverflow":
        return "脚本递归过深"
    return (first or "脚本执行失败")[:SCRIPT_LOG_CHARS]
