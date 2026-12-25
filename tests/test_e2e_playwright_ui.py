"""React 前端托管验收（静态页移除后的轻量端到端断言）。

覆盖范围：
1. React 是唯一前端入口：`/`、`/app`、`/app/*` 深链都返回 React 入口文档；
2. 旧静态页与旧静态资源（/pages/*.html、/assets/js/*、/assets/css/*、/assets/img/*）返回 404；
3. 构建产物（/app/assets/*.js、*.css 与 logo）可正常加载，不产生 404 资源；
4. /index.html 旧入口 307 回到 `/`；/api 接口保持独立，不参与 SPA 回落。

说明：本用例只依赖 httpx/TestClient 与本地构建产物 apps/web/dist，
不再依赖 Windows 路径、Chrome 可执行文件或 Playwright。
未构建 dist 时整体 skip（构建命令：`pnpm -C apps/web run build`）。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import wharttest_server
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
DIST_DIR = REPO_ROOT / "apps" / "web" / "dist"
SPA_ENTRY = DIST_DIR / "app.html"

pytestmark = pytest.mark.skipif(
    not SPA_ENTRY.exists(),
    reason="apps/web/dist 未构建：先执行 pnpm -C apps/web run build",
)

SETTINGS_SLUGS = [
    "users",
    "orgs",
    "roles",
    "apikeys",
    "models",
    "mcp",
    "skills",
    "approvals",
    "sops",
    "quickchat",
    "appearance",
    "storage",
    "runtime",
]

DEEP_LINKS = [
    "/",
    "/app",
    "/app/dashboard",
    "/app/chat",
    "/app/plugin-market",
    "/app/notifications",
    "/app/nodes",
    "/app/projects",
    "/app/security/oplogs",
    *(f"/app/settings/{slug}" for slug in SETTINGS_SLUGS),
    # 项目层深链（/app/projects/:id/<模块> 与项目层插件路由 /app/projects/:id/p/<slug>）：服务端 /app/* 同样回落到 React 入口
    # 策略配置拆成四个子页（policy/tools 等），旧单页 /policy 由前端隐藏路由重定向到 policy/tools，深链同样可达。
    *(
        f"/app/projects/demo-project/{segment}"
        for segment in (
            "overview",
            "versions",
            "repos",
            "secrets",
            "settings",
            "members",
            "policy",
            "policy/tools",
            "policy/plugins",
            "policy/models",
            "policy/outbound",
        )
    ),
    "/app/projects/demo-project/p/case-hub",
]

# React 入口标记：挂载点 + 构建产物的 /app/assets 前缀。
REACT_MARKERS = ('<div id="root">', "/app/assets/")


@pytest.fixture(scope="module")
def client() -> TestClient:
    app = wharttest_server.create_app()
    with TestClient(app) as test_client:
        yield test_client


def test_react_is_the_only_entry(client: TestClient) -> None:
    """`/` 与全部 /app/* 深链都返回 React 入口文档（200），且首帧启动页含主题/无障碍加载器。"""
    for path in DEEP_LINKS:
        response = client.get(path)
        assert response.status_code == 200, f"{path} -> {response.status_code}"
        body = response.text
        assert "<!DOCTYPE html>" in body, f"{path} 不是 HTML 文档"
        for marker in REACT_MARKERS:
            assert marker in body, f"{path} 缺少 React 入口标记 {marker!r}"
    entry = SPA_ENTRY.read_text(encoding="utf-8")
    for boot_marker in (
        'class="app-boot"',
        'class="app-boot-spinner"',
        "prefers-reduced-motion",
        "color-scheme: light dark",
    ):
        assert boot_marker in entry, f"入口文档缺少首帧启动页优化标记：{boot_marker!r}"


def test_removed_static_pages_return_404(client: TestClient) -> None:
    """旧静态页与旧静态资源目录已删除，访问必须 404（而不是回落到 SPA）。"""
    legacy_paths = [
        "/pages/index.html",
        "/pages/platform.html",
        "/pages/login.html",
        "/pages/projects.html",
        "/pages/system-management.html",
        "/assets/js/shell.js",
        "/assets/js/api-bridge.js",
        "/assets/js/theme-init.js",
        "/assets/css/theme.css",
        "/assets/img/logo.svg",
    ]
    for path in legacy_paths:
        response = client.get(path)
        assert response.status_code == 404, f"{path} 应已移除，实际 {response.status_code}"


def test_built_assets_and_logo_are_served(client: TestClient) -> None:
    """入口文档引用的构建产物（js / css）与 logo 资源均可加载（无 404）。"""
    entry = SPA_ENTRY.read_text(encoding="utf-8")
    referenced = set(re.findall(r'/app/assets/[^"' + "'" + r' >]+', entry))
    assert referenced, "入口文档未引用任何 /app/assets 资源"

    kinds = {"js": 0, "css": 0}
    for url in sorted(referenced):
        response = client.get(url)
        assert response.status_code == 200, f"{url} -> {response.status_code}"
        suffix = url.rsplit(".", 1)[-1]
        if suffix in kinds:
            kinds[suffix] += 1
    assert kinds["js"] >= 1, f"入口文档缺少 js 产物引用：{sorted(referenced)}"
    assert kinds["css"] >= 1, f"入口文档缺少 css 产物引用：{sorted(referenced)}"

    logo_files = sorted((DIST_DIR / "assets").glob("logo-*.svg"))
    assert logo_files, "构建产物缺少 logo（apps/web/src/assets/logo.svg 未被打进 dist）"
    logo_url = f"/app/assets/{logo_files[0].name}"
    logo_response = client.get(logo_url)
    assert logo_response.status_code == 200, f"{logo_url} -> {logo_response.status_code}"
    assert "svg" in logo_response.text.lower(), "logo 资源不是 SVG 内容"


def test_model_config_page_has_module_routing_panel_with_two_modules(client: TestClient) -> None:
    """模型配置页恢复「按模块分配模型」面板，且模块只保留基座两个。

    面板由 /api/v1/ai/module-routing 驱动：接口返回恰好 llm_chat / chat_title_summary；
    前端构建产物里也必须有该面板（不是"下线"状态）。
    """
    routing = client.get("/api/v1/ai/module-routing")
    assert routing.status_code == 200
    body = routing.json()
    assert [row["module"] for row in body["items"]] == ["llm_chat", "chat_title_summary"]
    assert body["total"] == 2

    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in ("按模块分配模型", "mcfg-routing", "module-routing"):
        assert marker in bundle, f"模型配置页缺少按模块分配模型面板：{marker!r}"
    # 面板由接口驱动（模块数由后端注册表决定），前端不得内置历史业务域模块的行。
    for legacy_module in ("requirement_review", "testcase_generation", "knowledge_graph"):
        assert legacy_module not in bundle, f"模型配置页仍在硬编码已下线模块：{legacy_module!r}"


def test_model_pool_page_renders_provider_cards_and_model_rows(client: TestClient) -> None:
    """模型池页是「服务商卡片 → 可展开模型行」两级结构（docs/PROPOSAL-model-providers.md §8 MR2）。

    前端已按 MR2 重写；MR1 的服务商读写接口还没有后端实现，所以这里只断言构建产物里的
    结构与文案标记，不调用 /api/v1/ai/providers*（避免依赖尚未交付的后端）。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    markers = (
        "新建服务商",
        "模型池",
        "未归属服务商",
        "添加模型",
        "拉取模型列表",
        "从远端列表多选",
        "/api/v1/ai/providers",
        "/models/batch",
        "/fetch-models",
        "mcfg-pvdr",
        "mcfg-row-form",
        "mcfg-remote-grid",
    )
    for marker in markers:
        assert marker in bundle, f"模型池页缺少服务商卡片/模型行标记：{marker!r}"

    css = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.css"))
    )
    assert css, "构建产物缺少 css"
    for selector in (".mcfg-pvdr-list", ".mcfg-row-grid", ".mcfg-remote-item"):
        assert selector in css, f"模型池样式缺少选择器：{selector!r}"

    models_dir = REPO_ROOT / "apps" / "web" / "src" / "pages" / "settings" / "panes" / "models"
    pane_source = (models_dir / "ModelConfigPane.tsx").read_text(encoding="utf-8")
    assert "<ProviderCard" in pane_source, "模型池页必须按服务商渲染卡片"
    card_source = (models_dir / "ProviderCard.tsx").read_text(encoding="utf-8")
    assert "<ProviderModelRow" in card_source, "服务商卡片必须渲染可展开的模型行"

def test_operation_logs_page_is_built_into_bundle(client: TestClient) -> None:
    """操作日志/模型请求页已进构建产物：深链可达、操作日志挂 system 分组、模型请求挂智能中心分组，且不再存在独立 security 菜单组。"""
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in ("操作日志", "security-oplogs", "/api/v1/security/oplogs", "模型请求", "security-llmlogs", "/api/v1/security/llm-logs"):
        assert marker in bundle, f"操作日志/模型请求页缺少构建标记：{marker!r}"
    system_group = re.search(r"\{[^{}]*key:\s*\"system\"[^{}]*\}", bundle)
    assert system_group and "security-oplogs" in system_group.group(0), (
        "侧栏「系统管理」分组缺少 security-oplogs"
    )
    ai_group = re.search(r"\{[^{}]*key:\s*\"ai\"[^{}]*items:\s*\[[^{}]*\}", bundle)
    assert ai_group and "security-llmlogs" in ai_group.group(0), (
        "侧栏「智能中心」分组缺少 security-llmlogs"
    )
    assert not re.search(r"\{[^{}]*key:\s*\"security\"[^{}]*items:\s*\[", bundle), (
        "构建产物仍存在已撤销的独立 security 侧栏分组"
    )

    oplogs = client.get("/api/v1/security/oplogs")
    assert oplogs.status_code in (200, 401, 403), oplogs.status_code
    llmlogs = client.get("/api/v1/security/llm-logs")
    assert llmlogs.status_code in (200, 401, 403), llmlogs.status_code


def test_dashboard_page_is_built_into_bundle(client: TestClient) -> None:
    """平台层 · 仪表盘页已进构建产物：bundle 含路由契约与聚合接口标记，且概览接口返回 200。"""
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in ("仪表盘", "page.dashboard@1", "/api/v1/dashboard/overview", "今日通知投递", "近 24h 操作日志", "流程 SOP"):
        assert marker in bundle, f"仪表盘页缺少构建标记：{marker!r}"
    # 仪表盘配色禁用紫/靛紫系，保持蓝/青/绿/琥珀/中性灰克制视觉。
    dashboard_dir = REPO_ROOT / "apps" / "web" / "src" / "pages" / "dashboard"
    dashboard_css = (dashboard_dir / "DashboardPage.css").read_text(encoding="utf-8")
    dashboard_sources = "\n".join(
        p.read_text(encoding="utf-8")
        for p in sorted(dashboard_dir.glob("*.ts*"))
    )
    assert dashboard_sources, "pages/dashboard 缺少源码文件"
    for forbidden in ("--purple", "--indigo", "is-purple", "is-indigo"):
        assert forbidden not in dashboard_css, f"DashboardPage.css 不应包含紫色系标记：{forbidden!r}"
        assert forbidden not in dashboard_sources, f"Dashboard 源码不应包含紫色系标记：{forbidden!r}"

    overview = client.get("/api/v1/dashboard/overview")
    assert overview.status_code == 200, overview.status_code


def test_notification_management_page_and_bell_are_built_into_bundle(client: TestClient) -> None:
    """通知管理页、顶栏通知中心与账号设置弹窗已进构建产物（防"只加路由忘建页面"或"铃铛没挂进壳层"）。

    「通知管理」归入「系统管理」子菜单（首条，路由 /app/notifications 与契约 services.notifications@1 不变），
    左侧一级栏不再有独立的 notifications 分组；存储与数据 / 环境依赖 / 操作日志在系统管理子菜单内改以
    展示型小节「运维管理」收纳（不新增一级分组）；「用户管理」一级分组整体并入系统管理，子菜单按两个展示型小节收纳：
    用户与权限 → 运维管理；原中间层 services（「运行中心」）分组已移除。
    个人的外观与语言 / 对话形象不再是侧栏页面：搬进右上角头像菜单的「账号设置」弹窗，两条旧地址保留为深链落点（hidden）。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "通知管理", "services.notifications@1", "/api/v1/notifications", "通知策略", "发送记录", "新增策略", "通知对象",
    ):
        assert marker in bundle, f"通知管理页缺少构建标记：{marker!r}"
    assert not re.search(r"\{[^{}]*key:\s*\"notifications\"", bundle), (
        "左侧一级栏不应再有独立的 notifications 分组（已并入系统管理子菜单）"
    )
    assert not re.search(r"\{[^{}]*key:\s*\"services\"[^{}]*items:\s*\[", bundle), (
        "构建产物仍存在已撤销的中间层 services 侧栏分组"
    )
    ai_group = re.search(r"\{[^{}]*key:\s*\"ai\"[^{}]*items:\s*\[[^{}]*\}", bundle)
    assert ai_group and "智能中心" in ai_group.group(0), "侧栏 ai 分组名称未更新为「智能中心」"
    # 一级主菜单默认顺序（工作区 → 核心能力 → 平台治理）与二级菜单关键顺序回归防漂移。
    nav_keys_expected = [
        "dashboard",
        "workspace",
        "ai",
        "plugin-market",
        "nodes",
        "system",
    ]
    positions = []
    for key in nav_keys_expected:
        # system 分组带 sections 小节字段，items 数组后不再紧跟右括号：统一只断言到 items 数组为止。
        match = re.search(rf'\{{[^{{}}]*key:\s*"{key}"[^{{}}]*items:\s*\[[^{{}}]*\]', bundle)
        assert match, f"构建产物缺少一级侧栏分组 {key!r}"
        positions.append(match.start())
    assert positions == sorted(positions), f"一级侧栏默认顺序漂移：{nav_keys_expected}"
    assert "menu-tier-divider" in bundle, "构建产物缺少三段式侧栏视觉分隔线"
    ai_items = re.findall(r'"([a-z]+-[a-z]+)"', ai_group.group(0))
    assert ai_items == [
        "settings-models",
        "security-llmlogs",
        "settings-mcp",
        "settings-skills",
        "settings-sops",
    ], f"智能中心二级菜单顺序不符（工具默认权限已搬进账户菜单）：{ai_items}"
    system_group = re.search(r"\{[^{}]*key:\s*\"system\"[^{}]*items:\s*\[[^{}]*\]", bundle)
    assert system_group, "构建产物缺少 system 分组"
    system_items = re.findall(r'"([a-z]+-[a-z]+)"', system_group.group(0))
    assert system_items == [
        "settings-users",
        "settings-orgs",
        "settings-roles",
        "settings-storage",
        "settings-runtime",
        "security-oplogs",
    ], f"系统管理二级菜单顺序不符：{system_items}"
    # 通知管理是平台级的通道 / 策略 / 发送记录，留在系统管理首条（findall 抓不到无连字符 id）；
    # 个人的外观与语言 / 对话形象不在侧栏：搬进了右上角头像菜单的「账号设置」弹窗。
    system_text = system_group.group(0)
    assert system_text.index('"notifications"') < system_text.index('"settings-users"'), (
        "系统管理子菜单首条应为「通知管理」（notifications）"
    )
    for personal_id in ("settings-appearance", "settings-quickchat"):
        assert personal_id not in system_text, f"个人设置 {personal_id} 不应再出现在系统管理子菜单"
    # 系统管理子菜单按两个展示型小节收纳（不新增一级分组）：用户与权限 → 运维管理；「个人设置」小节随个人设置搬家下线。
    assert re.search(
        r'sections:\s*\[\s*\{label:\s*"用户与权限"[^{}]*\},\s*\{label:\s*"运维管理"',
        bundle,
    ), "构建产物缺少系统管理子菜单的 用户与权限 / 运维管理 两个小节"
    assert "个人设置" not in bundle, "「个人设置」小节已随个人设置搬进「账号设置」弹窗，构建产物不应再有"
    assert "subnav-section-title" in bundle and "is-indented" in bundle, "构建产物缺少小节标题 / 缩进样式类"
    # 「用户管理」一级分组整体并入系统管理（治理三条收在「用户与权限」小节）；API 密钥 / MCP 服务器 / 工具默认权限都收进账号设置弹窗。
    assert not re.search(r"\{[^{}]*key:\s*\"permissions\"", bundle), "左侧一级栏不应再有独立的 permissions 分组"
    assert re.search(r'id:\s*"settings-apikeys"[^{}]*hidden:\s*!0', bundle), "API 密钥路由应转 hidden（账号设置深链落点）"
    assert re.search(r'id:\s*"settings-approvals"[^{}]*hidden:\s*!0', bundle), "工具默认权限路由应转 hidden（账号设置深链落点）"
    # 外观与语言 / 对话形象：地址与页面契约保留（通知深链 / 书签仍可用），但转 hidden 深链落点——命中即打开账号设置弹窗的对应分区。
    assert re.search(r'id:\s*"settings-appearance"[^{}]*contract:\s*"settings\.appearance@1"[^{}]*hidden:\s*!0', bundle), (
        "外观与语言路由应转 hidden（账号设置深链落点）"
    )
    assert re.search(r'id:\s*"settings-quickchat"[^{}]*contract:\s*"settings\.quickchat@1"[^{}]*hidden:\s*!0', bundle), (
        "对话形象路由应转 hidden（账号设置深链落点）"
    )
    # 压缩后 push 块的 id 走变量引用，用账户组字面量条目数断言面板接线不丢：
    # MCP 服务器 + API 密钥 + 工具默认权限各一处，外观与语言 / 对话形象共用一处循环。
    assert len(re.findall(r'groupKey:\s*"account"', bundle)) >= 4, (
        "命令面板账户组应保留 MCP 服务器、API 密钥、工具默认权限、外观与语言与对话形象条目"
    )
    for marker in (
        "settings.runtime@1",
        "/api/v1/system/runtime-env",
        "环境依赖",
        "插件开发模式",
        "Plugin Builder",
        "/api/v1/plugin-studio/drafts",
    ):
        assert marker in bundle, f"插件开发/环境依赖页缺少构建标记：{marker!r}"
    # 顶栏通知中心（铃铛）对所有登录成员开放：未读数、已读、全部已读三类接口要打进 bundle
    # （压缩后路径是「基址 + 后缀」的模板字符串，按后缀断言）。
    for marker in ("/me/unread-count", "/me/read-all", "通知，"):
        assert marker in bundle, f"通知中心缺少构建标记：{marker!r}"
    # 账号设置弹窗（头像菜单 →「账号设置」）与它的七个分区打进 bundle：分区按需加载，是独立 chunk，一并读入。
    # 铃铛页脚不再有「通知设置」「通知管理」入口——个人通知设置只从账号设置进。
    for marker in ("账号设置", "Account settings", "/api/v1/me/ui-prefs/appearance", "/me/preferences", "通知设置", "对话形象"):
        assert marker in bundle, f"账号设置弹窗缺少构建标记：{marker!r}"
    assert "ncn-popover" in bundle, "构建产物缺少顶栏通知中心（铃铛下拉）"
    for gone in ("footerSettings", "footerManage"):
        assert gone not in bundle, f"铃铛页脚的设置类入口应已下线：{gone!r}"

    # 管理接口与个人收件箱都挂在 /api 下，不被 SPA 回落遮蔽。
    meta = client.get("/api/v1/notifications/meta")
    assert meta.status_code in (200, 401, 403), meta.status_code
    inbox = client.get("/api/v1/notifications/me")
    assert inbox.status_code in (200, 401), inbox.status_code


def test_execution_nodes_page_and_chat_picker_are_built_into_bundle(client: TestClient) -> None:
    """执行节点页（一级主菜单直达）与对话页节点选择器已进构建产物。"""
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in ("执行节点", "services.nodes@1", "/api/v1/nodes", "接入节点", "wharttest-node"):
        assert marker in bundle, f"执行节点页缺少构建标记：{marker!r}"
    nodes_group = re.search(r"\{[^{}]*key:\s*\"nodes\"[^{}]*items:\s*\[[^{}]*\}", bundle)
    assert nodes_group, "构建产物里找不到一级侧栏 nodes 分组"
    assert "执行节点" in nodes_group.group(0), "侧栏 nodes 分组名称应为「执行节点」"
    assert not re.search(r"alwaysShowSubnav:\s*(?:!0|true)", nodes_group.group(0)), (
        "侧栏「执行节点」应为单条目点击直达，不应常驻右列子菜单"
    )

    nodes = client.get("/api/v1/nodes")
    assert nodes.status_code in (200, 401, 403), nodes.status_code


def test_legacy_index_html_redirects_to_root(client: TestClient) -> None:
    """旧静态入口 /index.html 已删除，重定向到 React 入口 /。"""
    response = client.get("/index.html", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/"


def test_api_routes_are_not_shadowed_by_spa(client: TestClient) -> None:
    """/api 与未知 API 路径不参与 SPA 回落。"""
    composition = client.get("/api/ui/composition")
    assert composition.status_code == 200
    assert composition.json()["schemaVersion"] == 1

    unknown_api = client.get("/api/definitely-not-a-route")
    assert unknown_api.status_code == 404


def test_project_layer_shell_is_built_into_bundle() -> None:
    """项目层外壳与 8 个模块页已进构建产物（防"只加路由忘建页面"）。

    标记用项目层引入的串：8 个模块的页面契约名与三个分组 key——
    project-overview 同时是「项目概览」单条目分组的路由 id，project-config 是「项目配置」分组，
    project-environments 是「环境」一级分组。
    构建产物（esbuild 压缩）里的字符串字面量统一是双引号，所以标记不带引号、只断言子串。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "project.overview@1",
        "project.versions@1",
        "project.repos@1",
        "project.secrets@1",
        "project.environments@1",
        "project.settings@1",
        "project.members@1",
        "project.policy@1",
        "project-overview",
        "project-config",
        "project-environments",
        # 策略配置四个子页的路由 id（页内页签取消后拆成四个条目）与旧单页重定向。
        "project-policy-tools",
        "project-policy-plugins",
        "project-policy-models",
        "project-policy-outbound",
        "project-policy",
    ):
        assert marker in bundle, f"项目层缺少构建标记：{marker!r}"


def test_project_secrets_page_is_built_into_bundle() -> None:
    """凭据配置页（项目层第一个真实页面）已进构建产物（防"只加路由忘建页面"）。

    标记按设计稿 §12.2 固定：页面独有的 zh 文案、写入口的能力位与错误码映射。「凭据配置」本身是
    路由表标签、原来就在 bundle 里（上一个用例已断言），拿它当标记恒真，所以不用。
    密钥接口不被 SPA 回落遮蔽的断言见 test_project_secrets_api_is_json_not_shadowed_by_spa。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "新建凭据",  # 页头按钮与先选类型的弹窗标题
        "数据库凭证",  # 第三类密文：「类型」列的标签与新建时的选项（pages/project/secrets/SecretsPage.copy.ts）
        "project.secret.manage",  # 写入口按它显隐（pages/project/shared/useConfigCaps.ts）
        "secret_name_conflict",  # 错误码映射（pages/project/shared/configErrors.ts）
        "键值对",  # 三类密文前的既有类别（SecretsPage.copy.ts）
        "invalid_items",  # 键入校验的错误码映射（pages/project/shared/configLookup.ts）
    ):
        assert marker in bundle, f"凭据配置页缺少构建标记：{marker!r}"

    # 路径后缀在压缩产物里是「基址 + 后缀」的模板字符串（`${projectPath(id)}/secrets`）。裸串 `/secrets`
    # 在别处也有（…/secrets/<id> 一类路径），光看裸串可能恒真；压缩后的标识符每次构建都会变，所以只认形状：
    # `${` + 一次函数调用 + `)}` + 后缀 + 反引号。
    suffix_pattern = r"\$\{[A-Za-z_$][\w$]*\([A-Za-z_$][\w$]*\)\}%s`"
    assert re.search(suffix_pattern % re.escape("/secrets"), bundle), (
        "密钥接口的路径后缀 '/secrets' 没有以「基址 + 后缀」的模板字符串出现在构建产物里"
    )


def test_settings_apikeys_page_is_built_into_bundle() -> None:
    """API 密钥页（账号设置弹窗分区，深链 /app/settings/apikeys：列表、新建令牌的「表单 → 已签发」两态弹窗、撤销确认）已进构建产物
    （防"只加路由忘建页面"）。撤销即删除：没有单独的删除入口，产物里不该再有物理删除路由。

    标记只取页面独有的串：页头按钮 / 弹窗标题与「令牌只显示这一次」提示（pages/settings/panes/apikeys/ApiKeyManagement.copy.ts）、
    错误码映射（ApiKeyManagement.api.ts）、接口基址、页面契约名，以及页面底部
    `settings.section` 的 contextData `scope:"apikeys"`。「API 密钥」本身是路由表标签（宿主词典，另有断言），不用。
    （新建 / 撤销自 2026-12-23 起登录即可，bundle 里不再有 apikey.create / apikey.delete 能力位串。）
    页面流程的纯逻辑（范围树归约、归一化）在 apps/web/tests/apiKeyScopes.test.ts，由 tests/test_ui_plugin_sdk_node.py 执行；
    深链 `/app/settings/apikeys` 的托管断言在 test_react_is_the_only_entry（DEEP_LINKS）。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "settings.apikeys@1",  # 页面契约（routes.ts）
        "settings-apikeys",  # 路由 id / data-page
        "新建令牌",  # 页头按钮与弹窗标题
        "令牌只显示这一次",  # 已签发态的提示（只在这个弹窗里）
        "撤销令牌",  # 撤销确认弹窗标题
        "api_key_limit_reached",  # 错误码映射（ApiKeyManagement.api.ts）
        "/api/v1/api-keys",  # 接口基址
        'scope:"apikeys"',  # settings.section 的 contextData（页面底部）
    ):
        assert marker in bundle, f"API 密钥页缺少构建标记：{marker!r}"
    assert "/permanent" not in bundle, "API 密钥页不该再有单独的物理删除入口（撤销即删除）"


def test_project_versions_page_is_built_into_bundle() -> None:
    """版本控制页（列表、新建 / 编辑、详情、锁定前的锚点核对、对比与对比详情、对比详情下方的差异说明、
    页头刷新与已进构建产物（防"只加路由忘建页面"）。

    只验证页面在产物里；流程逻辑不在浏览器里跑（仓库没有浏览器自动化依赖）——版本列表共享 store 的重拉规则、
    「当前版本」偏好的回落规则、保存失败分类、版本动作的落点与状态迁移在 apps/web/tests/versionStore.test.ts、
    versionPreference.test.ts、versionsPageFlow.test.ts，由 tests/test_ui_plugin_sdk_node.py 执行（对比详情的锚点对齐 / 按仓库分组 /
    行状态在 versionsCompare.test.ts，同一处执行）；弹窗、Toast 与列表重拉的接线在仓外浏览器冒烟里验。

    标记只取页面独有的 zh 文案：「新建版本」「版本控制」「暂无版本」等是路由表标签或顶栏切换器的文案（宿主词典，
    另有用例断言），写入口的能力位 `project.version.manage` 与错误码映射在共用件里（`useConfigCaps.ts` / `configErrors.ts`，
    密钥页一并打进 bundle），拿它们当标记会恒真。深链 `/app/projects/{id}/versions` 的托管断言在
    test_react_is_the_only_entry（DEEP_LINKS）。

    页面底部两个项目层扩展槽位的 contextData（`scope:"versions"` / `page:"project-versions"`）也是页面独有的标记：没有贡献时
    Slot 什么都不渲染，DOM 上看不到，只认源码（tests/test_project_layer_current_project_sync.py）与这里的产物。
    对比详情（VersionsPage.compareDetails.tsx）的标记同样只取它独有的：「未取到」「合计」「参与人」在别的页面的文案里也出现
    （审批页的工具清单提示、概览卡），不拿它们当标记。
    差异说明（VersionsPage.changeDocSection.tsx，对比表下方）照同一口径只取它独有的：「正在生成…」「重新生成」在快捷对话、
    仓库页等别处也有，不拿它们当标记；正文的样式类 `versions-doc-body` 认的是组件里的 className（CSS 另打成 .css，不在这份 bundle 里），
    接口只认「取状态与生成共用的那一段路径」。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "还没有版本",  # 空态（VersionsPage.copy.ts）
        "项目还没有关联仓库",  # 新建 / 编辑弹窗里没有仓库时的一句事实
        "封版中…",  # 封版前的锚点核对弹窗的确认按钮（LockVersionDialog；错误码映射里没有这句）
        "将固化",  # 锚点核对表的列头「当前锚点（将固化）」
        "封版不会前移锚点",  # 封版核对：有行「已前移」时表格下方的一句（封版固定的是当前锚点）
        "保持当前锚点",  # 新建 / 编辑弹窗「锚点」下拉的第一项（编辑且该仓库已是锚点时）
        "更早的提交",  # 新建 / 编辑弹窗「锚点」下拉的最后一项（还有更早的提交时）
        "归档后不可再编辑或解封",  # 行内「归档」的确认框正文（归档的版本仍可在顶栏切换器中选中查看）
        "两个版本都没有锚点",  # 对比弹窗
        "版本列表可能不是最新",  # 有数据但刷新失败的内联提示
        "操作未完成：",  # 目标已不在（404）时弹窗关闭后的 Toast
        "wharttest.project.version.v2",  # 「版本范围」偏好的 localStorage 键（host/versionPreference.ts）
        "仓库已解除关联，它的锚点已移出",  # 404 repo_not_found 后点名被解除关联的仓库
        "没有匹配的分支",  # 「分支」列下拉的空态（VersionsPage.refPicker.tsx，WHTEST-1097）
        "只列出一部分",  # 「引用」下拉：服务端建议有上限时提示可直接输入完整名称（模板里的固定片段）
        "versions-ref-select",  # 「引用」列下拉的样式类（antd Select，凭据下拉同款统一组件；点框体展开、悬停无文本光标）
        "载入最新内容",  # 编辑保存撞 409 version_stale（已被别人修改）后弹窗里的动作
        "锚点已按最新内容重新核对",  # 锁定核对撞 409 version_stale 后弹窗里的提示（LockVersionDialog）
        "已回退",  # 对比详情：按反向取到数的仓库在「差异」列的标签
        "提交相同",  # 对比详情：两端锚点都在、提交相同、只有引用不同的行（没有可取数的范围）
        "两个版本在这个仓库上没有变化",  # 对比详情：展开区里这个仓库没有提交也没有文件
        "目标版本在这个仓库上落后于起始版本",  # 对比详情：回退的仓库展开后顶部的说明
        "展开或收起",  # 对比详情：展开按钮的 aria-label（模板里的固定片段）
        "versions-compare-toggle",  # 对比详情：展开按钮的样式类（VersionsPage.compareDetails.tsx）
        "&refresh=true",  # 对比详情「重试」带的重算查询串，接在 `?base=` 之后（GET …/changeset?base= 的契约）
        'scope:"versions"',  # project.config.section 的 contextData（页面底部，与仓库页、密钥页同）
        'page:"project-versions"',  # project.page.tab 的 contextData
        "生成差异说明",  # 差异说明：还没有文档时的按钮
        "只依据提交标题与文件路径",  # 差异说明：还没有文档时的范围说明
        "这份说明可能过期",  # 差异说明：文档过期（这一对的输入变了）的提示
        "差异说明生成失败",  # 差异说明：生成失败的提示标题
        "个周段",  # 差异说明：元信息行「依据」里的固定片段（模板里的）
        "只依据前一部分",  # 差异说明：清单被截断时「依据」后面跟的说明
        "AI 生成",  # 差异说明：有文档时顶部的标签
        "versions-doc-body",  # 差异说明：正文的样式类（组件里的 className）
        "/changeset/doc",  # 差异说明的接口：取状态与生成共用的那一段路径（shared/api.ts）
        "个锚点已前移",  # 版本级同步「有前移」的结果提示（toast.syncMoved 的固定片段）
        "个仓库同步失败",  # 版本级同步「有失败」的结果提示（toast.syncFailed 的固定片段）
        "已是最新",  # 版本级同步「全部成功且没有前移」的结果提示（toast.syncFresh）
        "重新生成令牌",  # 「版本 × 仓库」Webhook 弹窗（VersionsPage.hook.tsx）的页脚动作
        "Regenerate token",  # 英文词典与中文同键
        "这个仓库不是该版本的锚点",  # hook_repo_not_anchored 的双语映射（shared/configLookup.ts）
        "Webhook 管理已收起",  # Webhook 弹窗因版本离开进行中而收起时的提示（toast.hookStateChanged）
    ):
        assert marker in bundle, f"版本控制页缺少构建标记：{marker!r}"

    # 「版本 × 仓库」Webhook（MR5）：管理路径 = 项目基址 + `/versions/${版本 id}/hooks/${仓库 id}`（两段都编码），
    # 由零依赖的 VersionsPage.hookRules.ts 的 versionHookPath 拼出；仓库级的 /repos/${...}/hook 已随页面删除
    # （在 test_project_repos_page_is_built_into_bundle 里反向断言）。
    assert re.search(r"/versions/\$\{[^}]+\}/hooks/\$\{[^}]+\}", bundle), (
        "版本 Webhook 的路径模板没有以「/versions/${...}/hooks/${...}」出现在构建产物里"
    )


def test_version_switcher_is_built_into_bundle() -> None:
    """顶栏版本切换器（host/VersionSwitcher.tsx）已进构建产物：宿主词典里只有它用的文案与它的样式类。"""
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "切换版本",  # 下拉的 group 名与按钮的 title（shellCopy.switchVersion）
        "全部版本",  # 下拉第一项与按钮的默认文案（shellCopy.allVersions；命令面板同名条目共用这份词典之外还有自己的）
        "All versions",  # 同上的英文（shellCopy.allVersions）
        "正在加载版本…",  # 骨架态（shellCopy.versionLoading）
        "版本加载失败",  # 列表拿不到时的弱化文案（shellCopy.versionListFailed）
        "version-selector",  # 顶栏里的包裹类（app.scss 的宽度覆盖挂在它上面）
    ):
        assert marker in bundle, f"版本切换器缺少构建标记：{marker!r}"


def test_project_repos_page_is_built_into_bundle() -> None:
    """代码仓库页已进构建产物，项目层路由表里 project-repos 指向真实页面（防"只加路由忘建页面"）。

    标记取页面独有的 zh / en 文案（pages/project/repos/ReposPage.copy.ts；「代码仓库」本身是路由表标签、
    原来就在 bundle 里，拿它当标记恒真，所以不用）。仓库接口的路径后缀在 pages/project/shared/api.ts，
    与密钥接口同一写法：只认「基址 + 后缀」的模板字符串形状。

    Webhook 已挪到「版本 × 仓库」（版本详情弹窗的锚点表）：仓库级的两条 `/repos/{id}/hook` 路由与路径模板都已删除，
    这里反过来断言它们不在构建产物里；「重新生成令牌 / Regenerate token」的标记随页面改到
    ``test_project_versions_page_is_built_into_bundle``。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "还没有关联仓库",  # 空态
        "解析远端…",  # 弹窗提交中
    ):
        assert marker in bundle, f"代码仓库页缺少构建标记：{marker!r}"

    # 手动同步已挪到版本控制页（版本行内的「同步」）：仓库页不再有「同步全部 / Sync all」的文案，
    # 也没有仓库级手动同步的路径模板（POST /repos/{id}/sync 与 POST /repos/sync 已随 MR4 删除）。
    assert "同步全部" not in bundle, "仓库页仍有「同步全部」文案"
    assert "Sync all" not in bundle, "仓库页仍有「Sync all」文案"
    sync_pattern = r"/repos/\$\{[A-Za-z_$][\w$]*\([A-Za-z_$][\w$]*\)\}/sync`"
    assert re.search(sync_pattern, bundle) is None, "仓库级手动同步的路径模板仍在构建产物里"

    # 仓库级 Webhook 已下线（MR5 挪到「版本 × 仓库」，见 test_project_versions_page_is_built_into_bundle）：
    # 构建产物里不该再有「基址 + /repos/${enc(id)}/hook」的路径模板。
    hook_pattern = r"/repos/\$\{[A-Za-z_$][\w$]*\([A-Za-z_$][\w$]*\)\}/hook`"
    assert re.search(hook_pattern, bundle) is None, "仓库级 Webhook 的路径模板仍在构建产物里"

    # 路由表：project-repos 这一条渲染 ReposPage，不再指向占位页（路由条目不足 200 字符，下一条也在其后）。
    routes = (REPO_ROOT / "apps" / "web" / "src" / "projectRoutes.ts").read_text(encoding="utf-8")
    start = routes.index("id: 'project-repos',")
    assert "component: ReposPage," in routes[start : start + 200], "project-repos 仍指向占位页"


def test_project_overview_page_is_built_into_bundle() -> None:
    """项目概览页（底座两卡 + 插件卡片外壳 + 自定义模式的小组件式拖动与「添加卡片」面板）已进构建产物，项目层路由表里
    project-overview 指向真实页面（防"只加路由忘建页面"；替换占位页时漏挂插槽会让插件扩展点静默消失）。

    只验证页面在产物里；指针拖动、FLIP、布局 PUT 与 Toast 的接线不在浏览器里跑——布局的合并规则、纯操作与查看态 / 自定义态的
    状态机在 apps/web/tests/overviewLayout.test.ts、拖动落点与 FLIP 的几何在 overviewMotion.test.ts，由 tests/test_ui_plugin_sdk_node.py
    执行；插槽与 contextData 的形状在 tests/test_project_layer_current_project_sync.py 的结构用例里锁，这里再认一次产物。

    标记只取页面独有的 zh / en 文案与类名（pages/project/overview/）：「项目概览 / Overview」是路由表标签、
    「代码仓库 / 版本」是别的页面也有的文案，「恢复默认」「自定义」「完成」「取消」在别的页面也有，拿它们当标记会恒真。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "还没有关联仓库",  # 仓库卡空态（OverviewPage.copy.ts）
        "No repositories linked yet",  # 英文词典与中文同键
        "添加卡片",  # 自定义态工具条的「添加卡片」（OverviewPage.copy.ts）
        "ov-card-handle",  # 自定义态卡片外壳的拖动手柄（OverviewPage.cards.tsx）
        "ov-add-panel",  # 「添加卡片」的浮层（OverviewPage.addCards.tsx）
        "ov-grid",  # 12 列方形格的自由网格
        "添加图表组件",  # 自定义态工具条的「添加图表组件」（OverviewPage.copy.ts）
        "overview/metrics",  # 指标目录与取数接口的路径后缀（pages/project/shared/overview.api.ts）
        "overview/cards",  # 卡片集合接口的路径后缀（项目级共享文档，pages/project/shared/overview.api.ts）
        'page:"project-overview"',  # project.page.tab 的 contextData
        "/overview/layout",  # 布局接口的路径后缀（pages/project/shared/overview.api.ts）
    ):
        assert marker in bundle, f"项目概览页缺少构建标记：{marker!r}"

    # 路由表：project-overview 这一条渲染 OverviewPage（路由条目不足 200 字符，下一条也在其后）。
    routes = (REPO_ROOT / "apps" / "web" / "src" / "projectRoutes.ts").read_text(encoding="utf-8")
    start = routes.index("id: 'project-overview',")
    assert "component: OverviewPage," in routes[start : start + 200], "project-overview 仍指向占位页"


def test_project_secrets_api_is_json_not_shadowed_by_spa() -> None:
    """密钥接口 `/api/v1/projects/{id}/secrets` 是独立 JSON 接口，不被 SPA 回落遮蔽（凭据配置页的数据源）。

    未登录 → 401 JSON（code=unauthenticated，读请求体之前就拒）；登录后对不存在的项目 → 404 JSON
    （code=project_not_found，与 `GET /api/v1/projects/{id}` 同码）。两个响应都不是 React 入口文档；
    同一路径的页面地址（/app/projects/{id}/secrets）仍是 React 入口。
    显式 require_auth=True：存量用例默认免登录（模拟已认证管理员），验不了「未登录」。
    """
    app = wharttest_server.create_app(require_auth=True)
    with TestClient(app) as authed:
        anonymous = authed.get("/api/v1/projects/demo-project/secrets")
        assert anonymous.status_code == 401, anonymous.status_code
        assert anonymous.headers["content-type"].startswith("application/json")
        assert anonymous.json()["code"] == "unauthenticated"
        assert "<!DOCTYPE html>" not in anonymous.text

        login = authed.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login.status_code == 200, login.status_code

        missing = authed.get("/api/v1/projects/no-such-project/secrets")
        assert missing.status_code == 404, missing.status_code
        assert missing.headers["content-type"].startswith("application/json")
        assert missing.json()["code"] == "project_not_found"
        assert "<!DOCTYPE html>" not in missing.text

        # 与项目详情同码：页面门控（404 → 「项目不存在或无权访问」）与列表请求的失败原因一致。
        detail = authed.get("/api/v1/projects/no-such-project")
        assert detail.status_code == 404, detail.status_code
        assert detail.json()["code"] == "project_not_found"

        page = authed.get("/app/projects/demo-project/secrets")
        assert page.status_code == 200, page.status_code
        for marker in REACT_MARKERS:
            assert marker in page.text, f"深链缺少 React 入口标记 {marker!r}"


def test_project_versions_api_is_json_not_shadowed_by_spa() -> None:
    """版本接口 `/api/v1/projects/{id}/versions` 是独立 JSON 接口，不被 SPA 回落遮蔽（版本控制页的数据源）。

    只验证路由层的托管边界；页面侧的弹窗与确认流转不在浏览器里跑（仓库没有浏览器自动化依赖），
    流程逻辑的回归在 apps/web/tests/versionsPageFlow.test.ts、versionStore.test.ts 与 versionPreference.test.ts
    （tests/test_ui_plugin_sdk_node.py）。

    未登录 → 401 JSON（读请求体之前就拒）；登录后对不存在的项目 → 404 JSON（`project_not_found`，与项目详情同码：
    页面门控的不可用页与共享 store 的失败原因一致）。同一路径的页面地址仍是 React 入口。
    显式 require_auth=True：存量用例默认免登录（模拟已认证管理员），验不了「未登录」。
    """
    app = wharttest_server.create_app(require_auth=True)
    with TestClient(app) as authed:
        anonymous = authed.get("/api/v1/projects/demo-project/versions")
        assert anonymous.status_code == 401, anonymous.status_code
        assert anonymous.headers["content-type"].startswith("application/json")
        assert anonymous.json()["code"] == "unauthenticated"
        assert "<!DOCTYPE html>" not in anonymous.text

        login = authed.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login.status_code == 200, login.status_code

        missing = authed.get("/api/v1/projects/no-such-project/versions")
        assert missing.status_code == 404, missing.status_code
        assert missing.headers["content-type"].startswith("application/json")
        assert missing.json()["code"] == "project_not_found"
        assert "<!DOCTYPE html>" not in missing.text

        page = authed.get("/app/projects/demo-project/versions")
        assert page.status_code == 200, page.status_code
        for marker in REACT_MARKERS:
            assert marker in page.text, f"深链缺少 React 入口标记 {marker!r}"


def _overview_api_is_json_not_shadowed_by_spa(call: Callable[[TestClient, str], httpx.Response]) -> None:
    """项目概览的三条接口是独立 JSON 接口，不被 SPA 回落遮蔽：未登录 → 401 JSON（读请求体之前就拒）；
    登录后对不存在的项目 → 404 JSON（`project_not_found`，与项目详情同码）。显式 require_auth=True。"""
    app = wharttest_server.create_app(require_auth=True)
    with TestClient(app) as authed:
        anonymous = call(authed, "demo-project")
        assert anonymous.status_code == 401, anonymous.status_code
        assert anonymous.headers["content-type"].startswith("application/json")
        assert anonymous.json()["code"] == "unauthenticated"
        assert "<!DOCTYPE html>" not in anonymous.text

        login = authed.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login.status_code == 200, login.status_code

        missing = call(authed, "no-such-project")
        assert missing.status_code == 404, missing.status_code
        assert missing.headers["content-type"].startswith("application/json")
        assert missing.json()["code"] == "project_not_found"
        assert "<!DOCTYPE html>" not in missing.text


def test_project_overview_api_is_json_not_shadowed_by_spa() -> None:
    _overview_api_is_json_not_shadowed_by_spa(
        lambda client, project: client.get(f"/api/v1/projects/{project}/overview")
    )


def test_project_overview_layout_get_api_is_json_not_shadowed_by_spa() -> None:
    _overview_api_is_json_not_shadowed_by_spa(
        lambda client, project: client.get(f"/api/v1/projects/{project}/overview/layout")
    )


def test_project_overview_layout_put_api_is_json_not_shadowed_by_spa() -> None:
    _overview_api_is_json_not_shadowed_by_spa(
        lambda client, project: client.put(
            f"/api/v1/projects/{project}/overview/layout", json={"layout": {"items": [], "hidden": []}}
        )
    )


def test_project_overview_cards_get_api_is_json_not_shadowed_by_spa() -> None:
    _overview_api_is_json_not_shadowed_by_spa(
        lambda client, project: client.get(f"/api/v1/projects/{project}/overview/cards")
    )


def test_project_overview_cards_put_api_is_json_not_shadowed_by_spa() -> None:
    _overview_api_is_json_not_shadowed_by_spa(
        lambda client, project: client.put(
            f"/api/v1/projects/{project}/overview/cards", json={"cards": {"charts": []}, "version": None}
        )
    )





def test_plugin_scope_and_placement_is_built_into_bundle() -> None:
    """平台/项目层级插件菜单配置与项目层槽位标记已进入前端构建产物。"""
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "project.nav.item",
        "project.page.route",
        "project.config.section",
        "project.page.tab",
        "菜单与挂载位置",
        "独立一级菜单",
        "归入分组子菜单",
        "该插件未在当前项目启用",
    ):
        assert marker in bundle, f"插件层级/菜单位置缺少构建标记：{marker!r}"


def test_project_environments_page_is_built_into_bundle() -> None:
    """环境页的测试账号区块与数据库开关已进构建产物（防"文案改了钉子忘了跟"）。

    「测试账号」是区块标题 / 列表列名（页面与弹窗共用 EnvironmentsPage.copy.ts），开关的
    aria 文案沿用「配置数据库连接」，invalid_test_accounts 是它的错误码映射（configLookup.ts）。
    """
    bundle = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in sorted((DIST_DIR / "assets").glob("*.js"))
    )
    assert bundle, "构建产物缺少 js bundle"
    for marker in (
        "测试账号",
        "添加测试账号",
        "配置数据库连接",
        "invalid_test_accounts",
        "Invalid test accounts",
        "Test accounts",
        "Add test account",
        # 出网白名单配置时提示（PROJECT-CONFIG §15）：引导句随文案进 bundle，防文案改了钉子忘了跟。
        "出网白名单提示",
        "Outbound allowlist notices",
    ):
        assert marker in bundle, f"环境页缺少构建标记：{marker!r}"
