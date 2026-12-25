"""
WHTEST-1861 回归：AI 生成用例「以测试用例导入方式」的数据源契约层锁定。

原始缺陷：导入清单错误调用了本插件自己的 cases/list（拿到 UI 自动化用例 UIC-*），
修复后前端经跨插件互操作取 test-cases 的功能用例分页列表（cases.list@1）。本文件锁定
这条链路的声明层事实，防止任何一侧回退：
- ui-automation 清单必须以 optionalConsumes 声明消费 test-cases 的 cases.list@1 / cases.get@1（read）；
- client.apiAllowlist 必须精确声明 host.plugin.call 与 host.plugin.listAvailable；
- 前端取数常量（TC_PLUGIN_ID / EXPORT_CASES_LIST / EXPORT_CASES_GET）必须与清单声明逐字一致。
纯清单 / 源码文本校验，不加载 worker、不起浏览器（非 heavy）。
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from wharttest_contracts.manifest import PluginManifest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
TC_PLUGIN_ID = "com.wharttest.test-cases"


def _manifest_raw() -> dict:
    return yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))


def test_manifest_declares_optional_consumes_for_test_cases_cases_list() -> None:
    """「从『测试用例』导入」的互操作消费必须声明在案（缺声明时网关 403 fail-closed）。"""
    raw = _manifest_raw()
    model = PluginManifest.model_validate(raw)
    consumes = {
        (spec.plugin_id, spec.export): spec
        for spec in (*model.consumes, *model.optional_consumes)
    }
    cases_list = consumes.get((TC_PLUGIN_ID, "cases.list@1"))
    cases_get = consumes.get((TC_PLUGIN_ID, "cases.get@1"))
    assert cases_list is not None, "缺少 test-cases cases.list@1 的消费声明"
    assert cases_list.mode == "read"
    assert cases_get is not None, "缺少 test-cases cases.get@1 的消费声明"
    assert cases_get.mode == "read"


def test_manifest_api_allowlist_declares_interop_bridge_methods() -> None:
    """host.plugin.call / host.plugin.listAvailable 必须精确出现在 apiAllowlist（不隐含）。"""
    raw = _manifest_raw()
    allowlist = (raw.get("client") or {}).get("apiAllowlist") or []
    assert "host.plugin.call" in allowlist
    assert "host.plugin.listAvailable" in allowlist


def test_frontend_import_source_constants_match_manifest_declaration() -> None:
    """前端取数走互操作：目标插件与契约名常量必须指向 test-cases 的 cases.list@1 / cases.get@1。"""
    shared = (PLUGIN_DIR / "frontend" / "src" / "pages" / "ui-automation" / "cases" / "shared.ts").read_text(
        encoding="utf-8"
    )
    plugin_id = re.search(r"TC_PLUGIN_ID = '([^']+)'", shared)
    list_export = re.search(r"EXPORT_CASES_LIST = '([^']+)'", shared)
    get_export = re.search(r"EXPORT_CASES_GET = '([^']+)'", shared)
    assert plugin_id is not None and plugin_id.group(1) == TC_PLUGIN_ID
    assert list_export is not None and list_export.group(1) == "cases.list@1"
    assert get_export is not None and get_export.group(1) == "cases.get@1"
    # 取数必须经 host.plugin.call（互操作网关），而不是本插件的 plugin.invoke 自通道。
    loader = (PLUGIN_DIR / "frontend" / "src" / "pages" / "ui-automation" / "cases" / "AiGenerateDialog.tsx").read_text(
        encoding="utf-8"
    )
    assert "getBridge().pluginCall" in loader


def test_test_cases_plugin_exports_the_consumed_interfaces() -> None:
    """提供方侧事实源：test-cases 清单确实以 read 模式暴露被消费的两个契约。"""
    raw = yaml.safe_load(
        (REPO_ROOT / "bundled-plugins" / "test-cases" / "wharttest.plugin.yaml").read_text(encoding="utf-8")
    )
    model = PluginManifest.model_validate(raw)
    exports = {spec.name: spec for spec in model.exports}
    assert exports["cases.list@1"].mode == "read"
    assert exports["cases.list@1"].action == "cases/list"
    assert exports["cases.get@1"].mode == "read"
    assert exports["cases.get@1"].action == "cases/get"
