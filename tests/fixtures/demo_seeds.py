from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from wharttest_services.core_plugins import CoreServicesContainer
from wharttest_services.governance import CoreApprovalService
from wharttest_services.identity import (
    ApiKeyRecord,
    OrganizationRecord,
    Project,
    ProjectMember,
    RoleRecord,
    SsoProviderConfig,
    hash_password,
)


@lru_cache(maxsize=1)
def _default_demo_password_hash() -> str:
    """固定测试种子密码与盐的 scrypt 哈希结果确定且不可变，避免每个用例重复计算 ~40ms。"""
    return hash_password("WhartTest@2026", salt="whart2026salt01")


def seed_identity(identity: Any) -> None:
    """Populate demo users, organizations, SSO providers, API keys, and projects for unit tests."""
    identity.current_project_id = "ecommerce"
    default_pwd_hash = _default_demo_password_hash()

    demo_users: dict[str, dict[str, Any]] = {
        "u-lead": {
            "id": "u-lead",
            "tenantId": "t-1",
            "email": "user1@example.com",
            "displayName": "张三",
            "role": "lead",
            "orgId": "ORG-PAY",
            "orgName": "支付组",
            "status": "active",
            "presence": "在线",
            "lastActiveLabel": "5 分钟前",
            "passwordHash": default_pwd_hash,
            "mfaEnabled": False,
            "mfaSecret": None,
            "recoveryCodes": [],
            "lastLoginAt": "2026-11-17T09:45:00+08:00",
        },
        "u-tester": {
            "id": "u-tester",
            "tenantId": "t-1",
            "email": "user2@example.com",
            "displayName": "李四",
            "role": "tester",
            "orgId": "ORG-USER",
            "orgName": "用户中心组",
            "status": "active",
            "presence": "在线",
            "lastActiveLabel": "22 分钟前",
            "passwordHash": default_pwd_hash,
            "mfaEnabled": False,
            "mfaSecret": None,
            "recoveryCodes": [],
            "lastLoginAt": "2026-11-17T11:10:00+08:00",
        },
        "u-user3": {
            "id": "u-user3",
            "tenantId": "t-1",
            "email": "user3@example.com",
            "displayName": "王五",
            "role": "admin",
            "orgId": "ORG-PLAT",
            "orgName": "平台组",
            "status": "active",
            "presence": "离线",
            "lastActiveLabel": "2 小时前",
            "passwordHash": default_pwd_hash,
            "mfaEnabled": False,
            "mfaSecret": None,
            "recoveryCodes": [],
            "lastLoginAt": "2026-11-17T08:00:00+08:00",
        },
        "u-user4": {
            "id": "u-user4",
            "tenantId": "t-1",
            "email": "user4@example.com",
            "displayName": "赵六",
            "role": "tester",
            "orgId": "ORG-MKT",
            "orgName": "营销组",
            "status": "active",
            "presence": "离线",
            "lastActiveLabel": "昨天 18:40",
            "passwordHash": default_pwd_hash,
            "mfaEnabled": False,
            "mfaSecret": None,
            "recoveryCodes": [],
            "lastLoginAt": "2026-11-16T18:40:00+08:00",
        },
        "u-security": {
            "id": "u-security",
            "tenantId": "t-1",
            "email": "user5@example.com",
            "displayName": "孙七",
            "role": "security",
            "orgId": "ORG-PLAT",
            "orgName": "平台组",
            "status": "active",
            "presence": "在线",
            "lastActiveLabel": "12 分钟前",
            "passwordHash": default_pwd_hash,
            "mfaEnabled": False,
            "mfaSecret": None,
            "recoveryCodes": [],
            "lastLoginAt": "2026-11-17T08:30:00+08:00",
        },
        "u-viewer": {
            "id": "u-viewer",
            "tenantId": "t-1",
            "email": "user6@example.com",
            "displayName": "周八",
            "role": "viewer",
            "orgId": "ORG-EXT",
            "orgName": "外部协作",
            "status": "active",
            "presence": "离线",
            "lastActiveLabel": "10-25 16:20",
            "passwordHash": default_pwd_hash,
            "mfaEnabled": False,
            "mfaSecret": None,
            "recoveryCodes": [],
            "lastLoginAt": "2026-10-25T16:20:00+08:00",
        },
    }
    identity._users.update(demo_users)
    identity._user_seq = len(identity._users)

    if "u-admin" in identity._users:
        identity._users["u-admin"]["orgId"] = "ORG-2041"
        identity._users["u-admin"]["orgName"] = "质量工程部"
    # 基座默认根组织（DEFAULT / 默认组织）保留，演示组织作为其下级组织，
    # 保证"一个租户只有一个根组织"的不变量在演示数据下同样成立。
    identity._organizations.update(
        {
            "ORG-2041": OrganizationRecord(
                id="ORG-2041",
                tenant_id="t-1",
                code="ORG-2041",
                name="质量工程部",
                description="WHartTest 质量工程部",
                leader="段先生",
                member_count=1,
                parent_id="DEFAULT",
                is_root=False,
                status="启用",
                created_at="2025-03-18",
            ),
            "ORG-PAY": OrganizationRecord(
                id="ORG-PAY",
                tenant_id="t-1",
                code="ORG-PAY",
                name="支付组",
                description="支付、退款与对账",
                leader="张三",
                member_count=6,
                parent_id="ORG-2041",
                is_root=False,
                status="启用",
            ),
            "ORG-USER": OrganizationRecord(
                id="ORG-USER",
                tenant_id="t-1",
                code="ORG-USER",
                name="用户中心组",
                description="登录、资料与权限",
                leader="李四",
                member_count=5,
                parent_id="ORG-2041",
                is_root=False,
                status="启用",
            ),
            "ORG-MKT": OrganizationRecord(
                id="ORG-MKT",
                tenant_id="t-1",
                code="ORG-MKT",
                name="营销组",
                description="促销、优惠券与活动",
                leader="赵六",
                member_count=4,
                parent_id="ORG-2041",
                is_root=False,
                status="启用",
            ),
            "ORG-PLAT": OrganizationRecord(
                id="ORG-PLAT",
                tenant_id="t-1",
                code="ORG-PLAT",
                name="平台组",
                description="基础设施与工具链",
                leader="王五",
                member_count=5,
                parent_id="ORG-2041",
                is_root=False,
                status="启用",
            ),
            "ORG-EXT": OrganizationRecord(
                id="ORG-EXT",
                tenant_id="t-1",
                code="ORG-EXT",
                name="外部协作",
                description="供应商与外包团队",
                leader="周八",
                member_count=4,
                parent_id="ORG-2041",
                is_root=False,
                status="启用",
            ),
        }
    )
    identity._org_seq = len(identity._organizations)
    identity._roles.update(
        {
            "lead": RoleRecord(
                id="lead",
                code="qa_lead",
                name="测试负责人",
                role_type="自定义",
                data_scope="本组织及下属项目",
                approval_scope=["ai.tool.high_risk", "data.export"],
                member_count=0,
                permissions=[
                    "approval.decide",
                    "approval.view",
                    "audit.view",
                    "case.write",
                    "project.member.manage",
                    "project.view",
                    "project.write",
                ],
                module_tags=["项目管理", "审批中心", "平台治理"],
                assignable=True,
                description="负责本组织及下属项目协作、项目成员管理与工具审批",
            ),
            "tester": RoleRecord(
                id="tester",
                code="qa_engineer",
                name="测试工程师",
                role_type="自定义",
                data_scope="本项目",
                approval_scope=[],
                member_count=0,
                permissions=["approval.view", "case.write", "project.view"],
                module_tags=["项目管理", "审批中心"],
                assignable=True,
                description="查看授权项目、使用 AI 对话与查看审批记录",
            ),
            "security": RoleRecord(
                id="security",
                code="sec_engineer",
                name="安全工程师",
                role_type="自定义",
                data_scope="本项目",
                approval_scope=["ai.tool.high_risk"],
                member_count=0,
                permissions=["approval.decide", "approval.view", "audit.view", "project.view"],
                module_tags=["项目管理", "审批中心", "平台治理"],
                assignable=True,
                description="负责高危 AI 工具预审与平台审计查看",
            ),
            "viewer": RoleRecord(
                id="viewer",
                code="viewer",
                name="只读用户",
                role_type="自定义",
                data_scope="本项目",
                approval_scope=[],
                member_count=0,
                permissions=["project.view"],
                module_tags=["项目管理"],
                assignable=True,
                description="仅可查看授权项目与基础信息",
            ),
        }
    )
    identity._sync_role_member_counts()
    identity._sync_org_member_counts()

    identity._sso_providers.update(
        {
            "oidc-corp": SsoProviderConfig(
                id="oidc-corp",
                name="企业统一身份",
                protocol="OIDC",
                enabled=True,
                is_default=True,
                issuer_url="https://sso.example.com/oauth2/default",
                client_id="wharttest-web-demo",
                callback_url="https://wharttest.example.com/api/v1/auth/sso/oidc-corp/callback",
                auto_create_user=True,
                default_role="tester",
                allowed_domains=["example.com"],
            ),
            "saml-idp": SsoProviderConfig(
                id="saml-idp",
                name="企业 ADFS / SAML",
                protocol="SAML 2.0",
                enabled=True,
                is_default=False,
                issuer_url="https://adfs.example.com/adfs/services/trust",
                client_id="urn:wharttest:saml:sp",
                callback_url="https://wharttest.example.com/api/v1/auth/sso/saml-idp/callback",
                auto_create_user=True,
                default_role="tester",
                allowed_domains=["example.com"],
            ),
            "github": SsoProviderConfig(
                id="github",
                name="GitHub",
                protocol="OAuth2",
                enabled=True,
                is_default=False,
                issuer_url="https://github.com/login/oauth",
                client_id="github-client-demo",
                callback_url="https://wharttest.example.com/api/v1/auth/sso/github/callback",
                auto_create_user=False,
                default_role="tester",
                allowed_domains=["example.com"],
            ),
            "gitee": SsoProviderConfig(
                id="gitee",
                name="Gitee",
                protocol="OAuth2",
                enabled=False,
                is_default=False,
                issuer_url="https://gitee.com/oauth",
                client_id="gitee-client-demo",
                callback_url="https://wharttest.example.com/api/v1/auth/sso/gitee/callback",
                auto_create_user=False,
                default_role="viewer",
                allowed_domains=["example.com"],
            ),
        }
    )

    seed_raw = "wtk_live_ci_default_runner_key_2026"
    identity._api_keys.update(
        {
            "ak-001": ApiKeyRecord(
                id="ak-001",
                tenant_id="t-1",
                name="GitLab CI 门禁流水线专用密钥",
                prefix="wtk_live_ci_d...",
                key_hash=hashlib.sha256(seed_raw.encode("utf-8")).hexdigest(),
                scopes=["project.view", "execution.run", "execution.view", "case.view"],
                created_by="u-admin",
                created_at="2026-10-15T10:00:00+08:00",
                expires_at="2027-10-15T10:00:00+08:00",
                last_used_at="2026-11-17T14:18:00+08:00",
                status="active",
            )
        }
    )
    identity._api_key_seq = 1

    # 成员行按 WHTEST-821 口径绑到真实账号（名单只认 user_id）：只有姓名的行不再给任何人带来可见性。
    identity._project_members.update(
        {
            "ecommerce": [
                ProjectMember(name="段先生", user_id="u-admin", system_role="管理员", owner=True),
                ProjectMember(name="张三", user_id="u-lead", system_role="测试工程师", owner=False),
                ProjectMember(name="李四", user_id="u-tester", system_role="测试工程师", owner=False),
                ProjectMember(name="吴九", system_role="测试工程师", owner=False),
                ProjectMember(name="赵六", user_id="u-user4", system_role="测试工程师", owner=False),
                ProjectMember(name="周若曦", system_role="测试工程师", owner=False),
                ProjectMember(name="赵敏", system_role="只读", owner=False),
                ProjectMember(name="孙浩", system_role="只读", owner=False),
            ],
            "usercenter": [
                ProjectMember(name="张三", user_id="u-lead", system_role="管理员", owner=True),
                ProjectMember(name="李四", user_id="u-tester", system_role="测试工程师", owner=False),
                ProjectMember(name="周若曦", system_role="测试工程师", owner=False),
                ProjectMember(name="吴九", system_role="测试工程师", owner=False),
                ProjectMember(name="赵敏", system_role="只读", owner=False),
            ],
            "payment": [
                ProjectMember(name="张三", user_id="u-lead", system_role="管理员", owner=True),
                ProjectMember(name="吴九", system_role="测试工程师", owner=False),
                ProjectMember(name="李四", user_id="u-tester", system_role="测试工程师", owner=False),
                ProjectMember(name="段先生", user_id="u-admin", system_role="只读", owner=False),
            ],
            "growth": [
                ProjectMember(name="赵六", user_id="u-user4", system_role="管理员", owner=True),
                ProjectMember(name="段先生", user_id="u-admin", system_role="管理员", owner=False),
                ProjectMember(name="李四", user_id="u-tester", system_role="测试工程师", owner=False),
            ],
        }
    )

    identity._projects.update(
        {
            "ecommerce": Project(
                id="ecommerce",
                tenant_id="t-1",
                name="电商平台自动化测试",
                description="覆盖登录、商品、购物车、订单、支付与优惠券的端到端回归，每日 14:20 定时执行。",
                status="active",
                modules_count=12,
                cases_count=1284,
                created_at="2026-08-03T09:30:00+08:00",
                updated_at="10-27 14:20",
                template="回归模板",
                owner="段先生",
                members_count=8,
            ),
            "usercenter": Project(
                id="usercenter",
                tenant_id="t-1",
                name="用户中心 2.0",
                description="账号体系、实名认证与权限中心的接口与 UI 自动化验证，每周二、五回归。",
                status="active",
                modules_count=8,
                cases_count=842,
                created_at="2026-09-11T14:05:00+08:00",
                updated_at="10-27 13:05",
                template="回归模板",
                owner="张三",
                members_count=5,
            ),
            "payment": Project(
                id="payment",
                tenant_id="t-1",
                name="支付网关回归",
                description="支付渠道对接、退款与对账链路的回归基线，2026-09 完成后归档留档。",
                status="active",
                modules_count=7,
                cases_count=516,
                created_at="2026-09-28T18:40:00+08:00",
                updated_at="09-28 18:40",
                template="复制现有",
                owner="张三",
                members_count=4,
            ),
            "growth": Project(
                id="growth",
                tenant_id="t-1",
                name="营销中台",
                description="优惠券、秒杀、拼团与满减活动的核心计价与高并发回归。",
                status="active",
                modules_count=6,
                cases_count=673,
                created_at="2026-10-12T10:00:00+08:00",
                updated_at="10-26 16:00",
                template="回归模板",
                owner="赵六",
                members_count=3,
            ),
            "other-tenant-proj": Project(
                id="other-tenant-proj",
                tenant_id="t-2",
                name="隔离租户项目",
                status="active",
                cases_count=100,
            ),
        }
    )


def seed_governance(approvals: CoreApprovalService) -> None:
    """Populate 14 prototype approval tickets for unit tests."""
    now_ms = int(approvals._base_now.timestamp() * 1000)
    min_ms = 60_000

    def ago_ms(m: int) -> int:
        return now_ms - m * min_ms

    def later_ms(m: int) -> int:
        return now_ms + m * min_ms

    raw: list[dict[str, Any]] = [
        {
            "id": "AP-2026-0142",
            "type": "deploy",
            "project": "电商平台自动化测试",
            "object": "生产部署 · release/2.8.0 全量发布",
            "sub": "流水线 #2418 · 12 个镜像 · 回滚点 v2.8.0-rc3",
            "submitter": "张三",
            "team": "交易测试组",
            "risk": "高",
            "submittedAt": ago_ms(58),
            "dueAt": later_ms(82),
            "status": "pending",
            "mine": False,
            "chain": [
                {"name": "张三", "role": "提交人 · 交易测试组", "action": "提交部署审批", "time": "58 分钟前", "state": "done", "comment": "release/2.8.0 已通过全部质量门禁，申请全量发布。"},
                {"name": "周航", "role": "测试负责人", "action": "审批通过", "time": "35 分钟前", "state": "done", "comment": "回归通过率 98.6%，遗留缺陷 2 个均为低优先级，同意发布。"},
                {"name": "段先生", "role": "发布经理 · 你", "action": "待审批", "time": "等待你的决定", "state": "active"},
            ],
            "materials": [
                {"icon": "file-code", "name": "变更清单 diff", "meta": "18 个提交 · 6 个服务 · 已通过代码评审"},
                {"icon": "clipboard-check", "name": "质量门禁报告", "meta": "通过率 98.6% · 阻断项 0"},
                {"icon": "package", "name": "制品与镜像清单", "meta": "12 个镜像 · 校验和已签名 · 可回滚"},
                {"icon": "history", "name": "回滚预案", "meta": "v2.8.0-rc3 · 演练 1 次 · 预计 4 分钟"},
            ],
            "impact": [
                {"label": "目标环境", "value": "生产 prod"},
                {"label": "涉及服务", "value": "order / payment / marketing"},
                {"label": "回归范围", "value": "12 个套件 · 486 条用例"},
                {"label": "发布窗口", "value": "今天 20:00 - 22:00"},
            ],
            "notice": "生产发布窗口 22:00 关闭；回滚需发布经理与安全负责人双人复核，结果写入操作日志。",
        },
        {
            "id": "AP-2026-0141",
            "type": "security",
            "project": "支付网关回归",
            "object": "安全工具调用 · sqlmap 高危扫描 pay.example.com",
            "sub": "任务 SEC-0921 · 3 条命令 · 限速 20 rps",
            "submitter": "李四",
            "team": "安全组",
            "risk": "高",
            "submittedAt": ago_ms(36),
            "dueAt": later_ms(24),
            "status": "pending",
            "mine": False,
            "chain": [
                {"name": "李四", "role": "提交人 · 安全组", "action": "提交工具审批", "time": "36 分钟前", "state": "done", "comment": "验证支付回调验签与金额篡改风险，目标为预发布环境，不影响生产流量。"},
                {"name": "赵敏", "role": "安全负责人", "action": "审批通过", "time": "18 分钟前", "state": "done", "comment": "目标与范围已确认，限速 20 rps，同意执行。"},
                {"name": "段先生", "role": "平台审批人 · 你", "action": "待审批", "time": "等待你的决定", "state": "active"},
            ],
            "materials": [
                {"icon": "target", "name": "扫描目标与范围", "meta": "pay.example.com · 登录 / 回调 / 订单接口"},
                {"icon": "terminal", "name": "命令与规则命中", "meta": "sqlmap --risk=2 --level=3 · 命中高危命令规则"},
                {"icon": "clock", "name": "授权窗口", "meta": "今天 17:00 - 17:30 · 单次执行"},
                {"icon": "shield-check", "name": "排除路径", "meta": "/admin/** · 支付真实扣款接口 /pay/confirm"},
            ],
            "impact": [
                {"label": "目标地址", "value": "https://pay.example.com"},
                {"label": "扫描方式", "value": "只读验证 · 限速 20 rps"},
                {"label": "预计时长", "value": "30 分钟（可随时中止）"},
                {"label": "数据影响", "value": "不写入业务数据"},
            ],
            "notice": "扫描命中高危命令规则，需平台审批人二次确认；执行过程与结果会自动写入安全审计。",
        },
        {
            "id": "AP-2026-0138",
            "type": "plan",
            "project": "电商平台自动化测试",
            "object": "测试计划 · 双十一大促全链路回归（v2.8 准入）",
            "sub": "计划 TP-2026-0118 · 4 个套件 · 86 条用例",
            "submitter": "周航",
            "team": "测试负责人",
            "risk": "中",
            "submittedAt": ago_ms(130),
            "dueAt": later_ms(230),
            "status": "pending",
            "mine": False,
            "chain": [
                {"name": "周航", "role": "提交人 · 测试负责人", "action": "提交计划审批", "time": "2 小时前", "state": "done", "comment": "v2.8 准入回归范围已确认，申请解锁执行并占用 staging 环境。"},
                {"name": "林静", "role": "平台组", "action": "环境确认", "time": "96 分钟前", "state": "done", "comment": "staging 环境已预留，mirror 只读副本可用。"},
                {"name": "段先生", "role": "计划审批人 · 你", "action": "待审批", "time": "等待你的决定", "state": "active"},
            ],
            "materials": [
                {"icon": "layers", "name": "范围与套件", "meta": "购物车 / 订单 / 支付 / 营销 4 个套件"},
                {"icon": "server", "name": "环境与数据", "meta": "staging + mirror · 数据集订单 100 条"},
                {"icon": "target", "name": "准入准出", "meta": "准入：冒烟全绿；准出：通过率 ≥ 95% 且无 P0 缺陷"},
                {"icon": "calendar", "name": "排期与资源", "meta": "今晚 20:00 起 · 预计 6 小时 · 2 名执行人"},
            ],
            "impact": [
                {"label": "目标版本", "value": "v2.8.0 · 双十一发布"},
                {"label": "涉及环境", "value": "staging / mirror"},
                {"label": "执行范围", "value": "4 个套件 · 86 条用例"},
                {"label": "占用资源", "value": "执行器 2 台 · 并发 4"},
            ],
            "notice": "计划通过后将自动解锁执行入口，并把执行结果回写需求覆盖率与发布门禁。",
        },
        {
            "id": "AP-2026-0136",
            "type": "env",
            "project": "用户中心 2.0",
            "object": "环境变更 · 预发布 staging 切换只读数据副本",
            "sub": "环境 ENV-stage · 1 个数据链接 · 2 个变量",
            "submitter": "林静",
            "team": "平台组",
            "risk": "中",
            "submittedAt": ago_ms(180),
            "dueAt": later_ms(-42),
            "status": "pending",
            "mine": False,
            "chain": [
                {"name": "林静", "role": "提交人 · 平台组", "action": "提交环境变更", "time": "3 小时前", "state": "done", "comment": "切换只读副本以避免回归污染 staging 主库，变更可回滚。"},
                {"name": "李四", "role": "数据负责人", "action": "审批通过", "time": "150 分钟前", "state": "done", "comment": "只读账号权限已确认，脱敏规则沿用 mirror 配置。"},
                {"name": "段先生", "role": "环境审批人 · 你", "action": "待审批", "time": "等待你的决定", "state": "active"},
            ],
            "materials": [
                {"icon": "file-code", "name": "变更项 diff", "meta": "2 个变量 · 1 个数据链接 · 1 个 Base URL"},
                {"icon": "history", "name": "回滚步骤", "meta": "保留原连接串 · 一键回切 · 预计 2 分钟"},
                {"icon": "shield-check", "name": "影响评估", "meta": "3 个套件 / 12 条用例 · 无生产依赖"},
            ],
            "impact": [
                {"label": "目标环境", "value": "预览 staging"},
                {"label": "引用套件", "value": "用户中心回归 / 登录 / 权限 3 个"},
                {"label": "变更内容", "value": "变量 2 个 · 数据链接 1 个"},
                {"label": "回滚时间", "value": "2 分钟（保留原配置）"},
            ],
            "notice": "该单据已超过 4 小时 SLA，系统已升级至环境负责人；请优先处理或转交。",
        },
        {
            "id": "AP-2026-0133",
            "type": "deploy",
            "project": "用户中心 2.0",
            "object": "预发布部署 · user-center-api 2.4.1 灰度",
            "sub": "流水线 #2415 · 10% 灰度 · 自动回滚已开启",
            "submitter": "陈默",
            "team": "后端团队",
            "risk": "低",
            "submittedAt": ago_ms(260),
            "dueAt": later_ms(-95),
            "status": "pending",
            "mine": False,
            "chain": [
                {"name": "陈默", "role": "提交人 · 后端团队", "action": "提交灰度部署", "time": "260 分钟前", "state": "done", "comment": "修复登录态刷新问题，先灰度 10% 观察 30 分钟。"},
                {"name": "周航", "role": "测试负责人", "action": "审批通过", "time": "210 分钟前", "state": "done", "comment": "冒烟通过，灰度为低风险变更。"},
                {"name": "段先生", "role": "发布审批人 · 你", "action": "待审批", "time": "等待你的决定", "state": "active"},
            ],
            "materials": [
                {"icon": "package", "name": "制品清单", "meta": "user-center-api 2.4.1 · 校验和一致"},
                {"icon": "clipboard-check", "name": "冒烟结果", "meta": "登录 / 刷新 / 登出 6 条用例全部通过"},
                {"icon": "zap", "name": "回滚开关", "meta": "自动回滚阈值：错误率 > 1%"},
            ],
            "impact": [
                {"label": "目标环境", "value": "预览 staging"},
                {"label": "服务", "value": "user-center-api"},
                {"label": "灰度比例", "value": "10% 流量"},
                {"label": "观察窗口", "value": "30 分钟"},
            ],
            "notice": "低风险灰度部署已超过 1 个工作日响应时限，建议尽快处理以免阻塞后续发布。",
        },
        {
            "id": "AP-2026-0130",
            "type": "security",
            "project": "电商平台自动化测试",
            "object": "安全工具调用 · nuclei 全量模板扫描",
            "sub": "任务 SEC-0918 · 模板 6,842 · 限速 50 rps",
            "submitter": "李四",
            "team": "安全组",
            "risk": "中",
            "submittedAt": ago_ms(300),
            "dueAt": later_ms(360),
            "status": "pending",
            "mine": False,
            "chain": [
                {"name": "李四", "role": "提交人 · 安全组", "action": "提交工具审批", "time": "5 小时前", "state": "done", "comment": "例行全量扫描，目标为内部测试域名，排除生产路径。"},
                {"name": "段先生", "role": "平台审批人 · 你", "action": "待审批", "time": "等待你的决定", "state": "active"},
            ],
            "materials": [
                {"icon": "scan", "name": "模板集与范围", "meta": "nuclei 6,842 个模板 · 3 个测试域名"},
                {"icon": "clock", "name": "限速与排除", "meta": "50 rps · 排除 /logout /pay/confirm"},
                {"icon": "shield-check", "name": "授权说明", "meta": "测试域名授权至 2026-12-31"},
            ],
            "impact": [
                {"label": "目标范围", "value": "3 个测试域名"},
                {"label": "模板数量", "value": "6,842"},
                {"label": "预计时长", "value": "45 分钟"},
                {"label": "执行方式", "value": "只读 · 限速 50 rps"},
            ],
            "notice": "中风险扫描，SLA 剩余 6 小时；若命中高危漏洞会自动转缺陷并通知安全组。",
        },
        {
            "id": "AP-2026-0129",
            "type": "plan",
            "project": "支付网关回归",
            "object": "测试计划 · 支付网关回归 v2.7.2 发布验证",
            "sub": "计划 TP-2026-0115 · 2 个套件 · 38 条用例",
            "submitter": "段先生",
            "team": "测试平台组",
            "risk": "中",
            "submittedAt": ago_ms(80),
            "dueAt": later_ms(160),
            "status": "processing",
            "mine": True,
            "chain": [
                {"name": "段先生", "role": "提交人 · 测试平台组", "action": "提交计划审批", "time": "80 分钟前", "state": "done", "comment": "支付修复版本发布前回归，范围已收敛到支付链路。"},
                {"name": "周航", "role": "测试负责人", "action": "审批中", "time": "等待审批人处理", "state": "active"},
                {"name": "赵敏", "role": "安全负责人", "action": "待审批", "time": "后续节点", "state": "pending"},
            ],
            "materials": [
                {"icon": "layers", "name": "范围与套件", "meta": "支付核心 / 退款 2 个套件 · 38 条用例"},
                {"icon": "server", "name": "环境与数据", "meta": "staging · 数据集支付订单 60 条"},
                {"icon": "target", "name": "准出标准", "meta": "通过率 100% · 无未关闭高优缺陷"},
            ],
            "impact": [
                {"label": "目标版本", "value": "v2.7.2"},
                {"label": "涉及环境", "value": "staging"},
                {"label": "执行范围", "value": "2 个套件 · 38 条用例"},
            ],
            "notice": "申请正在审批中，审批人处理后会通过通知推送结果。",
        },
        {
            "id": "AP-2026-0127",
            "type": "env",
            "project": "电商平台自动化测试",
            "object": "环境变更 · 生产 prod 只读数据账号轮换",
            "sub": "环境 ENV-prod · 1 个密钥 · 双人复核",
            "submitter": "段先生",
            "team": "测试平台组",
            "risk": "高",
            "submittedAt": ago_ms(160),
            "dueAt": later_ms(320),
            "status": "processing",
            "mine": True,
            "chain": [
                {"name": "段先生", "role": "提交人 · 测试平台组", "action": "提交环境变更", "time": "160 分钟前", "state": "done", "comment": "生产只读账号到期前轮换，引用套件无需改动。"},
                {"name": "赵敏", "role": "安全负责人", "action": "审批中", "time": "等待审批人处理", "state": "active"},
                {"name": "李四", "role": "数据负责人", "action": "待审批", "time": "后续节点", "state": "pending"},
            ],
            "materials": [
                {"icon": "key", "name": "密钥轮换说明", "meta": "prod_ro · 有效期 90 天 · 旧密钥保留 24 小时"},
                {"icon": "history", "name": "回滚步骤", "meta": "保留旧密钥 · 回切连接串 · 预计 1 分钟"},
            ],
            "impact": [
                {"label": "目标环境", "value": "生产 prod（只读）"},
                {"label": "引用套件", "value": "生产巡检 / 发布后验证 2 个"},
                {"label": "执行窗口", "value": "今天 22:00 后"},
            ],
            "notice": "生产环境密钥轮换需双人复核；审批通过后旧密钥保留 24 小时用于回滚。",
        },
        {
            "id": "AP-2026-0118",
            "type": "deploy",
            "project": "电商平台自动化测试",
            "object": "部署 · release/2.7.2 热修复回滚演练",
            "sub": "流水线 #2409 · 回滚目标 v2.7.0 · 演练环境",
            "submitter": "段先生",
            "team": "测试平台组",
            "risk": "中",
            "submittedAt": ago_ms(1580),
            "dueAt": ago_ms(1440),
            "status": "rejected",
            "mine": True,
            "decidedBy": "周航",
            "decidedAt": ago_ms(1460),
            "decisionNote": "回滚演练缺少数据校验步骤，补全后再提交。",
            "chain": [
                {"name": "段先生", "role": "提交人 · 测试平台组", "action": "提交部署审批", "time": "昨天", "state": "done", "comment": "演练 release/2.7.2 回滚到 v2.7.0，验证回滚脚本。"},
                {"name": "周航", "role": "测试负责人", "action": "审批驳回", "time": "昨天", "state": "rejected", "comment": "回滚演练缺少数据校验步骤，补全后再提交。"},
            ],
            "materials": [
                {"icon": "package", "name": "回滚制品", "meta": "v2.7.0 · 2 个服务"},
                {"icon": "history", "name": "回滚脚本", "meta": "待补充数据校验步骤"},
            ],
            "impact": [
                {"label": "目标环境", "value": "演练环境"},
                {"label": "回滚目标", "value": "v2.7.0"},
            ],
            "notice": "申请已被驳回：补全数据校验步骤后可重新发起。",
        },
        {
            "id": "AP-2026-0112",
            "type": "security",
            "project": "用户中心 2.0",
            "object": "安全工具调用 · 预发布 burp 被动扫描",
            "sub": "任务 SEC-0915 · 被动模式 · 2 个域名",
            "submitter": "段先生",
            "team": "测试平台组",
            "risk": "低",
            "submittedAt": ago_ms(1560),
            "dueAt": ago_ms(1430),
            "status": "approved",
            "mine": True,
            "decidedBy": "赵敏",
            "decidedAt": ago_ms(1420),
            "decisionNote": "被动扫描风险低，同意执行。",
            "chain": [
                {"name": "段先生", "role": "提交人 · 测试平台组", "action": "提交工具审批", "time": "昨天", "state": "done", "comment": "对预发布登录流程做被动扫描，不主动发包。"},
                {"name": "赵敏", "role": "安全负责人", "action": "审批通过", "time": "昨天", "state": "done", "comment": "被动扫描风险低，同意执行。"},
            ],
            "materials": [
                {"icon": "scan", "name": "扫描范围", "meta": "uc.example.com / uc-api.example.com"},
                {"icon": "shield-check", "name": "被动模式说明", "meta": "仅代理浏览流量 · 不主动攻击"},
            ],
            "impact": [
                {"label": "目标环境", "value": "预览 staging"},
                {"label": "扫描方式", "value": "被动代理"},
            ],
            "notice": "该申请已通过，扫描任务已进入安全测试队列。",
        },
        {
            "id": "AP-2026-0135",
            "type": "security",
            "project": "电商平台自动化测试",
            "object": "安全工具调用 · 订单服务 sqlmap 只读验证",
            "sub": "任务 SEC-0920 · 只读 · 限速 10 rps",
            "submitter": "李四",
            "team": "安全组",
            "risk": "中",
            "submittedAt": ago_ms(372),
            "dueAt": ago_ms(252),
            "status": "approved",
            "mine": False,
            "decidedBy": "段先生",
            "decidedAt": ago_ms(262),
            "decisionNote": "范围与限速确认，同意在预发布环境执行。",
            "chain": [
                {"name": "李四", "role": "提交人 · 安全组", "action": "提交工具审批", "time": "6 小时前", "state": "done", "comment": "验证订单查询注入风险，只读模式。"},
                {"name": "段先生", "role": "平台审批人 · 你", "action": "审批通过", "time": "4 小时前", "state": "done", "comment": "范围与限速确认，同意在预发布环境执行。"},
            ],
            "materials": [
                {"icon": "target", "name": "扫描目标", "meta": "order-staging.example.com"},
                {"icon": "terminal", "name": "执行命令", "meta": "sqlmap --read-only --delay=1"},
            ],
            "impact": [
                {"label": "目标环境", "value": "预览 staging"},
                {"label": "扫描方式", "value": "只读 · 限速 10 rps"},
            ],
            "notice": "",
        },
        {
            "id": "AP-2026-0132",
            "type": "env",
            "project": "用户中心 2.0",
            "object": "环境变更 · staging 新增 ds.report 数据链接",
            "sub": "环境 ENV-stage · 1 个数据链接",
            "submitter": "林静",
            "team": "平台组",
            "risk": "中",
            "submittedAt": ago_ms(442),
            "dueAt": ago_ms(322),
            "status": "rejected",
            "mine": False,
            "decidedBy": "段先生",
            "decidedAt": ago_ms(382),
            "decisionNote": "缺少数据脱敏说明与回滚步骤，请补充后重新提交。",
            "chain": [
                {"name": "林静", "role": "提交人 · 平台组", "action": "提交环境变更", "time": "7 小时前", "state": "done", "comment": "新增报表库只读链接，用于回归数据校验。"},
                {"name": "段先生", "role": "环境审批人 · 你", "action": "审批驳回", "time": "6 小时前", "state": "rejected", "comment": "缺少数据脱敏说明与回滚步骤，请补充后重新提交。"},
            ],
            "materials": [
                {"icon": "database", "name": "数据链接配置", "meta": "mysql://report-staging:3306/report"},
                {"icon": "file-code", "name": "变更 diff", "meta": "1 个数据链接 · 无变量变更"},
            ],
            "impact": [
                {"label": "目标环境", "value": "预览 staging"},
                {"label": "引用范围", "value": "报表 / 用户中心回归"},
            ],
            "notice": "",
        },
        {
            "id": "AP-2026-0128",
            "type": "deploy",
            "project": "支付网关回归",
            "object": "预发布部署 · 营销 activity-api 2.1.0",
            "sub": "流水线 #2412 · 2 个服务 · 自动回滚",
            "submitter": "陈默",
            "team": "后端团队",
            "risk": "低",
            "submittedAt": ago_ms(492),
            "dueAt": ago_ms(412),
            "status": "approved",
            "mine": False,
            "decidedBy": "段先生",
            "decidedAt": ago_ms(426),
            "decisionNote": "灰度范围合理，冒烟通过，同意部署。",
            "chain": [
                {"name": "陈默", "role": "提交人 · 后端团队", "action": "提交部署审批", "time": "8 小时前", "state": "done", "comment": "营销活动配置接口优化，灰度发布。"},
                {"name": "段先生", "role": "发布审批人 · 你", "action": "审批通过", "time": "7 小时前", "state": "done", "comment": "灰度范围合理，冒烟通过，同意部署。"},
            ],
            "materials": [
                {"icon": "package", "name": "制品清单", "meta": "activity-api 2.1.0"},
                {"icon": "clipboard-check", "name": "冒烟结果", "meta": "4 条用例通过"},
            ],
            "impact": [
                {"label": "目标环境", "value": "预览 staging"},
                {"label": "服务", "value": "activity-api"},
            ],
            "notice": "",
        },
        {
            "id": "AP-2026-0121",
            "type": "plan",
            "project": "用户中心 2.0",
            "object": "测试计划 · 用户中心 2.0 冒烟与权限回归",
            "sub": "计划 TP-2026-0111 · 3 个套件 · 42 条用例",
            "submitter": "周航",
            "team": "测试负责人",
            "risk": "中",
            "submittedAt": ago_ms(620),
            "dueAt": ago_ms(500),
            "status": "approved",
            "mine": False,
            "decidedBy": "段先生",
            "decidedAt": ago_ms(478),
            "decisionNote": "范围与准出标准明确，同意执行。",
            "chain": [
                {"name": "周航", "role": "提交人 · 测试负责人", "action": "提交计划审批", "time": "10 小时前", "state": "done", "comment": "版本发布前冒烟与权限回归。"},
                {"name": "段先生", "role": "计划审批人 · 你", "action": "审批通过", "time": "8 小时前", "state": "done", "comment": "范围与准出标准明确，同意执行。"},
            ],
            "materials": [
                {"icon": "layers", "name": "范围与套件", "meta": "登录 / 权限 / 用户中心 3 个套件"},
                {"icon": "target", "name": "准出标准", "meta": "通过率 ≥ 95% · 无 P0 缺陷"},
            ],
            "impact": [
                {"label": "目标版本", "value": "v2.6.0"},
                {"label": "涉及环境", "value": "staging"},
            ],
            "notice": "",
        },
    ]
    for item in raw:
        item["tenant_id"] = "t-1"
        item["submittedAtIso"] = datetime.fromtimestamp(item["submittedAt"] / 1000.0, tz=UTC).isoformat()
        item["dueAtIso"] = datetime.fromtimestamp(item["dueAt"] / 1000.0, tz=UTC).isoformat()
        item["remindCount"] = 0
        approvals._sync_ticket_to_item(item)

    approvals._tickets = raw
    approvals._created_seq = 142


def seed_chat(chat: Any) -> None:
    """Populate demo chat sessions, context groups, memories, and prompts for unit tests."""
    chat._sessions = [
        {
            "id": "sess-001",
            "title": "支付链路用例生成",
            "group": "今天",
            "updatedAt": "14:22",
            "messageCount": 12,
            "status": "in_progress",
            "requirement": "支付链路重构",
            "referencedFilesCount": 3,
            "stats": {
                "tokens": "18.4K",
                "toolCalls": 6,
                "generatedCases": 9,
                "pendingReview": 3,
            },
            "messages": [
                {
                    "id": "msg-001",
                    "role": "user",
                    "sender": "段先生",
                    "time": "14:18",
                    "content": "基于「支付链路重构」需求，帮我生成异常场景用例，重点覆盖支付超时、重复支付与退款失败。",
                },
                {
                    "id": "msg-002",
                    "role": "assistant",
                    "sender": "DeepSeek-V4",
                    "time": "14:19",
                    "tag": "已引用 2 个来源",
                    "thinking": "已读取需求文档，并检索到 9 条相似用例。\n支付链路新增异步通知与幂等键，异常分支从 5 个扩展到 8 个。\n按风险与覆盖缺口排序：支付超时回滚 > 重复支付幂等 > 退款失败补偿。",
                    "content": "已读取需求文档并检索历史用例。支付链路重构引入了异步通知与幂等键，异常分支从原 5 个扩展到 8 个，其中 3 个尚无对应用例。",
                    "toolCalls": [
                        {
                            "name": "读取需求文档 · 支付链路重构需求说明.md",
                            "badge": "4,120 字",
                            "status": "completed",
                            "output": "source: docs/支付链路重构需求说明.md · v2.3\nparse: 6 个用户故事 · 8 个异常分支\nextract: 超时 / 重复支付 / 退款失败 / 金额不一致",
                        },
                        {
                            "name": "检索相似用例 · testcase_index",
                            "badge": "top_k = 12",
                            "status": "completed",
                            "output": "index: 功能用例 1,284 条 · 接口用例 2,146 条\nhit: 9 条相似用例（最高 0.93）· 复用 3 条断言模板",
                        },
                    ],
                    "generatedCases": [
                        {"title": "支付超时订单回滚", "scenario": "网关 30s 无响应，订单仍为待支付", "priority": "P0"},
                        {"title": "重复支付幂等校验", "scenario": "同一订单号连续发起两次支付", "priority": "P0"},
                        {"title": "退款失败补偿对账", "scenario": "退款接口 500 后触发补偿任务", "priority": "P1"},
                    ],
                    "citations": ["支付链路重构需求说明.md", "支付核心回归 · 186 条", "/api/pay/refund"],
                },
                {
                    "id": "msg-003",
                    "role": "user",
                    "sender": "段先生",
                    "time": "14:21",
                    "content": "重复支付那条再展开一下，给出可直接执行的断言步骤。",
                },
                {
                    "id": "msg-004",
                    "role": "assistant",
                    "sender": "DeepSeek-V4",
                    "time": "14:22",
                    "tag": "含代码",
                    "thinking": "用户要求可直接执行的断言步骤。\n先拆网关流水与订单扣款两条链路；并发请求需携带同一个 idempotency-key。\n断言重点：第二次返回 409、网关流水仅 1 条、扣款仅 1 次。",
                    "content": "重复支付的核心是 idempotency-key 在网关侧唯一生效。建议按 4 步构造，断言点集中在网关流水与订单扣款两条链路。",
                    "riskCallout": "预发布环境的支付网关 Mock 默认关闭幂等开关，直接执行可能产生重复流水。请先确认 PAY_IDEMPOTENT=true，或在本地环境 local 运行。",
                },
                {
                    "id": "msg-005",
                    "role": "assistant",
                    "sender": "DeepSeek-V4",
                    "time": "14:23",
                    "content": "已将本次生成的 3 条用例写入待评审列表，并在「异常用例集」中建立关联。需要我继续补充接口层的参数校验脚本吗？",
                },
            ],
        },
        {
            "id": "sess-002",
            "title": "接口用例评审助手",
            "group": "今天",
            "updatedAt": "11:08",
            "messageCount": 8,
            "status": "completed",
            "requirement": "订单中心接口契约",
            "referencedFilesCount": 2,
            "stats": {"tokens": "11.2K", "toolCalls": 3, "generatedCases": 4, "pendingReview": 0},
            "messages": [],
        },
        {
            "id": "sess-003",
            "title": "失败用例归因分析",
            "group": "今天",
            "updatedAt": "09:46",
            "messageCount": 21,
            "status": "completed",
            "requirement": "支付核心回归",
            "referencedFilesCount": 4,
            "stats": {"tokens": "24.6K", "toolCalls": 8, "generatedCases": 0, "pendingReview": 0},
            "messages": [],
        },
        {
            "id": "sess-004",
            "title": "用户中心需求拆解",
            "group": "昨天",
            "updatedAt": "18:32",
            "messageCount": 16,
            "status": "completed",
            "requirement": "用户中心 2.0",
            "referencedFilesCount": 2,
            "stats": {"tokens": "15.8K", "toolCalls": 5, "generatedCases": 12, "pendingReview": 2},
            "messages": [],
        },
        {
            "id": "sess-005",
            "title": "回归报告摘要",
            "group": "昨天",
            "updatedAt": "16:05",
            "messageCount": 6,
            "status": "completed",
            "requirement": "v2.8.0 准入回归",
            "referencedFilesCount": 1,
            "stats": {"tokens": "6.4K", "toolCalls": 2, "generatedCases": 0, "pendingReview": 0},
            "messages": [],
        },
    ]

    chat._context_groups = [
        {
            "id": "sys",
            "label": "系统提示",
            "color": "var(--text-tertiary)",
            "icon": "bot",
            "action": "prompt",
            "items": [{"id": "sys", "name": "测试用例助手", "desc": "系统提示词 · 用例生成 · 默认", "tokens": 2.1, "locked": True}],
        },
        {
            "id": "project",
            "label": "项目上下文",
            "color": "var(--indigo)",
            "icon": "folder",
            "items": [{"id": "project", "name": "电商平台自动化测试 · 预发布 staging", "desc": "12 个模块 · 项目级配置与术语表", "tokens": 4.6, "locked": True}],
        },
        {
            "id": "files",
            "label": "引用文件",
            "color": "var(--accent)",
            "icon": "file-text",
            "items": [
                {"id": "file-req", "name": "支付链路重构需求说明.md", "desc": "需求文档 · v2.3 · 4,120 字", "tokens": 8.4, "icon": "file-text"},
                {"id": "file-spec", "name": "checkout-flow.spec.ts", "desc": "脚本与配置 · 12.4 KB", "tokens": 6.2, "icon": "file-code"},
                {"id": "file-data", "name": "payment-cases.xlsx", "desc": "测试数据 · 186 行", "tokens": 3.6, "icon": "braces"},
            ],
        },
        {
            "id": "memory",
            "label": "记忆召回",
            "color": "var(--purple)",
            "icon": "brain",
            "action": "manage",
            "items": [
                {"id": "mem-idem", "name": "支付网关幂等键约定", "desc": "记忆 · 项目记忆 · 相似度 0.96", "tokens": 0.8, "icon": "brain"},
                {"id": "mem-unit", "name": "退款金额单位（分）", "desc": "记忆 · 事实 · 相似度 0.93", "tokens": 0.4, "icon": "brain"},
            ],
        },
        {
            "id": "tools",
            "label": "工具结果",
            "color": "var(--cyan)",
            "icon": "terminal",
            "items": [
                {"id": "tool-index", "name": "testcase_index · top_k=12", "desc": "检索到 9 条相似用例 · 命中 0.93", "tokens": 7.1, "icon": "search"},
                {"id": "tool-doc", "name": "api/pay/refund 接口文档", "desc": "工具返回 · 已裁剪到字段摘要", "tokens": 5.7, "icon": "terminal"},
            ],
        },
        {
            "id": "history",
            "label": "对话历史",
            "color": "var(--warning)",
            "icon": "history",
            "compress": True,
            "items": [{"id": "history", "name": "历史消息 12 条", "desc": "原始对话 · 按时间顺序保留", "tokens": 62.4, "icon": "history"}],
        },
    ]
    chat._context_state = {
        item["id"]: True
        for g in chat._context_groups
        for item in g["items"]
    }
    chat._memories = [
        {"id": "m1", "type": "project", "text": "支付网关以 orderNo 作为幂等键，重复请求返回 409 DUPLICATE_PAYMENT。", "source": "会话「支付链路用例生成」", "time": "3 天前", "recalls": 12, "score": 0.96, "pinned": True},
        {"id": "m2", "type": "fact", "text": "退款金额单位为分，接口字段 refund_amount 为整数，前端展示需除以 100。", "source": "需求「退款流程优化」", "time": "昨天", "recalls": 6, "score": 0.93, "pinned": False},
        {"id": "m3", "type": "pref", "text": "生成用例默认按 P0 → P1 排序，并附「异常场景」说明段落。", "source": "用户偏好", "time": "上周", "recalls": 8, "score": 0.90, "pinned": False},
        {"id": "m4", "type": "fact", "text": "预发布环境的支付网关 Mock 默认关闭幂等开关（PAY_IDEMPOTENT=false），执行前需确认。", "source": "执行记录「支付核心回归」", "time": "2 天前", "recalls": 4, "score": 0.88, "pinned": False},
        {"id": "m5", "type": "project", "text": "支付核心回归套件包含 186 条用例，入口脚本是 checkout-flow.spec.ts。", "source": "测试套件", "time": "5 天前", "recalls": 3, "score": 0.85, "pinned": False},
        {"id": "m6", "type": "pref", "text": "接口脚本使用 Playwright + TypeScript，断言库固定为 expect。", "source": "用户偏好", "time": "2 周前", "recalls": 7, "score": 0.92, "pinned": False},
        {"id": "m7", "type": "fact", "text": "testcase_index 相似用例默认 topK=12，命中阈值 0.75。", "source": "知识库配置", "time": "1 周前", "recalls": 2, "score": 0.80, "pinned": False},
        {"id": "m8", "type": "project", "text": "staging 支付流水库密码已过期，查询请改用 mirror 只读库。", "source": "环境中心", "time": "4 天前", "recalls": 1, "score": 0.76, "pinned": False},
        {"id": "m9", "type": "fact", "text": "异步通知重试 3 次，间隔 30s / 2min / 10min，失败进入人工补偿。", "source": "需求「支付链路重构」", "time": "3 天前", "recalls": 5, "score": 0.91, "pinned": False},
    ]
    chat._prompts = [
        {
            "id": "p-case",
            "name": "测试用例助手",
            "type": "case",
            "desc": "基于需求与历史用例生成可执行用例，标注优先级与风险。",
            "content": "你是 WHartTest 的专业测试用例助手，服务当前项目「{{projectName}}」。\n\n工作方式：\n1. 先读取需求文档与关联用例，确认验收标准与异常分支；\n2. 按「正常流 → 异常流 → 边界值」拆解场景，覆盖幂等、超时、回滚与补偿；\n3. 每条用例给出优先级（P0–P2）、前置条件、步骤、预期结果与所属模块；\n4. 接口字段必须来自接口文档或代码，缺失时标注「待确认」，不要编造。",
            "isDefault": True,
            "enabled": True,
            "updated": "今天 14:20",
            "tokens": 2.1,
        },
        {
            "id": "p-review",
            "name": "接口评审专家",
            "type": "review",
            "desc": "按入参、状态码、幂等、一致性与安全五个维度评审接口用例。",
            "content": "你是 WHartTest 的接口用例评审专家，负责审查 {{requirement}} 相关的接口用例。\n\n评审维度：\n1. 入参校验：必填、类型、长度、枚举、越权；\n2. 状态码与业务码：200/201/400/409/500 的触发条件；\n3. 幂等与并发：重复提交、超时重试、分布式锁；\n4. 数据一致性：主表、流水与对账的写入和回滚；\n5. 安全：鉴权、越权、注入与敏感字段脱敏。",
            "isDefault": False,
            "enabled": True,
            "updated": "昨天 18:05",
            "tokens": 1.8,
        },
        {
            "id": "p-defect",
            "name": "缺陷归因分析师",
            "type": "defect",
            "desc": "结合执行日志、接口响应与最近变更，输出可验证的根因链路。",
            "content": "你是 WHartTest 的缺陷归因分析师，基于执行日志、接口响应与最近变更分析失败原因。\n\n分析步骤：\n1. 定位失败用例与首个失败断言，区分环境、数据、脚本与产品缺陷；\n2. 对照最近 7 天的提交与配置变更，给出最可能的变更点；\n3. 输出「现象 → 证据 → 根因 → 影响面 → 建议动作」。",
            "isDefault": False,
            "enabled": True,
            "updated": "3 天前",
            "tokens": 1.7,
        },
        {
            "id": "p-security",
            "name": "安全测试规划者",
            "type": "security",
            "desc": "面向授权范围制定安全测试计划，写操作默认走工具审批。",
            "content": "你是 WHartTest 的安全测试规划者，为 {{projectName}} 的 {{environment}} 环境制定安全测试计划。\n\n约束：\n- 只做授权范围内的测试，默认禁止破坏性 payload 与批量写入；\n- 先资产测绘与流量梳理，再按 OWASP Top 10 排优先级；\n- 涉及写操作、提权或数据导出的验证必须提交工具审批。",
            "isDefault": False,
            "enabled": True,
            "updated": "上周",
            "tokens": 2.4,
        },
    ]
    chat._active_prompt_id = "p-case"
    chat._prompt_seq = 5
    chat._mem_seq = 10
    chat._session_seq = 6


def seed_ai_gateway(ai_gateway: Any) -> None:
    """Populate demo external MCP servers for legacy gateway integration tests."""
    ai_gateway._external_mcp.update(
        {
            "filesystem": {
                "id": "filesystem",
                "name": "filesystem",
                "category": "文件",
                "command": "npx @modelcontextprotocol/server-filesystem ~/workspace",
                "transport": "stdio",
                "toolsCount": 8,
                "todayCalls": 42,
                "status": "已连接",
                "enabled": True,
            },
            "playwright": {
                "id": "playwright",
                "name": "playwright",
                "category": "浏览器",
                "command": "npx @playwright/mcp --headless --browser chromium",
                "transport": "stdio",
                "toolsCount": 10,
                "todayCalls": 96,
                "status": "已连接",
                "enabled": True,
            },
            "gitlab": {
                "id": "gitlab",
                "name": "gitlab",
                "category": "代码与流水线",
                "command": "https://mcp.example.com/gitlab/sse",
                "transport": "SSE",
                "toolsCount": 6,
                "todayCalls": 48,
                "status": "已连接",
                "enabled": True,
            },
            "fetch": {
                "id": "fetch",
                "name": "fetch",
                "category": "网页抓取",
                "command": "https://mcp.example.com/fetch/sse",
                "transport": "SSE",
                "toolsCount": 4,
                "todayCalls": 0,
                "status": "连接失败",
                "enabled": False,
            },
        }
    )


def apply_demo_seeds(container: CoreServicesContainer) -> None:
    """Apply all prototype-era demo seeds to a clean CoreServicesContainer (tests only)."""
    seed_identity(container.identity)
    seed_governance(container.approvals)
    seed_chat(container.chat)
    seed_ai_gateway(container.ai_gateway)
