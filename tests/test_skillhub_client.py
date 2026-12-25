from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from wharttest_ai import DefaultAgentScopeRunner
from wharttest_contracts import ServiceError
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services import ai_gateway as ai_gateway_module
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.chat import CoreChatService
from wharttest_services.skillhub import SkillHubClient

# 全部用例都不联网：SkillHubClient 走 httpx.MockTransport，网关层用 fake client。

SKILL_MD = """---
name: api-automation
description: 接口自动化管理工具（按真实接口管理接口模块与用例）
version: 20261103.033356
tags: [api, automation]
---

# api-automation

按真实后端接口管理接口模块、环境与用例。
"""


def _zip_bytes(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def _catalog_item(slug: str, display_name: str, summary: str, downloads: int = 0) -> dict:
    return {
        "slug": slug,
        "displayName": display_name,
        "summary": summary,
        "tags": {"自动化": "自动化"},
        "stats": {"downloads": downloads, "stars": 0},
        "createdAt": 0,
        "updatedAt": 1793676836896,
        "latestVersion": {"version": "20261103.033356", "createdAt": 1793676836896},
    }


CATALOG = [
    _catalog_item("test--api-automation", "api-automation", "接口自动化管理工具", downloads=90),
    _catalog_item("office--word-docx", "word-docx", "Word 文档知识库编辑", downloads=12),
]

DETAIL = {
    "skill": CATALOG[0],
    "latestVersion": {"version": "20261103.033356"},
    "owner": None,
    "moderation": {"verdict": "clean"},
}

PACKAGE = _zip_bytes(
    {
        "api-automation/SKILL.md": SKILL_MD,
        "api-automation/scripts/run.py": "print('ok')" + chr(10),
    }
)


class _FakeSkillHubClient:
    """网关层用的 fake：模拟 SkillHub 目录 + 详情 + 技能包下载，全程不出网。"""

    def __init__(self, *, base_url: str | None = None, token: str | None = None, **_: object) -> None:
        self.base_url = base_url or "https://skillhub.mgdaas.com"
        self.token = token
        self.state = _FAKE_STATE
        self.state["calls"].append("init")

    def get_current_user(self) -> dict[str, str]:
        return {"displayName": "test-user", "email": "owner@example.com", "userId": "u-test"}

    def list_namespaces(self) -> list[dict[str, str]]:
        self.state["namespace_calls"].append("list")
        return list(self.state["namespaces"])

    def list_skills(self, keyword: str | None = None) -> list[dict]:
        self.state["keywords"].append(keyword)
        items = list(self.state["catalog"])
        text = (keyword or "").strip().lower()
        if text:
            items = [
                raw
                for raw in items
                if text in (raw["slug"] + raw["displayName"] + raw["summary"]).lower()
            ]
        return items

    def get_skill(self, slug: str) -> dict:
        return self.state["detail"]

    def download_version(self, slug: str, version: str) -> bytes:
        self.state["downloads"].append((slug, version))
        return self.state["package"]


_FAKE_STATE: dict = {}


@pytest.fixture
def fake_skillhub(monkeypatch: pytest.MonkeyPatch, tmp_path) -> SimpleNamespace:
    global _FAKE_STATE
    storage = tmp_path / "storage"
    _FAKE_STATE = {
        "catalog": list(CATALOG),
        "detail": DETAIL,
        "package": PACKAGE,
        "keywords": [],
        "downloads": [],
        "calls": [],
        "namespaces": [
            {"slug": "test", "label": "测试与自动化", "description": ""},
            {"slug": "office", "label": "办公文档", "description": ""},
        ],
        "namespace_calls": [],
    }
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_URL", raising=False)
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    monkeypatch.setattr(ai_gateway_module, "SkillHubClient", _FakeSkillHubClient)
    gateway = CoreAiGatewayService()
    return SimpleNamespace(gateway=gateway, storage=storage, state=_FAKE_STATE, tmp_path=tmp_path)


# ----------------------------------------------------------------------
# (a) 目录读取与分页 / 关键词过滤
# ----------------------------------------------------------------------
def test_list_skills_paginates_and_filters_locally() -> None:
    pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pages.append(request.url.params.get("page", ""))
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.url.params.get("limit") == "100"
        # SkillHub 分页是 0 基的：page=0 才是第一页。
        if request.url.params.get("page") == "0":
            return httpx.Response(200, json={"items": CATALOG, "nextCursor": "1"})
        return httpx.Response(200, json={"items": []})

    client = SkillHubClient(
        base_url="https://hub.example/",
        token="test-token",
        transport=httpx.MockTransport(handler),
    )
    assert client.base_url == "https://hub.example"
    assert client.has_token is True

    items = client.list_skills()
    assert [raw["slug"] for raw in items] == ["test--api-automation", "office--word-docx"]
    assert pages == ["0", "1"]

    assert [raw["slug"] for raw in client.list_skills(keyword="WORD")] == ["office--word-docx"]
    assert client.list_skills(keyword="不存在的技能") == []


def test_list_skills_stops_when_remote_repeats_page() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        # 远端忽略 page 参数：每次都返回同一页，客户端必须收敛而不是无限翻页。
        return httpx.Response(200, json={"items": CATALOG})

    client = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
    )
    assert len(client.list_skills()) == 2
    assert calls["n"] == 2


# ----------------------------------------------------------------------
# (b) 网关层：列表字段映射 + 安装解包解析登记
# ----------------------------------------------------------------------
def test_skill_store_maps_skillhub_fields(fake_skillhub: SimpleNamespace) -> None:
    store = fake_skillhub.gateway.list_skill_store()
    assert store["total"] == 2
    first = store["items"][0]
    # category = SkillHub 命名空间 slug，categoryLabel = 命名空间中文名
    assert first == {
        "id": "test--api-automation",
        "name": "api-automation",
        "category": "test",
        "categoryLabel": "测试与自动化",
        "version": "20261103.033356",
        "author": "test",
        "description": "接口自动化管理工具",
        "tags": ["自动化"],
        "downloads": 90,
        "installed": False,
    }
    assert fake_skillhub.state["keywords"] == [None]
    assert store["categories"] == [
        {"id": "all", "label": "全部", "count": 2},
        {"id": "office", "label": "办公文档", "count": 1},
        {"id": "test", "label": "测试与自动化", "count": 1},
    ]

    # 分类筛选按命名空间 slug；关键词交给客户端过滤。
    office = fake_skillhub.gateway.list_skill_store(category="office")
    assert [item["id"] for item in office["items"]] == ["office--word-docx"]
    assert fake_skillhub.gateway.list_skill_store(keyword="word")["total"] == 1
    assert fake_skillhub.gateway.list_skill_store(category="review")["total"] == 0
    # 命名空间清单取一次就缓存，后续请求不再打远端
    assert fake_skillhub.state["namespace_calls"] == ["list"]


def test_install_from_skill_store_unpacks_and_registers(fake_skillhub: SimpleNamespace) -> None:
    record = fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)

    assert fake_skillhub.state["downloads"] == [("test--api-automation", "20261103.033356")]
    # 元数据来自包内 SKILL.md frontmatter，而不是远端目录展示名。
    assert record["id"] == "test--api-automation"
    assert record["namespace"] == "test"
    assert record["packageName"] == "api-automation"
    assert record["name"] == "api-automation"
    # 分类直接写命名空间 slug + 中文名，不再按关键词猜 5 分类
    assert record["category"] == "test"
    assert record["categoryLabel"] == "测试与自动化"
    assert record["description"].startswith("接口自动化管理工具")
    assert record["version"] == "20261103.033356"
    assert record["enabled"] is True
    assert record["source"] == "skillhub"

    install_dir = fake_skillhub.storage / "skills" / "test--api-automation"
    assert install_dir == install_dir
    assert record["path"] == str(install_dir)
    assert (install_dir / "api-automation" / "SKILL.md").is_file()
    assert (install_dir / "api-automation" / "scripts" / "run.py").is_file()

    # 安装后：市场条目 installed=true，已安装列表里出现该技能。
    store = fake_skillhub.gateway.list_skill_store()
    installed_item = next(
        item for item in store["items"] if item["id"] == "test--api-automation"
    )
    assert installed_item["installed"] is True
    skills = fake_skillhub.gateway.list_skills()
    assert skills["total"] == 1
    assert skills["items"][0]["id"] == "test--api-automation"
    assert skills["categories"] == [
        {"id": "all", "label": "全部", "count": 1},
        {"id": "test", "label": "测试与自动化", "count": 1},
    ]


def test_install_skips_bytecode_cache(fake_skillhub: SimpleNamespace) -> None:
    fake_skillhub.state["package"] = _zip_bytes(
        {
            "SKILL.md": SKILL_MD,
            "tools.py": "print('tool')\n",
            "__pycache__/tools.cpython-312.pyc": "bytecode",
            "nested/__pycache__/x.pyc": "bytecode",
        }
    )
    record = fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    install_dir = Path(record["path"])
    extracted = sorted(str(p.relative_to(install_dir)) for p in install_dir.rglob("*") if p.is_file())
    # 包里的 __pycache__ / *.pyc 属于本地编译缓存，不应落盘
    assert extracted == ["SKILL.md", "tools.py"]


def test_install_is_idempotent_and_overwrites_version(fake_skillhub: SimpleNamespace) -> None:
    first = fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    assert first["version"] == "20261103.033356"

    # 已安装再点一次：覆盖同一目录、更新版本号，不报错也不产生第二条记录
    fake_skillhub.state["detail"] = {
        "skill": CATALOG[0],
        "latestVersion": {"version": "20261201.010203"},
        "owner": None,
        "moderation": {},
    }
    fake_skillhub.state["package"] = _zip_bytes(
        {"api-automation/SKILL.md": SKILL_MD.replace("20261103.033356", "20261201.010203")}
    )
    second = fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    assert second["version"] == "20261201.010203"
    assert second["path"] == first["path"]
    assert fake_skillhub.gateway.list_skills()["total"] == 1
    install_root = fake_skillhub.storage / "skills"
    assert [p.name for p in install_root.iterdir()] == ["test--api-automation"]
    assert (install_root / "test--api-automation" / "api-automation" / "SKILL.md").is_file()


def test_install_slug_without_namespace_keeps_slug_as_package_name(
    fake_skillhub: SimpleNamespace,
) -> None:
    record = fake_skillhub.gateway.install_from_skill_store("api-automation", user_id="u-admin", can_manage=True)
    # 没有 "namespace--" 前缀时 namespace 记空串，包名回落到 slug 本身，不把整段 slug 当命名空间
    assert record["namespace"] == ""
    assert record["packageName"] == "api-automation"
    assert record["id"] == "api-automation"
    # 没有命名空间的技能归到 other / 其它
    assert record["category"] == "other"
    assert record["categoryLabel"] == "其它"


def test_install_rejects_path_traversal(fake_skillhub: SimpleNamespace) -> None:
    fake_skillhub.state["package"] = _zip_bytes({"../evil.txt": "pwned"})
    with pytest.raises(ServiceError) as exc_info:
        fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    assert exc_info.value.code == "skill_package_unsafe"
    assert not (fake_skillhub.tmp_path / "evil.txt").exists()
    assert fake_skillhub.gateway.list_skills()["total"] == 0
    # 失败不留半成品目录
    assert list((fake_skillhub.storage / "skills").iterdir()) == []


def test_install_rejects_package_without_skill_md(fake_skillhub: SimpleNamespace) -> None:
    fake_skillhub.state["package"] = _zip_bytes({"api-automation/README.md": "no skill"})
    with pytest.raises(ServiceError) as exc_info:
        fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    assert exc_info.value.code == "skill_package_invalid"
    assert "SKILL.md" in exc_info.value.message
    # 校验失败不留半成品目录，也不会出现在已安装列表里
    assert list((fake_skillhub.storage / "skills").iterdir()) == []
    assert fake_skillhub.gateway.list_skills()["total"] == 0


def test_install_rejects_malformed_skill_md(fake_skillhub: SimpleNamespace) -> None:
    fake_skillhub.state["package"] = _zip_bytes({"SKILL.md": "# 没有 frontmatter\n"})
    with pytest.raises(ServiceError) as exc_info:
        fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    assert exc_info.value.code == "skill_package_invalid"


# ----------------------------------------------------------------------
# (c) 未配置令牌：目录/详情匿名可读，只有下载与账号校验需要令牌
# ----------------------------------------------------------------------
def test_list_and_detail_work_anonymously(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    seen_auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("Authorization"))
        if request.url.path == "/api/v1/skills":
            return httpx.Response(200, json={"items": CATALOG})
        return httpx.Response(200, json=DETAIL)

    client = SkillHubClient(
        base_url="https://hub.example", token="", transport=httpx.MockTransport(handler)
    )
    assert client.has_token is False
    assert [raw["slug"] for raw in client.list_skills()] == [
        "test--api-automation",
        "office--word-docx",
    ]
    assert client.get_skill("test--api-automation")["latestVersion"]["version"]
    # 匿名请求一律不带 Authorization 头（目录翻了 2 页 + 详情 1 次）
    assert seen_auth_headers == [None, None, None]

    # 但下载技能包必须登录态：没配置令牌时给出"去配置"的中文提示
    with pytest.raises(ServiceError) as exc_info:
        client.download_version("test--api-automation", "20261103.033356")
    assert exc_info.value.code == "skillhub_not_configured"
    assert exc_info.value.http_status == 503
    assert "Skills 市场的 SkillHub 配置" in exc_info.value.message


def test_skill_store_without_token_still_lists_then_install_asks_for_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    monkeypatch.delenv("WHARTTEST_SKILLHUB_URL", raising=False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/skills":
            return httpx.Response(200, json={"items": CATALOG})
        return httpx.Response(200, json=DETAIL)

    monkeypatch.setattr(
        ai_gateway_module,
        "SkillHubClient",
        lambda **_: SkillHubClient(
            base_url="https://hub.example", token="", transport=httpx.MockTransport(handler)
        ),
    )
    gateway = CoreAiGatewayService()
    # 没配置令牌也能浏览市场
    store = gateway.list_skill_store()
    assert store["total"] == 2
    assert store["items"][0]["downloads"] == 90
    # 点安装才提示去配置令牌
    with pytest.raises(ServiceError) as exc_info:
        gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    assert exc_info.value.code == "skillhub_not_configured"
    assert "Skills 市场的 SkillHub 配置" in exc_info.value.message


def test_client_reads_base_url_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_SKILLHUB_URL", "https://hub.internal.example/")
    monkeypatch.setenv("WHARTTEST_SKILLHUB_TOKEN", "env-token")
    client = SkillHubClient()
    assert client.base_url == "https://hub.internal.example"
    assert client.has_token is True
    assert "env-token" not in repr(client)


# ----------------------------------------------------------------------
# (d) 网络与远端状态码映射
# ----------------------------------------------------------------------
def test_network_failure_maps_to_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ServiceError) as exc_info:
        client.list_skills()
    assert exc_info.value.code == "skillhub_unreachable"
    assert exc_info.value.http_status == 503
    assert "无法连接 SkillHub" in exc_info.value.message


def test_download_uses_namespace_and_name_path() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, content=b"PK\x03\x04fake-zip")

    client = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
    )
    assert client.download_version("test--api-automation", "20261103.033356") == b"PK\x03\x04fake-zip"
    # 下载路由要的是 namespace + name 两段，直接用整段 slug 会 404。
    assert seen == ["/api/v1/skills/test/api-automation/versions/20261103.033356/download"]


def test_download_unauthorized_says_credentials_missing_or_expired() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 401, "msg": "Authentication required"})

    client = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ServiceError) as exc_info:
        client.download_version("test--api-automation", "20261103.033356")
    assert exc_info.value.code == "skillhub_unauthorized"
    assert "凭据缺失或失效" in exc_info.value.message


def test_unknown_skill_maps_to_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"code": 404, "msg": "not found"})

    client = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ServiceError) as exc_info:
        client.get_skill("test--missing")
    assert exc_info.value.code == "skillhub_not_found"
    assert exc_info.value.http_status == 404


def test_invalid_slug_and_version_are_rejected_without_network() -> None:
    client = SkillHubClient(base_url="https://hub.example", token="t")
    for bad in ("", "../etc/passwd", "a/b", "x y"):
        with pytest.raises(ServiceError) as exc_info:
            client.get_skill(bad)
        assert exc_info.value.code == "invalid_skill_id"
    with pytest.raises(ServiceError) as exc_info:
        client.download_version("test--api-automation", "")
    assert exc_info.value.code == "invalid_skill_version"


# ----------------------------------------------------------------------
# (e) SkillHub 接入配置：掩码回显、省略/清除令牌、先测后存
# ----------------------------------------------------------------------
def test_skillhub_settings_defaults_without_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("WHARTTEST_SKILLHUB_URL", raising=False)
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    gateway = CoreAiGatewayService()
    assert gateway.get_skillhub_settings() == {
        "baseUrl": "https://skillhub.mgdaas.com",
        "hasToken": False,
        "maskedToken": "",
        "source": "none",
        "updatedAt": None,
    }


def test_skillhub_settings_update_masks_and_keeps_token(fake_skillhub: SimpleNamespace) -> None:
    gateway = fake_skillhub.gateway
    saved = gateway.update_skillhub_settings(
        {"baseUrl": "https://hub.example/", "token": "sk_live_abcdef1234"}
    )
    assert saved["baseUrl"] == "https://hub.example"
    assert saved["hasToken"] is True
    # 令牌只回显掩码，绝不返回全文
    assert saved["maskedToken"] == "sk_••••••1234"
    assert "sk_live_abcdef1234" not in str(saved)
    assert saved["source"] == "settings"
    assert isinstance(saved["updatedAt"], str) and "T" in saved["updatedAt"]

    # token 字段省略 = 保持原值
    kept = gateway.update_skillhub_settings({"baseUrl": "https://hub2.example"})
    assert kept["hasToken"] is True
    assert kept["maskedToken"] == "sk_••••••1234"

    # token 传 null = 保持原值（只有显式空串才清除）
    assert gateway.update_skillhub_settings({"token": None})["maskedToken"] == "sk_••••••1234"

    # token 传空串 = 清除已存令牌
    cleared = gateway.update_skillhub_settings({"token": ""})
    assert cleared["hasToken"] is False
    assert cleared["maskedToken"] == ""

    # baseUrl 传空 = 回到默认地址
    reset = gateway.update_skillhub_settings({"baseUrl": ""})
    assert reset["baseUrl"] == "https://skillhub.mgdaas.com"


def test_skillhub_settings_rejects_invalid_base_url(fake_skillhub: SimpleNamespace) -> None:
    with pytest.raises(ServiceError) as exc_info:
        fake_skillhub.gateway.update_skillhub_settings({"baseUrl": "ftp://hub.example"})
    assert exc_info.value.code == "skillhub_config_invalid"
    assert exc_info.value.http_status == 400


def test_skillhub_settings_test_reports_account_and_skill_count(
    fake_skillhub: SimpleNamespace,
) -> None:
    result = fake_skillhub.gateway.test_skillhub_settings(
        {"baseUrl": "https://hub.example", "token": "sk_candidate"}
    )
    assert result == {
        "ok": True,
        "baseUrl": "https://hub.example",
        "displayName": "test-user",
        "email": "owner@example.com",
        "skills": 2,
    }


def test_current_user_reads_envelope_shape() -> None:
    # 实测响应是 {"code":0,"msg":"Fetched successfully","data":{userId,displayName,email,...}}
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "Fetched successfully",
                "data": {
                    "userId": "usr_test",
                    "displayName": "skilluser",
                    "email": "skilluser@example.com",
                    "oauthProvider": "api_token",
                    "platformRoles": ["USER"],
                },
            },
        )

    client = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
    )
    assert client.get_current_user() == {
        "displayName": "skilluser",
        "email": "skilluser@example.com",
        "userId": "usr_test",
    }


def test_skillhub_settings_test_maps_unauthorized_to_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 401, "msg": "Authentication required"})

    monkeypatch.setattr(
        ai_gateway_module,
        "SkillHubClient",
        lambda **_: SkillHubClient(
            base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
        ),
    )
    gateway = CoreAiGatewayService()
    with pytest.raises(ServiceError) as exc_info:
        gateway.test_skillhub_settings({"baseUrl": "https://hub.example", "token": "bad"})
    assert exc_info.value.code == "skillhub_unauthorized"
    # 用 422 表达"这组凭据不可用"，避免前端按 401 把用户踢回登录页
    assert exc_info.value.http_status == 422


def test_skillhub_settings_test_maps_unreachable_to_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    monkeypatch.setattr(
        ai_gateway_module,
        "SkillHubClient",
        lambda **_: SkillHubClient(
            base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
        ),
    )
    gateway = CoreAiGatewayService()
    with pytest.raises(ServiceError) as exc_info:
        gateway.test_skillhub_settings({})
    assert exc_info.value.code == "skillhub_unreachable"
    assert exc_info.value.http_status == 503


# ----------------------------------------------------------------------
# (f) 分类 = SkillHub 命名空间：清单映射 / 兜底 / 计数排序 / 过滤 / other
# ----------------------------------------------------------------------
def test_list_namespaces_maps_and_sends_token() -> None:
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        return httpx.Response(
            200,
            json={
                "code": 0,
                "msg": "Fetched successfully",
                "data": {
                    "items": [
                        {"slug": "ai-agent", "displayName": "AI 与 Agent"},
                        {"slug": "office", "displayName": "办公文档", "description": "文档处理"},
                        {"slug": "", "displayName": "坏数据"},
                        "not-a-dict",
                    ]
                },
            },
        )

    client = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(handler)
    )
    assert client.list_namespaces() == [
        {"slug": "ai-agent", "label": "AI 与 Agent", "description": ""},
        {"slug": "office", "label": "办公文档", "description": "文档处理"},
    ]
    assert seen_auth == ["Bearer t"]


def test_list_namespaces_falls_back_to_empty_without_network() -> None:
    # 未配置令牌：不发请求，直接返回空列表（列表页用 slug 兜底）
    anonymous = SkillHubClient(base_url="https://hub.example", token="")
    assert anonymous.list_namespaces() == []

    # 401
    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": 401, "msg": "Authentication required"})

    client_401 = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(unauthorized)
    )
    assert client_401.list_namespaces() == []

    # 网络不可达
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client_down = SkillHubClient(
        base_url="https://hub.example", token="t", transport=httpx.MockTransport(broken)
    )
    assert client_down.list_namespaces() == []


def test_skill_store_falls_back_to_slug_when_namespaces_unavailable(
    fake_skillhub: SimpleNamespace,
) -> None:
    fake_skillhub.state["namespaces"] = []
    store = fake_skillhub.gateway.list_skill_store()
    assert store["items"][0]["category"] == "test"
    # 取不到中文名时用 slug 兜底，列表照常可用
    assert store["items"][0]["categoryLabel"] == "test"
    assert store["categories"] == [
        {"id": "all", "label": "全部", "count": 2},
        {"id": "office", "label": "office", "count": 1},
        {"id": "test", "label": "test", "count": 1},
    ]


def test_installed_categories_group_legacy_records_as_other(
    fake_skillhub: SimpleNamespace,
) -> None:
    gateway = fake_skillhub.gateway
    gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    # 老记录：早期按关键词猜出来的 5 分类，没有命名空间
    created = gateway.create_skill(
        {"id": "legacy-skill", "name": "历史技能", "category": "generation"}, user_id="u-admin", can_manage=True,
    )
    # 手工导入的技能没有命名空间，创建时就按 other 口径记录
    assert created["category"] == "other"
    assert created["categoryLabel"] == "其它"

    page = gateway.list_skills()
    assert page["total"] == 2
    assert page["categories"] == [
        {"id": "all", "label": "全部", "count": 2},
        {"id": "other", "label": "其它", "count": 1},
        {"id": "test", "label": "测试与自动化", "count": 1},
    ]
    legacy = next(item for item in page["items"] if item["id"] == "legacy-skill")
    assert legacy["category"] == "other"
    assert legacy["categoryLabel"] == "其它"

    only_legacy = gateway.list_skills(category="other")
    assert only_legacy["total"] == 1
    assert only_legacy["items"][0]["id"] == "legacy-skill"
    # categories 始终描述全部可浏览技能，不随 category 过滤收窄
    assert only_legacy["categories"][0] == {"id": "all", "label": "全部", "count": 2}
    assert gateway.list_skills(category="test")["total"] == 1


def test_namespace_cache_invalidated_on_settings_change(fake_skillhub: SimpleNamespace) -> None:
    gateway = fake_skillhub.gateway
    gateway.list_skill_store()
    gateway.list_skill_store()
    assert fake_skillhub.state["namespace_calls"] == ["list"]
    # 改配置后缓存立即失效：下一次列表重新拉取命名空间
    gateway.update_skillhub_settings({"token": "sk_another_token_abcd"})
    gateway.list_skill_store()
    assert fake_skillhub.state["namespace_calls"] == ["list", "list"]


def test_installed_categories_without_token_use_slug_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """未配置令牌：已安装列表照常返回，categories 仍由记录推导，label 用 slug 兜底。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    monkeypatch.delenv("WHARTTEST_SKILLHUB_URL", raising=False)
    gateway = CoreAiGatewayService()
    gateway._skills["test--api-automation"] = {
        "id": "test--api-automation",
        "namespace": "test",
        "name": "api-automation",
        "category": "test",
        "version": "20261103.033356",
        "enabled": True,
        "description": "",
        "tags": [],
        "calls": 0,
    }
    gateway.create_skill({"id": "legacy-skill", "name": "历史技能"}, user_id="u-admin", can_manage=True)

    page = gateway.list_skills()
    assert page["total"] == 2
    # 没有令牌 → 命名空间清单为空 → label 直接用 slug；分类仍然来自本次记录聚合
    assert page["categories"] == [
        {"id": "all", "label": "全部", "count": 2},
        {"id": "test", "label": "test", "count": 1},
        {"id": "other", "label": "其它", "count": 1},
    ]


def test_create_local_skill_persists_skill_md(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    gateway = CoreAiGatewayService()
    raw_md = "---\nname: api-contract-check\ndescription: 接口契约巡检规范\n---\n\n1. 校验状态码\n2. 校验字段必填\n"
    rec = gateway.create_skill(
        {
            "id": "api-contract-check",
            "name": "接口契约检查",
            "version": "1.2.0",
            "markdown": raw_md,
            "tags": ["契约", "接口"],
        }, user_id="u-admin", can_manage=True,
    )

    assert rec["source"] == "local"
    assert rec["packageName"] == "api-contract-check-1.2.0.md"
    disk_file = Path(rec["path"])
    assert disk_file.is_file()
    assert disk_file.parent == tmp_path / "storage" / "skills" / "api-contract-check"
    assert "校验字段必填" in disk_file.read_text(encoding="utf-8")
    assert "api-contract-check" in gateway._skills

    with pytest.raises(ServiceError) as exc_bad_md:
        gateway.create_skill({"name": "bad-md", "markdown": "# no frontmatter here"}, user_id="u-admin", can_manage=True)
    assert exc_bad_md.value.http_status == 400
    assert exc_bad_md.value.code == "invalid_skill_markdown"

    with pytest.raises(ServiceError) as exc_empty_md:
        gateway.create_skill({"name": "empty-md", "markdown": "   \n"}, user_id="u-admin", can_manage=True)
    assert exc_empty_md.value.http_status == 400
    assert exc_empty_md.value.code == "invalid_skill_markdown"

    with pytest.raises(ServiceError) as exc_bad_id:
        gateway.create_skill({"id": "../escape", "name": "bad-id"}, user_id="u-admin", can_manage=True)
    assert exc_bad_id.value.http_status == 400
    assert exc_bad_id.value.code == "invalid_skill_id"


def test_delete_skill_removes_disk_and_http_route(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    app = create_app()
    with AsgiTestClient(app) as client:
        r_create = client.post(
            "/api/v1/ai/skills",
            json={
                "id": "local-to-remove",
                "name": "待卸载技能",
                "markdown": "---\nname: local-to-remove\ndescription: demo\n---\n\n请检查边界条件\n",
            },
        )
        assert r_create.status_code == 200
        created = r_create.json()
        skill_dir = tmp_path / "storage" / "skills" / "local-to-remove"
        assert (skill_dir / "SKILL.md").is_file()
        assert created["source"] == "local"

        r_del = client.delete("/api/v1/ai/skills/local-to-remove")
        assert r_del.status_code == 200
        assert r_del.json() == {"deleted": "local-to-remove", "removed": True}
        assert not skill_dir.exists()
        assert client.get("/api/v1/ai/skills").json()["total"] == 0

        r_missing = client.delete("/api/v1/ai/skills/local-to-remove")
        assert r_missing.status_code == 404


def test_extract_skill_zip_enforces_streaming_byte_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(ai_gateway_module, "MAX_SKILL_PACKAGE_UNCOMPRESSED_BYTES", 256)
    payload = _zip_bytes(
        {
            "api-automation/SKILL.md": SKILL_MD,
            "api-automation/blob.txt": "A" * 1024,
        }
    )

    class _SpoofedZipFile(zipfile.ZipFile):
        def infolist(self) -> list[zipfile.ZipInfo]:
            infos = super().infolist()
            for info in infos:
                # 伪造头部声明体积为 10B，验证流式读取真实解压字节数时仍能拦截。
                info.file_size = 10
            return infos

        def open(self, name: str | zipfile.ZipInfo, mode: str = "r", pwd: bytes | None = None):  # type: ignore[override]
            fname = name.filename if isinstance(name, zipfile.ZipInfo) else str(name)
            if fname.endswith("blob.txt"):
                return io.BytesIO(b"A" * 1024)
            return io.BytesIO(SKILL_MD.encode("utf-8"))

    monkeypatch.setattr(zipfile, "ZipFile", _SpoofedZipFile)
    with pytest.raises(ServiceError) as exc_info:
        ai_gateway_module._extract_skill_zip(payload, tmp_path / "dest")
    assert exc_info.value.code == "skill_package_too_large"
    assert exc_info.value.http_status == 400


def test_install_atomic_swap_restores_previous_version_on_rename_failure(
    fake_skillhub: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    target_dir = fake_skillhub.storage / "skills" / "test--api-automation"
    marker = target_dir / "v1-sentinel.txt"
    marker.write_text("keep-me", encoding="utf-8")

    orig_rename = Path.rename

    def _fail_staging_rename(self: Path, target: Path) -> Path:
        if target == target_dir and not self.name.startswith(".bak-"):
            raise OSError("simulated rename failure")
        return orig_rename(self, target)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "rename", _fail_staging_rename)
        with pytest.raises(OSError, match="simulated rename failure"):
            fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)

    assert marker.read_text(encoding="utf-8") == "keep-me"
    skills_root = fake_skillhub.storage / "skills"
    assert not any(p.name.startswith(".bak-") for p in skills_root.iterdir())
    assert not any(p.name.startswith(".staging-") for p in skills_root.iterdir())

    # 还原后删除整包（包含内部子目录 api-automation/）
    fake_skillhub.gateway.delete_skill("test--api-automation", user_id="u-admin", can_manage=True)
    assert not target_dir.exists()


def test_namespace_failure_uses_short_ttl_backoff(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    now = [1000.0]
    monkeypatch.setattr(ai_gateway_module.time, "time", lambda: now[0])

    responses: list[list[dict[str, str]]] = [
        [],
        [{"slug": "test", "label": "测试与自动化"}],
    ]
    calls: list[float] = []

    class _RecoveringClient:
        def __init__(self, **_: object) -> None:
            pass

        def list_namespaces(self) -> list[dict[str, str]]:
            calls.append(now[0])
            return responses.pop(0)

    monkeypatch.setattr(ai_gateway_module, "SkillHubClient", _RecoveringClient)
    gateway = CoreAiGatewayService()
    gateway._skillhub_settings["token"] = "sk_valid"

    assert gateway._skillhub_namespace_labels() == {}
    assert len(calls) == 1

    # 30s 退避窗口内不重复探测远端
    now[0] = 1010.0
    assert gateway._skillhub_namespace_labels() == {}
    assert len(calls) == 1

    # 超过 30s 后立即恢复重试，不必等到 600s
    now[0] = 1035.0
    assert gateway._skillhub_namespace_labels() == {"test": "测试与自动化"}
    assert len(calls) == 2


def _msg_text(msg: dict[str, object]) -> str:
    content = msg.get("content")
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return str(content or "")


@pytest.mark.asyncio
async def test_chat_injects_enabled_skill_instructions_and_counts_real_calls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)
    gateway = CoreAiGatewayService()
    chat = CoreChatService()

    gateway.save_model(
        {
            "name": "RealTestModel",
            "provider": "OpenAI",
            "modelId": "gpt-test",
            "baseUrl": "https://api.example.com/v1",
            "apiKey": "sk-test-secret",
            "isDefault": True,
        }
    )
    gateway.create_skill(
        {
            "id": "enabled-skill",
            "name": "启用技能",
            "enabled": True,
            "markdown": "---\nname: enabled-skill\ndescription: 已启用技能\n---\n\nACTIVE-GUIDE-MARKER\n",
        }, user_id="u-admin", can_manage=True,
    )
    gateway.create_skill(
        {
            "id": "disabled-skill",
            "name": "停用技能",
            "enabled": False,
            "markdown": "---\nname: disabled-skill\ndescription: 已停用技能\n---\n\nDISABLED-GUIDE-MARKER\n",
        }, user_id="u-admin", can_manage=True,
    )

    captured_requests: list[dict[str, object]] = []
    mode = {"fail": True}

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content.decode("utf-8"))
        captured_requests.append(sent)
        if mode["fail"]:
            return httpx.Response(503, json={"error": {"message": "upstream down"}})
        msgs = list(sent.get("messages") or [])
        last_is_tool = bool(msgs) and msgs[-1].get("role") == "tool"
        if not last_is_tool:
            # Step 1: AgentScope 仅在 system prompt 注入 <agent-skills> 索引并暴露 Skill 工具，模型按需调 Skill 加载正文
            if sent.get("stream"):
                part1 = json.dumps(
                    {
                        "id": "sk-s1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "gpt-test",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_skill_s1",
                                            "function": {"name": "Skill", "arguments": '{"skill": "enabled-skill"}'},
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                )
                part2 = json.dumps(
                    {
                        "id": "sk-s1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "gpt-test",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                )
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=f"data: {part1}\n\ndata: {part2}\n\ndata: [DONE]\n\n".encode(),
                )
            return httpx.Response(
                200,
                json={
                    "id": "c-skill-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-test",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_skill_1",
                                        "type": "function",
                                        "function": {"name": "Skill", "arguments": '{"skill": "enabled-skill"}'},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
                },
            )

        if sent.get("stream"):
            sse = (
                f'data: {json.dumps({"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-test", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "流式"}}]})}\n\n'
                f'data: {json.dumps({"id": "s1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-test", "choices": [{"index": 0, "delta": {"content": "完成"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}})}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse.encode())
        return httpx.Response(
            200,
            json={
                "id": "c1",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-test",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "收到并按技能规范完成"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
            },
        )

    mock_async = httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler))
    runner = DefaultAgentScopeRunner(ai_gateway=gateway, http_client_factory=lambda: mock_async)
    try:
        failed = await chat.send_message("sess-skill-err", {"content": "测试技能失败计数"}, runner=runner, ai_gateway=gateway)
        assert failed["assistantMessage"]["realLlm"] is False
        assert gateway._skills["enabled-skill"]["calls"] == 0
        sys_txt = _msg_text(captured_requests[0]["messages"][0])  # type: ignore[index]
        # 原生渐进式披露：system prompt 只含技能索引，不含被禁用技能也不全量直拼正文，同时暴露 SkillViewer 工具
        assert "<agent-skills>" in sys_txt
        assert "enabled-skill" in sys_txt
        assert "已启用技能" in sys_txt
        assert "ACTIVE-GUIDE-MARKER" not in sys_txt
        assert "disabled-skill" not in sys_txt
        assert "DISABLED-GUIDE-MARKER" not in sys_txt
        tool_names = [t["function"]["name"] for t in captured_requests[0]["tools"]]  # type: ignore[index]
        assert "Skill" in tool_names

        mode["fail"] = False
        ok = await chat.send_message("sess-skill-ok", {"content": "请按技能回答"}, runner=runner, ai_gateway=gateway)
        assert ok["assistantMessage"]["realLlm"] is True
        assert any(
            m.get("role") == "tool" and "ACTIVE-GUIDE-MARKER" in _msg_text(m)
            for m in captured_requests[-1]["messages"]  # type: ignore[attr-defined]
        )
        assert gateway._skills["enabled-skill"]["calls"] == 1
        assert gateway._skills["disabled-skill"]["calls"] == 0

        events = [
            evt
            async for evt in chat.stream_message("sess-skill-stream", {"content": "流式测试"}, runner=runner, ai_gateway=gateway)
        ]
        assert events[-1]["assistantMessage"]["realLlm"] is True
        assert gateway._skills["enabled-skill"]["calls"] == 2
        assert gateway._skills["disabled-skill"]["calls"] == 0
    finally:
        await runner.close_all()
        await mock_async.aclose()


@pytest.mark.asyncio
async def test_chat_injects_skillhub_directory_package_and_counts_calls(
    fake_skillhub: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed = fake_skillhub.gateway.install_from_skill_store("test--api-automation", user_id="u-admin", can_manage=True)
    assert Path(installed["path"]).is_dir()

    fake_skillhub.gateway.save_model(
        {
            "name": "HubChatModel",
            "provider": "OpenAI",
            "modelId": "gpt-test",
            "baseUrl": "https://api.example.com/v1",
            "apiKey": "sk-test-secret",
            "isDefault": True,
        }
    )
    chat = CoreChatService()
    captured_requests: list[dict[str, object]] = []

    async def _ok_handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content.decode("utf-8"))
        captured_requests.append(sent)
        msgs = list(sent.get("messages") or [])
        last_is_tool = bool(msgs) and msgs[-1].get("role") == "tool"
        if not last_is_tool:
            return httpx.Response(
                200,
                json={
                    "id": "hub-tool",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-test",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_hub_skill",
                                        "type": "function",
                                        "function": {"name": "Skill", "arguments": '{"skill": "api-automation"}'},
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "hub-1",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-test",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "已按 SkillHub 技能执行"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32},
            },
        )

    mock_async = httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler))
    runner = DefaultAgentScopeRunner(ai_gateway=fake_skillhub.gateway, http_client_factory=lambda: mock_async)
    try:
        resp = await chat.send_message(
            "sess-skillhub-dir",
            {"content": "接口测试"},
            runner=runner,
            ai_gateway=fake_skillhub.gateway,
        )
        assert resp["assistantMessage"]["realLlm"] is True
        sys_txt = _msg_text(captured_requests[0]["messages"][0])  # type: ignore[index]
        assert "<agent-skills>" in sys_txt
        assert "api-automation" in sys_txt
        assert any(
            m.get("role") == "tool" and "按真实后端接口管理接口模块、环境与用例" in _msg_text(m)
            for m in captured_requests[1]["messages"]  # type: ignore[attr-defined]
        )
        assert fake_skillhub.gateway._skills["test--api-automation"]["calls"] == 1
    finally:
        await runner.close_all()
        await mock_async.aclose()
