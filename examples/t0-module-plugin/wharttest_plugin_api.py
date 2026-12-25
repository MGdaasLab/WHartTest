from __future__ import annotations

from typing import Any

from wharttest_kernel import PluginContext


class ApiTestingModule:
    async def setup(self, ctx: PluginContext, config: dict[str, Any]) -> None:
        ctx.get("projects")
        ctx.contribute(
            "nav.item",
            id="api-testing.nav",
            label="接口测试",
            order=25,
            permission="case.view",
            contract="nav.item@1",
        )
        ctx.contribute(
            "page.route",
            id="api-testing.page",
            label="接口测试",
            order=25,
            permission="case.view",
            contract="page.route@1",
            data={"path": "/api-testing"},
        )
