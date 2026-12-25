"""WHTEST-1567 回归：模块批次拆解的候选范围匹配与失败原因细分。

- v2 新增模块（如「4.4 消息通知模块」）拆解时模型回显的候选名可能不带章节号，
  逐字 casefold 比对把正确候选整个丢掉 → 该模块 0 产出（批量跑「报成功但 0 产出」、
  单模块跑 ai_output_invalid）。修后按归一化键匹配：去空白、去 (#N) 后缀、大小写折叠，
  目标模块一侧再去章节号；候选带其它模块编号的同名条目仍按范围外丢弃（WHTEST-1347 不回退）。
- ai_output_invalid 现在区分「没拆出候选」与「拆出了但置信度不足」并带拆解范围（zh/en）。
"""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "requirements" / "backend"


def _load_worker():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    mod_name = "_wharttest_requirements_worker_wave6"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_requirement_tools():
    """按工作树文件路径加载 requirement_tools（可编辑安装指向主仓检出，import 拿不到工作树改动）。"""
    mod_name = "wharttest_ai._requirement_tools_worktree_wave6"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    src_dir = REPO_ROOT / "packages" / "ai" / "src"
    sys.path.insert(0, str(src_dir))
    try:
        spec = importlib.util.spec_from_file_location(
            mod_name,
            src_dir / "wharttest_ai" / "requirement_tools.py",
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        if str(src_dir) in sys.path:
            sys.path.remove(str(src_dir))


def _make_runtime(tmp_path: Path):
    worker_mod = _load_worker()
    import store as store_mod  # type: ignore[import-not-found]

    rt = worker_mod.RequirementsRuntime(store_mod.RequirementsStore(tmp_path / "req-wave6"))
    host = {"tenantId": "t-1", "projectId": "p-wave6", "userId": "u-1", "userDisplayName": "QA"}

    def call(action: str, body: dict | None = None) -> dict:
        return rt.handle_invoke(action, {"_host": host, **(body or {})})

    return call


def test_candidate_in_split_scope_matches_unnumbered_and_rejects_foreign_numbers() -> None:
    worker = _load_worker()
    match = worker._candidate_in_split_scope
    scope = "4.4 消息通知模块"
    # 逐字同键（含空白 / (#N) 后缀归一）
    assert match("4.4 消息通知模块", scope) is True
    assert match("4.4消息通知模块", scope) is True
    assert match("4.4 消息通知模块 (#3)", scope) is True
    # 模型丢了章节号：去编号键相同 → 放行（本缺陷的修复点）
    assert match("消息通知模块", scope) is True
    assert match(" 消息通知模块 ", scope) is True
    # 带其它模块编号的同名候选仍拒收：绝不借壳（WHTEST-1347）
    assert match("4.1 消息通知模块", scope) is False
    assert match("4.11 消息通知模块", scope) is False
    # 完全无关的模块
    assert match("用户管理模块", scope) is False
    # 没有编号的目标模块：宽松键与精确键一致，行为同旧口径
    assert match("登录模块", "登录模块") is True
    assert match("4.1 登录模块", "登录模块") is False


def test_scoped_split_parse_keeps_unnumbered_candidate(tmp_path: Path) -> None:
    call = _make_runtime(tmp_path)
    md = (
        "# 轻记管理系统需求\n"
        "## 4.1 用户管理模块\n用户登录、注销与权限分配。\n"
        "## 4.4 消息通知模块\n站内信与审批待办推送。\n"
    ).encode()
    imp = call(
        "documents/import",
        {
            "name": "增量拆解文档",
            "docType": "PRD",
            "versionLabel": "v1",
            "filename": "wave6.md",
            "fileBase64": base64.b64encode(md).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    modules = imp["document"]["modules"]
    target = next(m for m in modules if m["name"] == "4.4 消息通知模块")
    other = next(m for m in modules if m["name"] == "4.1 用户管理模块")
    assert target["id"] != other["id"]

    raw = json.dumps(
        {
            "modules": [
                {
                    # 模型回显丢了章节号：修前会被逐字比对丢弃 → 该模块 0 产出
                    "name": "消息通知模块",
                    "confidence": 90,
                    "requirements": [
                        {"title": "站内通知", "description": "登录后推送站内信", "priority": "P1"},
                    ],
                },
                {
                    # 带其它模块编号的同名候选：范围外，仍要丢
                    "name": "4.1 消息通知模块",
                    "confidence": 90,
                    "requirements": [{"title": "借壳条目"}],
                },
            ],
        },
        ensure_ascii=False,
    )
    res = call(
        "ai/prepare-split",
        {
            "documentId": imp["document"]["id"],
            "moduleId": target["id"],
            "mode": "full",
            "parseRawText": raw,
            "language": "zh",
        },
    )
    assert res["ok"] is True
    names = [c["name"] for c in res["candidates"]]
    assert names == ["消息通知模块"], names
    assert res["candidates"][0]["requirements"][0]["title"] == "站内通知"


def test_split_no_output_reason_distinguishes_none_vs_low_confidence() -> None:
    tools = _load_requirement_tools()
    reason = tools._split_no_output_reason
    zh_none = reason(candidate_count=0, picked_count=0, scope_names=["4.4 消息通知模块"], language="zh")
    assert "没有拆出任何需求候选" in zh_none and "4.4 消息通知模块" in zh_none
    zh_low = reason(candidate_count=2, picked_count=0, scope_names=["4.4 消息通知模块"], language="zh")
    assert "置信度" in zh_low and "2 个模块候选" in zh_low
    en_none = reason(candidate_count=0, picked_count=0, scope_names=[], language="en")
    assert "no requirement candidates" in en_none
    en_low = reason(candidate_count=3, picked_count=1, scope_names=[], language="en")
    assert "3 module candidate(s)" in en_low and "confidence" in en_low


def test_worker_scoped_filters_route_through_the_single_matcher() -> None:
    """两处 parse 范围过滤（增量 / 全量）与章节定位都必须走同一归一化匹配口径。"""
    worker_path = (REQ_BACKEND_DIR / "worker.py").read_text(encoding="utf-8")
    assert worker_path.count("_candidate_in_split_scope(") >= 5, "过滤器与章节定位都应收敛到同一匹配器"
    assert "strip().casefold() == wanted" not in worker_path, "旧的逐字比对不应残留"
