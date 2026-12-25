"""UI 自动化 · AI 生成直接入库链路回归（WHTEST-1381/1376/1372 服务端第二道防线）。

弹窗草稿链路已随 b80383eb 整链下线（解析成功即 cases/apply-ai 直接入库），本文件保留
原回归文件名，钉住现行链路的服务端守卫：

1. ai/parse-generate 对库内重名仍标 duplicate（前端解析成功即整批直写，重名交给 apply 拦截）；
2. cases/apply-ai 按名去重（库内 + 批内、大小写不敏感）、单次至多入库 20 条——AI 生成的
   运行归属在前端按 seq / 弹窗状态校验（WHTEST-1381/1376/1372），这里的服务端按名去重
   保留为第二道防线：过期响应即使绕过前端也写不出重复用例；
3. 重复 apply 幂等：同一批解析结果入库两次，第二次全部按重名跳过。

模块加载（WHTEST-1367）：插件局部模块在隔离 sys.modules 窗口内按 spec 加载，窗口关闭
即还原 sys.path 与 sys.modules（与主测试文件 test_ui_automation_bundled_plugin 同模式），
不再向进程驻留裸名模块，pytest -n 0 串行混跑不与其它插件 / 测试文件串味。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/

# 插件局部模块加载顺序（worker 依赖 ai_prompts / browser_engine / host_context / outbound /
# script_export / store；依赖在前）。
_LOCAL_MODULES = (
    "redact",
    "outbound",
    "outbound_proxy",
    "store",
    "browser_engine",
    "ai_prompts",
    "script_export",
    "host_context",
    "worker",
)
# worker.py 在窗口内还会 plain-import whart_ui_engine（runs/start 引擎链路）；该名字不在
# _LOCAL_MODULES 里，窗口关闭的清理清单漏掉它就会把绑定本文件私有模块组的裸名实例驻留进
# sys.modules——随后共享缓存组（cache_key=_wharttest_ui_automation_loaded）的 whart_ui_engine
# 测试文件按“遗留实例”口径取到它，其 EngineError/OutboundError 与缓存组内模块不同类，
# pytest.raises 接不住（t-948 批跑污染）。窗口前后对它同样 save/pop，保证窗口关闭零驻留。
_WINDOW_PLAIN_IMPORTS = ("whart_ui_engine",)
_WINDOW_MODULES = _LOCAL_MODULES + _WINDOW_PLAIN_IMPORTS
_LOADER_CACHE = "_wharttest_ui_automation_ai_drafts_loaded"


def _load_modules() -> dict[str, Any]:
    """Load ui-automation plugin modules under an isolated sys.modules window.

    裸名（store / ai_prompts / …）只在窗口内临时占用，加载完即还原窗口前的 sys.path 与
    sys.modules；结果按唯一缓存名整组复用，进程内只加载一次（WHTEST-1367）。
    """
    cached = sys.modules.get(_LOADER_CACHE)
    if cached is not None:
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved = {name: sys.modules.pop(name) for name in _WINDOW_MODULES if name in sys.modules}
    sys.path.insert(0, str(BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in _LOCAL_MODULES:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        sys.path[:] = prev_path
        for name in _WINDOW_MODULES:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[_LOADER_CACHE] = loaded  # type: ignore[assignment]
    return loaded


def _host() -> dict[str, str]:
    return {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}


def _case(name: str, step_value: str = "/login") -> dict[str, Any]:
    return {
        "name": name,
        "priority": "P1",
        "steps": [{"action": "goto", "value": step_value}],
    }


def test_loader_leaves_no_sys_path_or_sys_modules_residue() -> None:
    """WHTEST-1367：加载插件模块后 sys.path / sys.modules 不得残留裸名模块或插件目录。"""
    before_path = list(sys.path)
    before_modules = set(sys.modules)
    _load_modules()
    assert list(sys.path) == before_path, "插件目录不得驻留 sys.path"
    residue = (set(sys.modules) - before_modules) & set(_LOCAL_MODULES)
    assert not residue, f"裸名模块不得驻留 sys.modules：{sorted(residue)}"


def test_generate_prompt_forbids_variables_and_hides_extract_schema() -> None:
    """AI 生成用例提示词明确禁止变量：不暴露 extract 动作 / 变量字段，并要求写具体字面量。"""
    ai = _load_modules()["ai_prompts"]
    prompt = ai.build_generate_prompt(
        goal="验证登录主流程",
        source_items=[],
        existing_names=set(),
    )["prompt"]
    assert "【变量使用规则（必须遵守）】" in prompt
    assert "禁止使用变量" in prompt
    assert "{{...}}" in prompt and "${...}" in prompt
    assert "具体" in prompt and "固定字面量" in prompt
    # 环境地址 / 测试账号不进提示词：提示词只给「先查 get_environment 再填值」的规则。
    assert "get_environment" in prompt
    assert "【基础地址】" not in prompt
    # 步骤动作白名单不再包含 extract，schema 不再暴露提取来源 / 变量名字段
    actions_block = prompt.split("【允许的步骤动作 action】", 1)[1].split("【", 1)[0]
    assert "extract" not in actions_block
    assert "【允许的提取来源" not in prompt
    assert '"extractSource"' not in prompt and '"extractVar"' not in prompt


def test_apply_ai_dedupes_by_name_and_caps_at_twenty(tmp_path: Path) -> None:
    """cases/apply-ai 第二道防线：库内 + 批内按名去重（大小写不敏感），单次至多 20 条。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-dedupe"))
    host = _host()

    applied = rt.handle_invoke(
        "cases/apply-ai",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "origin": "ai",
            "items": [
                _case("Admin Login"),
                _case("ADMIN LOGIN"),  # 与首条批内重名（大小写不敏感）
                _case("管理员登录"),
                _case("密码错误弹窗"),
            ],
        },
    )
    assert applied["ok"] is True
    assert [item["name"] for item in applied["created"]] == ["Admin Login", "管理员登录", "密码错误弹窗"]
    assert applied["skipped"] == [{"name": "ADMIN LOGIN", "reason": "duplicate"}]

    # 第二次整批重放：库内重名全部跳过，不产生重复用例（直接入库链路的幂等兜底）。
    replay = rt.handle_invoke(
        "cases/apply-ai",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "origin": "ai",
            "items": [_case("管理员登录"), _case("密码错误弹窗")],
        },
    )
    assert replay["ok"] is True and replay["created"] == []
    assert [s["name"] for s in replay["skipped"]] == ["管理员登录", "密码错误弹窗"]

    # 单次至多入库 20 条，其余静默不入库（与前端 toast 的 trimmed 口径一致）。
    bulk = rt.handle_invoke(
        "cases/apply-ai",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "origin": "ai",
            "items": [_case(f"批量用例 {index:02d}") for index in range(22)],
        },
    )
    assert bulk["ok"] is True and len(bulk["created"]) == 20


def test_parse_generate_flags_duplicates_and_direct_apply_stays_idempotent(tmp_path: Path) -> None:
    """解析仍按库内重名标 duplicate；直接入库链路对同一批解析结果只落库一次。"""
    mods = _load_modules()
    store_mod, worker_mod = mods["store"], mods["worker"]
    rt = worker_mod.UiAutomationRuntime(store_mod.UiAutomationStore(tmp_path / "ua-parse"))
    host = _host()

    first_parse = rt.handle_invoke(
        "ai/parse-generate",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "content": json.dumps({"cases": [_case("首次登录"), _case("退出登录", "/logout")]}),
        },
    )
    assert first_parse["ok"] is True
    assert all(item["duplicate"] is False for item in first_parse["items"])

    saved = rt.handle_invoke(
        "cases/apply-ai",
        {"_host": host, "projectVersionId": "v-1", "origin": "ai", "items": first_parse["items"]},
    )
    assert saved["ok"] is True and len(saved["created"]) == 2 and saved["skipped"] == []

    # 同一版本再次生成同名用例：解析阶段即标 duplicate，直接入库整批跳过重名。
    second_parse = rt.handle_invoke(
        "ai/parse-generate",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "content": json.dumps({"cases": [_case("首次登录"), _case("个人设置", "/settings")]}),
        },
    )
    assert second_parse["ok"] is True
    flagged = {item["name"]: item["duplicate"] for item in second_parse["items"]}
    assert flagged == {"首次登录": True, "个人设置": False}

    second_apply = rt.handle_invoke(
        "cases/apply-ai",
        {"_host": host, "projectVersionId": "v-1", "origin": "ai", "items": second_parse["items"]},
    )
    assert second_apply["ok"] is True
    assert [item["name"] for item in second_apply["created"]] == ["个人设置"]
    assert second_apply["skipped"] == [{"name": "首次登录", "reason": "duplicate"}]
