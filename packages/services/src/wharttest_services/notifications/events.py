"""操作事件：把一次成功的写操作归一成通知服务内部的事件对象。

``ForcedAuditMiddleware`` 在写请求成功后调用 ``build_operation_events``：
先查路由绑定得到事件键，再从路径参数 / 请求体里取出对象与少量事实字段，并按事件目录声明的
当事人（``subject``）从路径参数、请求前后名单或身份服务解析出 ``subject_ids``。
所有进入事件的自由文本都经过操作日志同一套清洗（控制字符、凭据形态、URL 凭据），
请求体里的其余内容（尤其是密码、令牌）根本不会被读取。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from ..oplogs import _text_field
from .catalog import (
    _TARGET_BODY_ID,
    RESOLVABLE_TARGETS,
    TARGET_NAME_FIELDS,
    EventSpec,
    event_spec,
    match_route,
)
from .subjects import member_diff, member_role_diff

# 单个事实字段的最大长度：正文只需要「是哪一个」，不需要完整取值。
_MAX_FACT = 120
# 正文里最多带出的事实条数，防止宽请求体把通知撑成一篇文档。
_MAX_FACTS = 6
_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
_DECISION_WORDS: dict[str, tuple[str, str]] = {
    "approved": ("通过", "approved"),
    "rejected": ("驳回", "rejected"),
}


@dataclass(frozen=True)
class OperationEvent:
    """通知服务内部的事件：语言无关的键 + 少量已清洗的事实，渲染时才套用平台语言。"""

    key: str
    tenant_id: str
    actor_id: str = ""
    actor_name: str = ""
    target_id: str = ""
    target_name: str = ""
    facts: dict[str, str] = field(default_factory=dict)
    trace_id: str = ""
    # 匿名事件（登录失败 / 账号锁定）来自未认证流量：没有可信的操作人与对象，去重按来源 IP 归并。
    anonymous: bool = False
    # 业务事件（NOTIFICATIONS.md §11 / §12）：项目范围、上报的插件、实例级跳转路径、幂等键。
    project_id: str = ""
    plugin_id: str = ""
    """实例级站内路径（如 /app/projects/p1/p/api-testing?runId=run-1）；空则用事件目录里的 link。"""
    link: str = ""
    """幂等键：同一 (租户, 事件键, instance_key) 在窗口内只分发一次。"""
    instance_key: str = ""
    # 默认受众解析出的当事人（user_id）。``subject="actor"`` 的事件留空，分发时取发起人。
    subject_ids: tuple[str, ...] = ()


def _fact_text(value: Any) -> str:
    """标量 → 单行短文本；列表 / 字典 / 空值不进入事实。"""
    if (
        value is None
        or isinstance(value, (dict, list, tuple, set))
        or value is True
        or value is False
    ):
        return ""
    return _text_field(value, _MAX_FACT).strip()


def _first_text(source: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        text = _fact_text(source.get(key))
        if text:
            return text
    return ""


def _target_id(
    spec_target: str, template: str, params: dict[str, Any], body: dict[str, Any]
) -> str:
    if spec_target == "member":
        return _fact_text(params.get("member_name"))
    for name in _PLACEHOLDER_RE.findall(template):
        value = _fact_text(params.get(name))
        if value:
            return value
    return _fact_text(body.get(_TARGET_BODY_ID.get(spec_target, "id")))


def _fact_value(
    key: str, body: dict[str, Any], params: dict[str, Any], observation: dict[str, Any]
) -> str:
    if key == "decision":
        # 对话工具审批的结论取值不固定（allow / approve / approved …），归一成 approved / rejected。
        word = str(body.get("decision") or body.get("verdict") or "").strip().lower()
        return "rejected" if word in ("rejected", "reject", "deny") else "approved" if word else ""
    if key == "count":
        items = body.get("pluginIds")
        return str(len(items)) if isinstance(items, list) else ""
    if key == "ip":
        return _fact_text(observation.get("ip"))
    for source in (body, params):
        if key in source:
            return _fact_text(source.get(key))
    return ""


SubjectResolver = Callable[[EventSpec, dict[str, Any]], tuple[str, ...]]


def _members_roster(observation: dict[str, Any], field_name: str, project_id: str) -> dict[str, Any]:
    """请求前 / 后的成员名单：``observation[field_name]`` 是 ``{project_id: {成员名: user_id}}``。

    键可能整个缺失（宿主没取到名单），按空名单处理，绝不抛错。
    """
    raw = observation.get(field_name)
    raw = raw if isinstance(raw, dict) else {}
    roster = raw.get(project_id)
    return roster if isinstance(roster, dict) else {}


def _members_project_id(observation: dict[str, Any]) -> str:
    """路径参数里的项目 id（主事件不是项目范围事件时，名单与合成事件仍按它取）。"""
    params = observation.get("params")
    return _fact_text(params.get("project_id")) if isinstance(params, dict) else ""


def _owner_name(observation: dict[str, Any], field_name: str, project_id: str) -> str:
    """请求前 / 后的项目负责人：``observation[field_name]`` 是 ``{project_id: 负责人名}``。"""
    raw = observation.get(field_name)
    raw = raw if isinstance(raw, dict) else {}
    return _fact_text(raw.get(project_id))


def _member_roles(observation: dict[str, Any], field_name: str, project_id: str) -> dict[str, str]:
    """请求前 / 后的成员角色：``observation[field_name]`` 是 ``{project_id: {成员名: 角色}}``。"""
    raw = observation.get(field_name)
    raw = raw if isinstance(raw, dict) else {}
    roles = raw.get(project_id)
    return roles if isinstance(roles, dict) else {}


def _created_project_id(observation: dict[str, Any]) -> str:
    """新建项目的 id：创建请求没有路径参数，由宿主从成功响应里取出后放进 observation。"""
    return _fact_text(observation.get("created_project_id"))


def _resolve_subject_ids(
    spec: EventSpec,
    observation: dict[str, Any],
    params: dict[str, Any],
    target_id: str,
    project_id: str,
    subject_resolver: SubjectResolver | None,
) -> tuple[str, ...]:
    """按事件目录声明的当事人求 ``subject_ids``；解析不到就留空，绝不抛错。"""
    if spec.subject not in ("target_user", "project_members"):
        # actor：分发时取发起人，不在这里解析；none：没有默认受众。
        return ()
    if spec.subject == "target_user":
        if spec.target == "user":
            # /users/{user_id}、reset-password：当事人就是路径里的那个账号。
            return (target_id,) if target_id else ()
        member_name = _fact_text(params.get("member_name"))
        if member_name:
            # 移除成员 / 换负责人：请求执行前的名单里那一行才是当事人，事后已经查不到。
            uid = _fact_text(_members_roster(observation, "members_before", project_id).get(member_name))
            return (uid,) if uid else ()
    else:
        # 归档 / 恢复 / 删除：请求执行前的全部成员（遗留的无 user_id 行发不了，跳过）。
        roster = _members_roster(observation, "members_before", project_id)
        return tuple(uid for _, uid in sorted(roster.items()) if uid)
    # 其余（project.member_added 的请求体）要请求后查身份服务。
    if subject_resolver is None:
        return ()
    try:
        return subject_resolver(spec, observation)
    except Exception:  # noqa: BLE001 - 当事人解析失败只少发这一条默认流转，不能砸掉请求收尾
        return ()


def _replacement_member_events(
    key: str,
    body: dict[str, Any],
    observation: dict[str, Any],
    project_id: str,
    main: OperationEvent,
) -> list[OperationEvent]:
    """整份写入成员时按请求前后的事实合成的当事人事件（主事件本身没有当事人）。

    - 新建项目（请求体内联成员）：项目此前不存在，请求后的整份名单都是「被加入项目」；
    - 整份替换成员：按前后名单差集合成「被移除 / 被加入项目」，角色变了的成员再各补一条
      「项目角色已变更」（WHTEST-1107：成员信息改了也要通知本人）；
    - 负责人换了再补一条「成为项目负责人」（请求体里的 owner 标记不作为事实：服务端归一化后可能把
      第一个成员默认为负责人，请求后读到的负责人才是准的）。
    """
    if key not in ("project.members_updated", "project.updated", "project.created"):
        return []
    if key in ("project.updated", "project.created") and not isinstance(body.get("members"), list):
        return []
    members_after = observation.get("members_after")
    if not isinstance(members_after, dict):
        return []
    # project.updated / members_updated 自身不是项目范围事件（主事件 project_id 为空，与现状一致），
    # 但合成的 member_added / removed 是已声明的项目范围事件，必须带上真实项目 id。
    # 新建项目没有路径参数，项目 id 来自成功响应（宿主取好放进 observation）。
    path_project_id = project_id or _members_project_id(observation) or _created_project_id(observation)
    if not path_project_id:
        return []
    before = _members_roster(observation, "members_before", path_project_id)
    after = members_after.get(path_project_id)
    after = after if isinstance(after, dict) else {}
    removed, added = member_diff(before, after)
    events: list[OperationEvent] = []
    for name, uid in removed:
        events.append(
            replace(
                main,
                key="project.member_removed",
                target_id=name,
                target_name=name,
                project_id=path_project_id,
                subject_ids=(uid,),
            )
        )
    for name, uid in added:
        events.append(
            replace(
                main,
                key="project.member_added",
                target_id=name,
                target_name=name,
                project_id=path_project_id,
                subject_ids=(uid,),
            )
        )
    if key != "project.created":
        owner_before = _owner_name(observation, "owners_before", path_project_id)
        owner_after = _owner_name(observation, "owners_after", path_project_id)
        if owner_after and owner_after != owner_before:
            uid = _fact_text(after.get(owner_after))
            events.append(
                replace(
                    main,
                    key="project.owner_changed",
                    target_id=owner_after,
                    target_name=owner_after,
                    project_id=path_project_id,
                    subject_ids=(uid,) if uid else (),
                )
            )
        roles_before = _member_roles(observation, "member_roles_before", path_project_id)
        roles_after = _member_roles(observation, "member_roles_after", path_project_id)
        for name, role in member_role_diff(roles_before, roles_after):
            uid = _fact_text(after.get(name)) or _fact_text(before.get(name))
            facts = dict(main.facts)
            if role:
                facts["role"] = role
            events.append(
                replace(
                    main,
                    key="project.member_role_changed",
                    target_id=name,
                    target_name=name,
                    facts=facts,
                    project_id=path_project_id,
                    subject_ids=(uid,) if uid else (),
                )
            )
    return events


def build_operation_events(
    observation: dict[str, Any],
    *,
    resolve_name: Callable[[str, str], str] | None = None,
    subject_resolver: SubjectResolver | None = None,
) -> list[OperationEvent]:
    """由一次写操作的观测值构造事件列表；路由没有登记事件时返回空列表。

    ``observation``：method / template / path / params / body / tenant_id / actor_id / actor_name /
    trace_id / ip / prior_names / members_before / members_after。``resolve_name(kind, object_id)``
    用于把用户 / 角色 / 组织 / 项目的 ID 解析成名称（必须在事件循环线程上调用，避免与写操作并发读
    服务内部字典）。``prior_names`` 是请求执行前取到的「对象 ID → 名称」：删除执行完对象已经不存在，
    事后解析不到，只能用请求前的名称。
    ``subject_resolver(spec, observation)`` 在请求结束后按身份服务解析剩余当事人（``project.member_added``
    的请求体），返回 user_id 元组；没传解析器就留空。
    ``members_before`` / ``members_after`` 的形状是 ``{project_id: {成员名: user_id}}``，键可能整个
    缺失——按空名单处理；``owners_before`` / ``owners_after`` 是 ``{project_id: 负责人名}``，
    ``created_project_id`` 是新建项目成功后从响应里取到的项目 id。
    """
    body = observation.get("body")
    body = body if isinstance(body, dict) else {}
    params = observation.get("params")
    params = params if isinstance(params, dict) else {}
    prior_names = observation.get("prior_names")
    prior_names = prior_names if isinstance(prior_names, dict) else {}
    template = str(observation.get("template") or observation.get("path") or "")
    key = match_route(str(observation.get("method") or ""), template, body)
    spec = event_spec(key) if key else None
    if spec is None:
        return []
    kind = spec.target
    target_id = _target_id(kind, template, params, body) if kind else ""
    target_name = _first_text(body, TARGET_NAME_FIELDS.get(kind, ())) if kind else ""
    if not target_name and kind in RESOLVABLE_TARGETS and target_id:
        # 先用请求执行前取到的名称（删除后对象已不存在），再尝试按当前状态解析。
        target_name = _fact_text(prior_names.get(target_id))
        if not target_name and resolve_name is not None:
            try:
                target_name = _text_field(resolve_name(kind, target_id), _MAX_FACT).strip()
            except Exception:  # noqa: BLE001 - 名称解析只是锦上添花，失败就只显示 ID
                target_name = ""
    facts: dict[str, str] = {}
    for fact_key in spec.facts:
        value = _fact_value(fact_key, body, params, observation)
        if value and len(facts) < _MAX_FACTS:
            facts[fact_key] = value
    # 项目范围事件补路径参数里的项目 id：项目已删除时它只剩这个（target_id 同值，来自同一路径）。
    project_id = _fact_text(params.get("project_id")) if spec.scope == "project" else ""
    main = OperationEvent(
        key=key,
        tenant_id=str(observation.get("tenant_id") or "t-1"),
        actor_id=str(observation.get("actor_id") or ""),
        actor_name=_text_field(observation.get("actor_name") or "", 100).strip(),
        target_id=target_id,
        target_name=target_name,
        facts=facts,
        trace_id=_text_field(observation.get("trace_id") or "", 120).strip(),
        project_id=project_id,
        subject_ids=_resolve_subject_ids(
            spec, observation, params, target_id, project_id, subject_resolver
        ),
    )
    return [main, *_replacement_member_events(key, body, observation, project_id, main)]


def build_operation_event(
    observation: dict[str, Any],
    *,
    resolve_name: Callable[[str, str], str] | None = None,
    subject_resolver: SubjectResolver | None = None,
) -> OperationEvent | None:
    """兼容入口：只取 ``build_operation_events`` 结果里的主事件（整份替换的合成事件不带）。"""
    events = build_operation_events(
        observation, resolve_name=resolve_name, subject_resolver=subject_resolver
    )
    return events[0] if events else None


def decision_label(value: str, language: str) -> str:
    words = _DECISION_WORDS.get(value)
    if words is None:
        return value
    return words[1] if language == "en" else words[0]
