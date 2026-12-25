"""通知跳转到插件页的链接回归（NOTIFICATIONS.md §11.3 第 6 条）。

前端项目层插件页只认 ``/app/projects/:projectId/p/<slug>``，slug 由 composition 分配（显式 ``slug``、
撞名改写后都不等于清单 ``path`` 的末段）。这里锁住三件事：

1. 真实运行时里 ``project_plugin_page_slugs`` 给出的 slug 与 ``composition`` 下发给前端的一致；
2. 插件事件过闸后的链接落在那一个页面上（不再按清单 path 直拼成 404 地址）；
3. 升级前落库的旧格式链接读出时归一到现行路由，其余链接不受影响。

运行时用例照 ``test_plugin_scope_and_placement`` 的做法离线装三个带通知事件的 T1 插件（起真实 worker 子进程）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import PluginNotificationEvent
from wharttest_server import create_app
from wharttest_server import plugin_notifications as ingest_module
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.notifications.links import (
    normalize_legacy_plugin_link,
    project_plugin_page_link,
)
from wharttest_services.notifications.service import CoreNotificationService
from wharttest_services.notifications.store import DELIVERY_COLUMNS
from wharttest_services.oplogs import encode_detail

from tests.test_plugin_scope_and_placement import _install_zip_plugin

TENANT = "t-1"


def _t1_project_plugin(plugin_id: str, *, path: str, slug: str = "") -> str:
    """带一个 ``run.finished`` 通知事件的项目级 T1 插件清单；事件 link 落在页面路由 ``path`` 上。"""
    explicit_slug = f"\n      data:\n        slug: {slug}" if slug else ""
    return f"""manifestVersion: 1
id: {plugin_id}
name: {plugin_id} plugin
version: 1.0.0
apiVersion: "1.x"
kind: module
tier: T1
distribution: source
description: Project plugin that reports a notification event
source:
  repo: https://github.com/acme/{plugin_id}
  ref: v1.0.0
  lockfile: uv.lock
  build: dockerfile
  license: MIT
  checksum: sha256:abcdef123456
entry:
  transport: jsonrpc
  command:
    - python
    - -u
    - worker.py
permissions:
  - project.view
data:
  class: none
client:
  runtime: iframe
  entry: index.html
  sdk: "^2.0"
  scope: project
  placement:
    mode: standalone
  apiAllowlist:
    - host.context
  slots:
    - slot: project.nav.item
      id: {plugin_id}.nav
      label: {plugin_id}
      order: 30
      path: {path}
      permission: project.view
      contract: project.nav.item@1{explicit_slug}
    - slot: project.page.route
      id: {plugin_id}.page
      label: {plugin_id}
      order: 30
      path: {path}
      permission: project.view
      contract: project.page.route@1{explicit_slug}
notifications:
  events:
    - key: run.finished
      title: 执行结束
      titleEn: Run finished
      level: info
      link: {path}
      facts:
        - key: status
          label: 状态
          labelEn: Status
"""


def _admitted_link(rt: Any, plugin_id: str, *, project_id: str, link_query: str = "") -> str:
    """走真实接入闸（作用域、项目、授权、composition 都是运行时自己的），取事件链接。"""
    item = PluginNotificationEvent(
        event="run.finished",
        instance_key="run:r-1",
        project_id=project_id,
        target_name="回归冒烟",
        link_query=link_query,
        facts={"status": "done"},
    )
    with ingest_module._worker_tenant_scope(rt.core.identity, TENANT):
        event = rt.plugin_notifications._admit(
            plugin_id, item, tenant_id=TENANT, nav_overrides=_nav_overrides(rt)
        )
    assert event is not None, rt.plugin_notifications.rejected
    return event.link


def _nav_overrides(rt: Any) -> dict[str, dict[str, Any]]:
    return rt.plugin_nav_store.list_for_tenant(TENANT)


def _page_slugs(rt: Any, project_id: str) -> dict[str, str]:
    return rt.project_plugin_page_slugs(project_id=project_id, nav_overrides=_nav_overrides(rt))


def test_notification_links_follow_the_composition_slugs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)

    with TestClient(app) as client:
        alpha, beta, gamma = "com.acme.alpha", "com.acme.beta", "com.acme.gamma"
        _install_zip_plugin(
            client, plugin_id=alpha, manifest_yaml=_t1_project_plugin(alpha, path="/cases")
        )
        # 与 alpha 同一个页面 path：slug 被改写成带插件名前缀的那个。
        _install_zip_plugin(
            client, plugin_id=beta, manifest_yaml=_t1_project_plugin(beta, path="/cases")
        )
        # 显式 slug 与页面 path 无关。
        _install_zip_plugin(
            client,
            plugin_id=gamma,
            manifest_yaml=_t1_project_plugin(gamma, path="/ignored-path", slug="custom-suite"),
        )
        plugins = (alpha, beta, gamma)
        key = "proj-links"
        created = client.post(
            "/api/v1/projects",
            json={
                "name": "Links",
                "key": key,
                "policy": {
                    "plugins": {
                        "mode": "all",
                        "pluginRules": {pid: {"enabled": True, "access": "full"} for pid in plugins},
                    }
                },
            },
        )
        assert created.status_code == 200, created.text

        expected = {
            f"{alpha}.page": "cases",
            f"{beta}.page": "beta-cases",
            f"{gamma}.page": "custom-suite",
        }
        served = client.get("/api/ui/composition", params={"projectId": key}).json()
        assert {s["id"]: s["data"]["slug"] for s in served["slots"]["project.page.route"]} == expected
        # 与 composition 同源：不签名的那一份给出的 slug 就是前端拿去拼 /p/<slug> 的那一个。
        composed = rt.composition(project_id=key)
        assert {s.id: s.data["slug"] for s in composed.slots["project.page.route"]} == expected
        assert _page_slugs(rt, key) == expected

        # 没勾选这些插件的项目里没有它们的项目层页面：不出 slug（fail closed）。
        other = client.post("/api/v1/projects", json={"name": "Other", "key": "proj-links-other"})
        assert other.status_code == 200, other.text
        assert _page_slugs(rt, "proj-links-other") == {}

        # 插件事件的链接落在 composition 的那一页上；清单 path（/cases、/ignored-path）不再直接进地址。
        links = {
            pid: _admitted_link(rt, pid, project_id=key, link_query="?runId=run-1") for pid in plugins
        }
        assert links == {
            alpha: f"/app/projects/{key}/p/cases?runId=run-1",
            beta: f"/app/projects/{key}/p/beta-cases?runId=run-1",
            gamma: f"/app/projects/{key}/p/custom-suite?runId=run-1",
        }

        # 项目把 beta 的授权撤掉：页面从 composition 里消失，闸也在拼链接之前就拒绝（不会带着别的项目的 slug 放行）。
        revoked = client.put(
            f"/api/v1/projects/{key}/policy",
            json={
                "plugins": {
                    "mode": "all",
                    "pluginRules": {
                        pid: {"enabled": pid != beta, "access": "full"} for pid in plugins
                    },
                }
            },
        )
        assert revoked.status_code == 200, revoked.text
        assert _page_slugs(rt, key) == {
            f"{alpha}.page": "cases",
            f"{gamma}.page": "custom-suite",
        }
        denied = rt.plugin_notifications._admit(
            beta,
            PluginNotificationEvent(
                event="run.finished", instance_key="run:r-1", project_id=key, link_query=""
            ),
            tenant_id=TENANT,
            nav_overrides=_nav_overrides(rt),
        )
        assert denied is None
        assert rt.plugin_notifications.rejected["project_plugin_denied"] == 1


def test_project_plugin_page_link_quotes_each_segment() -> None:
    assert (
        project_plugin_page_link("proj-1", "api-testing", "?runId=run-1")
        == "/app/projects/proj-1/p/api-testing?runId=run-1"
    )
    assert project_plugin_page_link("a/b", "c d") == "/app/projects/a%2Fb/p/c%20d"


def test_legacy_plugin_links_normalize_to_the_current_route() -> None:
    owner = {"plugin_id": "com.x.p", "project_id": "proj-1"}
    # 升级前的形状：项目 id 之后直接跟清单 path。
    assert (
        normalize_legacy_plugin_link("/app/projects/proj-1/api-testing?run=RUN-3", **owner)
        == "/app/projects/proj-1/p/api-testing?run=RUN-3"
    )
    assert (
        normalize_legacy_plugin_link("/app/projects/proj-1/api-testing", **owner)
        == "/app/projects/proj-1/p/api-testing"
    )
    assert (
        normalize_legacy_plugin_link("/app/projects/proj-1/api-testing/runs", **owner)
        == "/app/projects/proj-1/p/api-testing"
    )
    # 现行格式、平台级插件、项目列表、空链接：原样返回。
    for link in (
        "/app/projects/proj-1/p/api-testing?runId=run-1",
        "/app/api-testing?x=1",
        "/app/projects",
        "",
    ):
        assert normalize_legacy_plugin_link(link, **owner) == link
    # 插件页与宿主内置模块同名（/p/ 段隔开的命名空间）：带插件归属的照常归一。
    assert (
        normalize_legacy_plugin_link("/app/projects/proj-1/overview", **owner)
        == "/app/projects/proj-1/p/overview"
    )
    # 不带插件归属（宿主自己的事件），或链接里的项目与事件的项目对不上：不动。
    assert (
        normalize_legacy_plugin_link(
            "/app/projects/proj-1/overview", plugin_id="", project_id="proj-1"
        )
        == "/app/projects/proj-1/overview"
    )
    assert (
        normalize_legacy_plugin_link("/app/projects/proj-9/api-testing", **owner)
        == "/app/projects/proj-9/api-testing"
    )


def test_delivery_view_serves_legacy_plugin_links_normalized() -> None:
    """收件箱 / 发送记录读出的链接已归一：存量通知点开落在现行页面路由上。"""
    row: dict[str, Any] = {column: "" for column in DELIVERY_COLUMNS}
    row.update(
        {
            "id": "ntf-legacy",
            "event": "com.x.p/run.finished",
            "link": "/app/projects/proj-1/api-testing?run=RUN-3",
            "payload_json": encode_detail({"pluginId": "com.x.p", "projectId": "proj-1"}),
        }
    )
    assert CoreNotificationService._delivery_view(row, {})["link"] == (
        "/app/projects/proj-1/p/api-testing?run=RUN-3"
    )
    # 不是插件事件的行（没有 pluginId）不改，哪怕形状碰巧像。
    row["payload_json"] = encode_detail({"projectId": "proj-1"})
    row["link"] = "/app/projects/proj-1/overview"
    assert CoreNotificationService._delivery_view(row, {})["link"] == "/app/projects/proj-1/overview"
