"""WHTEST-912 / 913 / 1093：出网白名单前端的收口。

- 输入框回车必须带 IME 组词守卫（组词态回车是选词，不是提交条目）；
- CIDR 前缀上限按地址族判：IPv4 ≤ 32、IPv6 ≤ 128，不再统一放宽到 128；
- 白名单是基座能力（任何声明 ``outbound:http`` 的项目级插件），提示文案不得
  只写接口测试插件；提示与输入行之间要给 3px 聚焦环留出间距。

前端逻辑跑不进 pytest，这里沿用本仓的源码结构断言模式（对齐
``test_project_layer_current_project_sync.py``）：锁住决定点的形状，行为真值由
typecheck / build 与服务端裁决兜底。
"""

from __future__ import annotations

import re
from pathlib import Path

WEB_SRC = Path(__file__).resolve().parents[1] / "apps" / "web" / "src"
DRAWER_PANES = "pages/projects/ProjectsPage.drawer.panes.tsx"
DRAWER_CSS = "pages/projects/ProjectsPage.drawer.css"
PROJECTS_I18N = "pages/projects/ProjectsPage.i18n.ts"
POLICY_TYPES = "pages/projects/ProjectsPage.types.ts"

ON_KEY_DOWN_RE = re.compile(r"onKeyDown=\{\(event\) => \{.*?\}\}", re.DOTALL)


def _read(rel: str) -> str:
    return (WEB_SRC / rel).read_text(encoding="utf-8")


def test_every_enter_handler_guards_ime_composition() -> None:
    """WHTEST-912：该文件里所有 Enter 分支都必须带 ``!event.nativeEvent.isComposing``（成员 + 出网白名单两个输入框）。"""
    source = _read(DRAWER_PANES)
    enter_blocks = [
        block for block in ON_KEY_DOWN_RE.findall(source) if "event.key === 'Enter'" in block
    ]
    assert len(enter_blocks) == 2, f"期望成员与出网白名单两个 Enter 处理块，实得 {len(enter_blocks)}"
    for block in enter_blocks:
        assert "!event.nativeEvent.isComposing" in block, "Enter 分支缺 IME 组词守卫"


def test_cidr_prefix_limit_follows_address_family() -> None:
    """WHTEST-913：IPv4 网段前缀上限 32，IPv6（宽松字符集）网段前缀上限 128，不再统一放宽。"""
    source = _read(POLICY_TYPES)
    body = source[source.index("function isValidOutboundTarget") :]
    assert re.search(r"if \(isValidIpv4\(addr\)\) return bits <= 32;", body), "IPv4 分支缺 ≤32 前缀判定"
    assert re.search(
        r"return bits <= 128 && /\^\[0-9A-Fa-f:\.\]\+\$/\.test\(addr\);", body
    ), "IPv6 分支缺 ≤128 前缀判定"
    # 旧实现「前缀统一放宽到 128」的单一判定不得回归。
    assert "bits > 128" not in body


def test_outbound_whitelist_hint_is_plugin_agnostic() -> None:
    """WHTEST-1093：白名单对声明 ``outbound:http`` 的插件一律生效，提示不得只写接口测试插件。"""
    source = _read(PROJECTS_I18N)
    assert "插件的出网请求只会访问清单内的目标" in source, "中文提示缺全插件口径"
    assert "Plugins may only reach targets on this list for outbound requests" in source, (
        "英文提示缺全插件口径"
    )
    # 旧的「只有接口测试插件」口径不得回归。
    assert "接口测试插件的调试与批量执行" not in source
    assert "The API testing plugin may only reach" not in source


def test_outbound_input_row_keeps_room_for_focus_ring() -> None:
    """WHTEST-1093：输入行与上方提示保留间距，3px 聚焦环不得压住上一行文字。"""
    assert "prj-subtoolbar prj-subtoolbar--outbound" in _read(DRAWER_PANES), (
        "出网白名单输入行缺专用类名"
    )
    block = re.search(r"\.prj-subtoolbar--outbound\s*\{[^}]*\}", _read(DRAWER_CSS))
    assert block is not None, "缺少出网白名单输入行的间距规则"
    assert "margin-block-start: 10px" in block.group(0), "间距规则需给聚焦环留出 10px 空间"
