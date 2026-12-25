"""WHTEST-1514：模型开发插件严禁内联脚本——提示词、契约指南与草稿校验三道闸。

现象：AI 开发的插件用内联 ``<script>`` / ``onclick=`` 写前端，草稿预览沙箱放行内联，安装到平台
后被 ``script-src 'self'`` 的 CSP 拦截，页面按钮全部无效。

修复口径：① 系统提示词补 CSP 红线（JS 外链 + addEventListener）；② 契约指南补规则、外链注释
与最小 HTML 骨架（``t2HtmlSkeletonHtml``）；③ 草稿校验静态扫描内联 ``<script>`` 与内联 ``on*``
事件属性，命中即 fail-closed，保证「初版即可通过安装后运行」。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import wharttest_server
from wharttest_ai.plugin_builder_tools import PLUGIN_BUILDER_SYSTEM_PROMPT
from wharttest_server.plugin_studio import (
    _INLINE_SCRIPT_TAG_RE,
    build_plugin_contract_guide,
)

_T2_MANIFEST = (
    "manifestVersion: 1\n"
    "id: custom.inline-check\n"
    "name: 内联检测\n"
    "version: 0.1.0\n"
    "kind: module\n"
    "tier: T2\n"
    "distribution: source\n"
    "data:\n"
    "  class: none\n"
    "client:\n"
    "  runtime: iframe\n"
    "  entry: ui/index.html\n"
)

_GOOD_HTML = (
    "<!doctype html>\n"
    "<html>\n"
    "<head><meta charset=\"utf-8\"><title>ok</title></head>\n"
    "<body>\n"
    "  <button id=\"go\" type=\"button\">开始</button>\n"
    "  <script src=\"app.js\" defer></script>\n"
    "</body>\n"
    "</html>\n"
)

_INLINE_SCRIPT_HTML = _GOOD_HTML.replace(
    '<script src="app.js" defer></script>',
    '<script>document.getElementById("go").addEventListener("click", () => {});</script>',
)
_INLINE_ATTR_HTML = _GOOD_HTML.replace(
    '<button id="go" type="button">',
    '<button id="go" type="button" onclick="alert(1)">',
)
_COMMENTED_HTML = _GOOD_HTML.replace(
    '<button id="go" type="button">',
    '<!-- 示例：<script>demo</script> 注释里的示例不应误报 -->\n  <button id="go" type="button">',
)


def test_prompt_and_guide_warn_against_inline_scripts() -> None:
    """系统提示词与契约指南都给出 CSP 红线与外链改法（第一、二道闸）。"""
    assert "script-src 'self'" in PLUGIN_BUILDER_SYSTEM_PROMPT
    assert "addEventListener" in PLUGIN_BUILDER_SYSTEM_PROMPT
    guide = build_plugin_contract_guide()
    rules = "\n".join(guide["rules"])
    assert "script-src 'self'" in rules
    assert "外链" in rules
    skeleton = guide.get("t2HtmlSkeletonHtml", "")
    assert '<script src="app.js" defer></script>' in skeleton
    # 骨架正文（剥掉说明注释后）不得出现内联 <script> 元素：直接复用草稿校验的生产正则。
    import re

    skeleton_body = re.sub(r"<!--.*?-->", "", skeleton, flags=re.DOTALL)
    assert not _INLINE_SCRIPT_TAG_RE.search(skeleton_body)
    # 桥接片段自带「保存为外链文件」的引导注释。
    assert "外链" in guide["t2BridgeSnippetJs"]


@pytest.mark.asyncio
async def test_draft_validation_fails_closed_on_inline_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第三道闸：草稿校验对内联 <script> / 内联 on* 属性 fail-closed，外链写法通过。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    studio = rt.plugin_studio

    async def _validate(files: dict[str, str]) -> dict:
        written = await studio.write_draft_files_async(
            draft_id=None,
            files={"wharttest.plugin.yaml": _T2_MANIFEST, **files},
            delete_files=None,
            tenant_id="t-1",
            owner_user_id="u-admin",
        )
        return await studio.validate_and_test_draft_async(
            written["draftId"], tenant_id="t-1", user_id="u-admin"
        )

    try:
        good = await _validate({"ui/index.html": _GOOD_HTML, "ui/app.js": "// ok\n"})
        assert good["valid"] is True, good["errors"]

        bad_script = await _validate({"ui/index.html": _INLINE_SCRIPT_HTML})
        assert bad_script["valid"] is False
        assert any("内联 <script>" in e for e in bad_script["errors"]), bad_script["errors"]
        assert any("外链" in e for e in bad_script["errors"])

        bad_attr = await _validate({"ui/index.html": _INLINE_ATTR_HTML})
        assert bad_attr["valid"] is False
        assert any("内联事件属性" in e for e in bad_attr["errors"]), bad_attr["errors"]
        assert any("addEventListener" in e for e in bad_attr["errors"])

        # HTML 注释里的示例代码不误报（剥离注释后再扫）。
        commented = await _validate({"ui/index.html": _COMMENTED_HTML})
        assert commented["valid"] is True, commented["errors"]
    finally:
        await rt.stop()
