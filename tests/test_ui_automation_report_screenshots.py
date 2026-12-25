"""WHTEST-2238：UI 自动化每步必留截图——HTML 报告全量嵌入 + 截图缺失可见（worker 侧）。

导出的 HTML 报告「部分执行无截图」在 worker 侧有两层根因，这里钉住：

- ``exports/run`` 不再把图片字节塞进单帧。旧实现整份报告的全部截图共用 340 KB 预算、总体 580 KB，
  超出即丢（多用例的执行往往只有头一两个用例还剩图）；现在每张截图都以
  ``wht-shot:<artifactId>:<sizeBytes>`` 占位，由插件页面取回后嵌原图或缩略图
  （前端逻辑的用例在 ``frontend/src/pages/ui-automation/runs/detail/reportExport.test.ts``）。
- 节点截到了却没回流入库 / 节点侧就没截到的步骤，在 message 里明示，不再静默留空。
- 截图图注对回步骤（「步骤 N · 步骤描述」），不再显示产物文件名；对不回步骤的沿用存储的展示名。

节点侧采集（JPEG、重试、CDP 兜底）见 ``tests/test_ui_steps_node_runner.py``。
"""

from __future__ import annotations

import base64
from collections.abc import Callable
from typing import Any

from test_ui_automation_node_runs import (
    _create_case,
    _host,
    _load_modules,
    _runtime,
    _start_steps_run,
)

_SECRET = "SuperSecret99!"
_JPEG_HEAD = b"\xff\xd8\xff\xe0"


def _jpeg(size: int, filler: int) -> bytes:
    """A byte string with a JPEG magic prefix and exactly ``size`` bytes."""
    return _JPEG_HEAD + bytes([filler]) * (size - len(_JPEG_HEAD))


def _run(engine: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": "run-1",
        "code": "RUN-0001",
        "name": "批量执行",
        "status": "done",
        "engine": engine,
        "passed": len(results),
        "total": len(results),
        "passRate": 100,
        "durationMs": 1200,
        "nodeName": "CI 测试机",
        "environmentName": "Staging",
        "headless": True,
        "errorMessage": "",
        "results": results,
    }


def _build(
    engine: str,
    results: list[dict[str, Any]],
    loader: Callable[[str], dict[str, Any] | None],
    **kwargs: Any,
) -> tuple[str, int, bool]:
    exports = _load_modules()["script_export"]
    return exports.build_run_report(
        _run(engine, results),
        project_name="演示项目",
        version_name="v1.0.0",
        artifact_loader=loader,
        **kwargs,
    )


# ---------- 报告骨架：每张截图一个占位符，不再有共用预算 ----------


def test_report_skeleton_references_every_shot_no_matter_how_big_they_are() -> None:
    """6 个用例 × 6 张 500 KB 的截图（共 18 MB）：36 张全部有占位符，骨架只有几 KB。

    旧实现里这些截图共用 340 KB 预算、整份报告超 580 KB 就一张不剩——「部分执行无截图」的直接原因。
    """
    results = [
        {
            "caseId": f"c-{i}",
            "code": f"UIC-000{i}",
            "name": f"用例 {i}",
            "status": "passed",
            "durationMs": 100,
            "message": "",
            "steps": [],
            "lastUrl": "",
            "screenshotIds": [f"art-{i}{j}" for j in range(6)],
            "screenshotNames": [f"step_{j}_fill" for j in range(6)],
        }
        for i in range(6)
    ]
    sizes = {shot_id: 500_000 for row in results for shot_id in row["screenshotIds"]}
    html, exported, truncated = _build("whart-ui", results, lambda shot_id: {"sizeBytes": sizes[shot_id]})
    assert exported == 6 and truncated is False
    assert html.count('src="wht-shot:') == 36
    for shot_id, size in sizes.items():
        assert f'src="wht-shot:{shot_id}:{size}"' in html
    assert "data:image" not in html
    assert len(html.encode("utf-8")) < 20_000
    # 图注（截图名）与 alt 保留，报告结构不变。
    assert html.count("<figcaption>step_3_fill</figcaption>") == 6
    assert 'alt="step_3_fill"' in html


def test_report_keeps_placeholders_for_every_case_of_a_playwright_steps_run() -> None:
    steps = [
        {"no": n, "action": "click", "status": "passed", "durationMs": 5, "message": "", "screenshotId": f"art-{n}"}
        for n in range(1, 4)
    ]
    results = [
        {
            "caseId": f"c-{i}",
            "code": f"UIC-000{i}",
            "name": f"用例 {i}",
            "status": "passed",
            "durationMs": 100,
            "message": "",
            "steps": steps,
            "lastUrl": "",
            "screenshotId": "art-3",
            "screenshotIds": ["art-1", "art-2", "art-3"],
        }
        for i in range(12)
    ]
    html, exported, truncated = _build("playwright", results, lambda shot_id: {"sizeBytes": 300})
    assert exported == 12 and truncated is False
    # 12 个用例都带着自己的 3 张截图（旧预算 340 KB 下只有第一个用例还剩图）。
    assert html.count('src="wht-shot:art-1:300"') == 12
    assert html.count('src="wht-shot:art-3:300"') == 12


def test_report_leaves_out_figures_for_artifacts_that_no_longer_exist() -> None:
    results = [
        {
            "caseId": "c-1",
            "code": "UIC-0001",
            "name": "登录",
            "status": "passed",
            "durationMs": 1,
            "message": "",
            "steps": [],
            "lastUrl": "",
            "screenshotIds": ["art-ok", "art-gone", "art-nosize"],
        }
    ]
    def loader(shot_id: str) -> dict[str, Any] | None:
        if shot_id == "art-gone":
            return None
        if shot_id == "art-ok":
            return {"sizeBytes": 10}
        return {"sizeBytes": None}

    html, exported, truncated = _build("whart-ui", results, loader)
    assert exported == 1 and truncated is False
    assert 'src="wht-shot:art-ok:10"' in html
    assert "art-gone" not in html
    # 体积缺失按 0 计（页面取到真图后以实际字节为准），不至于丢图。
    assert 'src="wht-shot:art-nosize:0"' in html


def test_report_announces_omitted_cases_when_the_text_alone_is_too_large(
    monkeypatch: Any,
) -> None:
    """骨架只有文本：只有超大执行才会超单帧预算而省略尾部用例——省略了必须在报告里明示。"""
    exports = _load_modules()["script_export"]
    results = [
        {
            "caseId": f"c-{i}",
            "code": f"UIC-{i:03d}",
            "name": "用例名称" * 30,
            "status": "passed",
            "durationMs": 1,
            "message": "步骤说明" * 60,
            "steps": [],
            "lastUrl": "",
        }
        for i in range(40)
    ]
    def loader(_shot_id: str) -> dict[str, Any] | None:
        return None

    full, exported_full, truncated_full = _build("playwright", results, loader)
    assert exported_full == 40 and truncated_full is False
    assert "已省略最后" not in full

    monkeypatch.setattr(exports, "MAX_REPORT_BYTES", 6_000)
    html, exported, truncated = _build("playwright", results, loader)
    assert truncated is True and 0 < exported < 40
    assert f"报告超出体积上限，已省略最后 {40 - exported} 条用例的结果。" in html
    english, exported_en, truncated_en = _build("playwright", results, loader, language="en")
    assert truncated_en is True and exported_en == exported
    assert f"The report exceeds its size limit; the last {40 - exported_en} case(s) are omitted." in english


# ---------- exports/run：真实 worker 链路（分块入库 → node-result → 收尾 → 导出） ----------


def _import_shot(rt: Any, host: dict[str, Any], run_id: str, order: int, filler: int) -> dict[str, str]:
    name = f"whart-ui-{order:02d}-step-{order:02d}.jpg"
    imported = rt.handle_invoke(
        "artifacts/import-chunk",
        {
            "_host": host,
            "runId": run_id,
            "name": name,
            "mime": "image/jpeg",
            "seq": 1,
            "total": 1,
            "contentB64": base64.b64encode(_jpeg(200_000, filler)).decode("ascii"),
        },
    )
    assert imported["ok"] is True and imported["artifactId"], imported
    return {"artifactId": str(imported["artifactId"]), "name": name, "srcName": f"step-{order:02d}.jpg"}


def _report_case(
    rt: Any,
    host: dict[str, Any],
    run_id: str,
    case: dict[str, Any],
    *,
    fillers: tuple[int, ...],
    drop_refs: tuple[int, ...] = (),
) -> list[dict[str, str]]:
    """One steps case through the node protocol: every step reports a shot, each shot is imported."""
    taken = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert taken["done"] is False and taken["case"]["caseId"] == case["id"], taken
    refs = [_import_shot(rt, host, run_id, order, filler) for order, filler in enumerate(fillers, start=1)]
    visible = [ref for ref in refs if int(ref["srcName"][5:7]) not in drop_refs]
    res = rt.handle_invoke(
        "runs/node-result",
        {
            "_host": host,
            "runId": run_id,
            "caseId": case["id"],
            "exitCode": 0,
            "timedOut": False,
            "message": "节点 Playwright 步骤引擎（Node.js）执行成功（exit 0）。",
            "outRecord": {
                "runner": "node-playwright",
                "status": "passed",
                "finalUrl": "https://demo.example.com/home",
                "steps": [
                    {"index": order, "status": "passed", "message": f"第 {order} 步", "screenshot": ref["srcName"], "screenshotError": "", "durationMs": 5}
                    for order, ref in enumerate(refs, start=1)
                ],
                "screenshots": [ref["srcName"] for ref in refs],
            },
            "durationMs": 420,
            "caseStatus": "passed",
            "screenshotArtifactIds": [ref["artifactId"] for ref in visible],
            "screenshots": visible,
        },
    )
    assert res["ok"] is True, res
    return refs


def test_exports_run_returns_a_single_frame_skeleton_covering_every_case(tmp_path: Any) -> None:
    """两个用例各 3 张 200 KB 截图（共 1.2 MB）：骨架仍是单帧小文本，6 张截图全部有占位符且带体积。"""
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-report-all")
    host = _host()
    c1 = _create_case(rt, host, name="登录")
    c2 = _create_case(rt, host, name="登出")
    started = _start_steps_run(rt, host, [c1["id"], c2["id"]])
    run_id = started["runId"]
    refs = [
        *_report_case(rt, host, run_id, c1, fillers=(1, 2, 3)),
        *_report_case(rt, host, run_id, c2, fillers=(4, 5, 6)),
    ]
    done = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert done["done"] is True and done["status"] == "finished"
    assert rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})["ok"] is True

    rep = rt.handle_invoke(
        "exports/run",
        {"_host": host, "runId": run_id, "projectName": "演示项目", "versionName": "v1.0.0", "language": "zh"},
    )
    assert rep["ok"] is True and rep["mimeType"] == "text/html"
    assert rep["filename"].startswith("ui-report-") and rep["filename"].endswith(".html")
    assert rep["exported"] == 2 and rep["total"] == 2 and rep["truncated"] is False
    # 骨架不含图片字节：6 张共 1.2 MB 的截图，响应只有几 KB（远低于 T1 单帧预算）。
    assert len(rep["contentBase64"]) < 20_000
    html = base64.b64decode(rep["contentBase64"]).decode("utf-8")
    assert "data:image" not in html
    assert html.count('src="wht-shot:') == 6
    for ref in refs:
        assert f'src="wht-shot:{ref["artifactId"]}:200000"' in html
    assert "CI 测试机" in html and "Staging" in html
    # 图注对回步骤（这批步骤没有可读描述，只有「步骤 N」），不再是产物文件名 whart-ui-01-step-01.jpg。
    assert html.count("<figcaption>步骤 3</figcaption>") == 2
    assert "<figcaption>whart-ui-" not in html
    # 占位符指向的产物都读得回来（页面据此取图、按体积决定嵌原图还是缩略图）。
    for ref in refs:
        art = rt.handle_invoke("artifacts/get", {"_host": host, "artifactId": ref["artifactId"]})
        assert art["ok"] is True and art["sizeBytes"] == 200_000 and art["mimeType"] == "image/jpeg"


# ---------- 图注：截图对回步骤，不再显示文件名 ----------


def _captioned_case() -> dict[str, Any]:
    steps = [
        {"no": 1, "name": "打开登录页", "action": "goto", "status": "passed", "message": "已打开 /login", "screenshotId": "art-1"},
        {"no": 2, "action": "fill", "target": "用户名", "value": "alice", "status": "passed", "message": "", "screenshotId": "art-2"},
        {"no": 3, "action": "click", "target": "登录", "status": "passed", "message": "", "screenshotId": "art-3"},
        {"no": 4, "action": "screenshot", "status": "passed", "message": "已截取当前视口截图", "screenshotId": "art-4"},
        # 第 5 步的截图没入库：screenshotIds 里没有它，也就不出图注。
        {"no": 5, "action": "click", "target": "提交", "status": "passed", "message": "", "screenshotId": ""},
        # 非字典的脏行不得让图注计算出错。
        "junk",
    ]
    return {
        "caseId": "c-1",
        "code": "UIC-0003",
        "name": "密码错误登录",
        "status": "passed",
        "durationMs": 9001,
        "message": "",
        "steps": steps,
        "lastUrl": "",
        "screenshotIds": ["art-1", "art-2", "art-3", "art-4", "art-x"],
        "screenshotNames": [
            "whart-ui-01-step-01.jpg",
            "whart-ui-02-step-02.jpg",
            "whart-ui-03-step-03.jpg",
            "whart-ui-04-step-04.jpg",
            "step_9_done",
        ],
    }


def _any_artifact(_shot_id: str) -> dict[str, Any] | None:
    return {"sizeBytes": 200_000}


def test_report_captions_screenshots_by_their_step_instead_of_file_name() -> None:
    """WHTEST-2238 追加：步骤行自带 screenshotId，图注写「步骤 N · 步骤描述」，不再是产物文件名。"""
    html, exported, truncated = _build("playwright", [_captioned_case()], _any_artifact)
    assert exported == 1 and truncated is False
    assert "<figcaption>步骤 1 · 打开登录页</figcaption>" in html
    assert "<figcaption>步骤 2 · 输入「alice」到「用户名」</figcaption>" in html
    assert "<figcaption>步骤 3 · 点击「登录」</figcaption>" in html
    # 显式「截图」步骤没有可读描述：只有「步骤 N」。
    assert "<figcaption>步骤 4</figcaption>" in html
    # 对不回步骤的截图沿用存储的展示名。
    assert "<figcaption>step_9_done</figcaption>" in html
    assert "whart-ui-0" not in html
    # alt 与图注同文。
    assert 'alt="步骤 3 · 点击「登录」"' in html
    # 图注条数 = 实际出图的张数（第 5 步没入库，不出图）。
    assert html.count("<figcaption>") == 5


def test_report_step_captions_are_bilingual() -> None:
    html, _exported, _truncated = _build("playwright", [_captioned_case()], _any_artifact, language="en")
    assert "<figcaption>Step 1 · 打开登录页</figcaption>" in html
    assert '<figcaption>Step 2 · Fill "alice" into "用户名"</figcaption>'.replace('"', "&quot;") in html
    assert "<figcaption>Step 3 · Click &quot;登录&quot;</figcaption>" in html
    assert "<figcaption>Step 4</figcaption>" in html
    assert "<figcaption>step_9_done</figcaption>" in html


def test_report_keeps_stored_names_for_task_level_rows_without_steps() -> None:
    """whart-ui 任务级行没有步骤可对：图注沿用存储的展示名（如 step_1_fill），不冒充步骤。"""
    row = _captioned_case()
    row["steps"] = []
    row["screenshotNames"] = ["step_1_fill", "step_2_click", "step_3_done", "", ""]
    html, _exported, _truncated = _build("whart-ui", [row], _any_artifact)
    assert "<figcaption>step_1_fill</figcaption>" in html
    assert "<figcaption>step_2_click</figcaption>" in html
    assert "<figcaption>step_3_done</figcaption>" in html
    assert html.count("<figcaption>") == 3
    assert "步骤 1 ·" not in html and "步骤 4" not in html


# ---------- 截图缺失可见：节点截到没入库 / 节点侧没截到 ----------


def test_steps_without_a_stored_shot_or_with_a_capture_error_say_so() -> None:
    engine = _load_modules()["whart_ui_engine"]
    record = {
        "status": "failed",
        "steps": [
            {"index": 1, "status": "passed", "message": "已打开 /", "screenshot": "step-01.jpg", "screenshotError": ""},
            {"index": 2, "status": "passed", "message": "已填写", "screenshot": "step-02.jpg"},
            {
                "index": 3,
                "status": "passed",
                "message": "已点击",
                "screenshot": "",
                "screenshotError": "Page.screenshot: Timeout 8000ms exceeded.",
            },
            {"index": 4, "status": "skipped", "message": "前序步骤失败，本步骤未执行", "screenshot": ""},
            {"index": 5, "status": "passed", "message": "", "screenshot": "", "screenshotError": f"节点目录不可写 {_SECRET}"},
            {
                "index": 6,
                "status": "failed",
                "message": "截图失败：Session closed.",
                "screenshot": "",
                "screenshotError": "Session closed.",
            },
        ],
    }
    refs = [{"artifactId": "art-1", "name": "whart-ui-01-step-01.jpg", "srcName": "step-01.jpg"}]
    steps = engine.map_node_steps(record, {_SECRET}, refs)
    # 回流成功的步骤：原样，不多一个字。
    assert steps[0]["screenshotId"] == "art-1" and steps[0]["message"] == "已打开 /"
    # 节点截到了（screenshot 有文件名）、回流 / 入库缺了这一张：明示，且不改步骤成败。
    assert steps[1]["screenshotId"] == "" and steps[1]["status"] == "passed"
    assert steps[1]["message"] == "已填写；截图保存失败（step-02.jpg）"
    # 节点侧就没截到（托管 runner 记的原因）。
    assert steps[2]["screenshotId"] == "" and steps[2]["status"] == "passed"
    assert steps[2]["message"] == "已点击；截图失败：Page.screenshot: Timeout 8000ms exceeded."
    # 没执行过的步骤不提截图。
    assert steps[3]["message"] == "前序步骤失败，本步骤未执行"
    # 原因里的密钥照样掩码；步骤原本没有消息时只有这条注记。
    assert steps[4]["message"] == "截图失败：节点目录不可写 ******"
    # 显式「截图」步骤失败：runner 已把原因写进 message，不重复追加。
    assert steps[5]["status"] == "failed" and steps[5]["message"] == "截图失败：Session closed."


def test_missing_shot_notes_reach_the_stored_run_and_the_exported_report(tmp_path: Any) -> None:
    mods = _load_modules()
    rt = _runtime(tmp_path, mods, dirname="ua-report-missing")
    host = _host()
    case = _create_case(rt, host, name="登录")
    started = _start_steps_run(rt, host, [case["id"]])
    run_id = started["runId"]
    # 第 2 步的截图回流失败（宿主只回传了第 1、3 张的引用）。
    refs = _report_case(rt, host, run_id, case, fillers=(1, 2, 3), drop_refs=(2,))
    done = rt.handle_invoke("runs/node-next", {"_host": host, "runId": run_id})
    assert done["done"] is True
    assert rt.handle_invoke("runs/node-finalize", {"_host": host, "runId": run_id})["ok"] is True

    row = rt.handle_invoke("runs/get", {"_host": host, "runId": run_id})["item"]["results"][0]
    assert row["status"] == "passed"
    assert [s["screenshotId"] for s in row["steps"]] == [refs[0]["artifactId"], "", refs[2]["artifactId"]]
    assert row["steps"][0]["message"] == "第 1 步"
    assert row["steps"][1]["message"] == "第 2 步；截图保存失败（step-02.jpg）"
    assert row["steps"][1]["status"] == "passed"
    assert row["steps"][2]["message"] == "第 3 步"
    # 用例级截图清单只列真正入库的那两张。
    assert row["screenshotIds"] == [refs[0]["artifactId"], refs[2]["artifactId"]]

    rep = rt.handle_invoke("exports/run", {"_host": host, "runId": run_id, "language": "zh"})
    html = base64.b64decode(rep["contentBase64"]).decode("utf-8")
    assert "第 2 步；截图保存失败（step-02.jpg）" in html
    assert html.count('src="wht-shot:') == 2
