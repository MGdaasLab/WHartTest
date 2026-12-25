from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient


def test_approvals_tabs_stats_filtering_and_detail() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        # 1. Pending tab has 6 items sorted by dueAt ascending (overdue first)
        r_pend = client.get("/api/v1/approvals", params={"tab": "pending"})
        assert r_pend.status_code == 200
        pend = r_pend.json()
        assert pend["total"] == 6
        assert pend["tabCounts"] == {"pending": 6, "mine": 4, "done": 0}
        assert pend["stats"]["pendingCount"] == 6
        assert pend["stats"]["overdueCount"] == 2
        assert pend["stats"]["highRiskPendingCount"] == 2
        # Overdue items AP-2026-0133 (-95m) and AP-2026-0136 (-42m) come first
        assert pend["items"][0]["id"] == "AP-2026-0133"
        assert pend["items"][0]["sla"]["sla_status"] == "overdue"
        assert pend["items"][1]["id"] == "AP-2026-0136"

        # 2. Filter by type=security and risk=高
        r_sec = client.get(
            "/api/v1/approvals",
            params={"tab": "pending", "type": "security", "risk": "高"},
        )
        assert r_sec.status_code == 200
        sec_items = r_sec.json()["items"]
        assert len(sec_items) == 1
        assert sec_items[0]["id"] == "AP-2026-0141"

        # 3. Filter by keyword
        r_kw = client.get("/api/v1/approvals", params={"tab": "pending", "keyword": "nuclei"})
        assert r_kw.status_code == 200
        assert [i["id"] for i in r_kw.json()["items"]] == ["AP-2026-0130"]

        # 4. Detail drawer & rules
        r_det = client.get("/api/v1/approvals/AP-2026-0142")
        assert r_det.status_code == 200
        det = r_det.json()
        assert len(det["chain"]) == 3
        assert len(det["materials"]) == 4
        assert len(det["impact"]) == 4
        assert len(det["quickReasons"]) == 4

        r_rules = client.get("/api/v1/approvals/rules")
        assert r_rules.status_code == 200
        rules = r_rules.json()
        # 风险等级 SLA 矩阵是平台能力，保留
        assert [row["risk"] for row in rules["slaMatrix"]] == ["高", "中", "低"]
        # 分类规则属于已删业务域（部署 / 安全工具 / 测试计划 / 环境变更），基座为空并给可读说明
        assert rules["categoryRules"] == []
        assert rules["categoryRulesHint"]
        assert all(row.get("type") != "deploy" for row in rules["categoryRules"])


def test_approvals_actions_approve_reject_forward_remind_withdraw_and_create() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        # 1. Approve AP-2026-0142
        r_app = client.post(
            "/api/v1/approvals/AP-2026-0142/approve",
            json={"comment": "材料齐全，同意"},
        )
        assert r_app.status_code == 200
        approved = r_app.json()
        assert approved["status"] == "approved"
        assert approved["chain"][-1]["state"] == "done"

        # Trying to decide again returns 409
        r_dup = client.post("/api/v1/approvals/AP-2026-0142/approve", json={})
        assert r_dup.status_code == 409

        # 2. Reject without comment returns 400
        r_rej_bad = client.post("/api/v1/approvals/AP-2026-0141/reject", json={"comment": "   "})
        assert r_rej_bad.status_code == 400
        assert r_rej_bad.json()["code"] == "comment_required_for_reject"

        # Reject with comment succeeds
        r_rej_ok = client.post(
            "/api/v1/approvals/AP-2026-0141/reject",
            json={"comment": "缺少回滚 / 脱敏说明"},
        )
        assert r_rej_ok.status_code == 200
        assert r_rej_ok.json()["status"] == "rejected"
        assert r_rej_ok.json()["chain"][-1]["state"] == "rejected"

        # 3. Forward AP-2026-0138
        r_fwd = client.post(
            "/api/v1/approvals/AP-2026-0138/forward",
            json={"target": "周航 · 测试负责人", "note": "请测试负责人复核计划排期"},
        )
        assert r_fwd.status_code == 200
        fwd = r_fwd.json()
        assert fwd["status"] == "forwarded"
        assert fwd["forwardedTo"] == "周航"

        # 4. Remind AP-2026-0129 (mine, processing)
        r_rem = client.post("/api/v1/approvals/AP-2026-0129/remind")
        assert r_rem.status_code == 200
        assert r_rem.json()["item"]["remindCount"] == 1

        # 5. Withdraw AP-2026-0127 (mine, processing)
        r_wd = client.post("/api/v1/approvals/AP-2026-0127/withdraw")
        assert r_wd.status_code == 200
        assert r_wd.json()["status"] == "withdrawn"

        # 6. Create new approval ticket -> AP-2026-0143 in mine tab
        r_create = client.post(
            "/api/v1/approvals",
            json={
                "type": "plan",
                "project": "电商平台自动化测试",
                "object": "测试计划 · 支付链路压测准入",
                "risk": "高",
                "approver": "赵敏 · 安全负责人",
                "slaMinutes": 120,
                "note": "申请今晚压测窗口",
            },
        )
        assert r_create.status_code == 200
        created = r_create.json()
        assert created["id"] == "AP-2026-0143"
        assert created["status"] == "processing"
        assert created["mine"] is True

        # Verify tab counts after all operations:
        # pending: 6 - 3 (approved, rejected, forwarded) = 3
        # mine: 4 + 1 (created) = 5
        # done: 种子里的 4 条已办 decidedBy 是旧种子名「段先生」，不算在当前 actor（管理员）名下；
        # 本次 3 条动作（approved, rejected, forwarded by 管理员）= 3
        r_stats = client.get("/api/v1/approvals/stats")
        assert r_stats.status_code == 200
        st = r_stats.json()
        assert st["pendingCount"] == 3
        assert st["mineCount"] == 5
        assert st["doneCount"] == 3
