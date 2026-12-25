from __future__ import annotations

from wharttest_plugin_sdk import AiJobContext, AiLimits, HostContext


def test_host_context_parses_all_known_channels() -> None:
    payload = {
        "_host": {
            "tenantId": " t-1 ",
            "projectId": "p-1",
            "userId": "u-1",
            "userDisplayName": "Tester",
            "aiLimits": {
                "contextWindowTokens": 128_000,
                "maxPromptChars": 50_000,
                "maxSystemChars": 8_000,
                "maxOutputTokens": 4_096,
                "concurrency": 12,
            },
            "aiJob": {"jobId": "job-1", "batchIndex": 2, "driverId": "drv-1"},
            "outboundTargets": ["api.example.com", " 10.0.0.0/8 ", "api.example.com", "", 123],
            "environment": {
                "id": "env-1",
                "name": "Staging",
                "baseUrl": "https://staging.example.com",
                "variables": [{"key": "token", "value": "x"}],
            },
            "executionNodes": [
                {"nodeId": "n-1", "name": "node-a", "status": "online"},
                {"nodeId": "n-2", "name": "node-b", "status": "offline"},
            ],
            "executionNode": {"nodeId": "n-1", "name": "node-a", "status": "online"},
            "callerPluginId": "com.wharttest.requirements",
            "interopExport": "requirements.list@1",
        }
    }
    host = HostContext.from_payload(payload)

    assert host.tenant_id == "t-1"
    assert host.project_id == "p-1"
    assert host.user_id == "u-1"
    assert host.user_display_name == "Tester"
    assert host.has_host is True
    assert host.actor_name == "Tester"
    assert host.ai_limits == AiLimits(
        context_window_tokens=128_000,
        max_prompt_chars=50_000,
        max_system_chars=8_000,
        max_output_tokens=4_096,
        concurrency=12,
    )
    assert host.ai_job == AiJobContext(job_id="job-1", batch_index=2, driver_id="drv-1")
    assert host.ai_job_invalid is False
    assert host.outbound_targets == ("api.example.com", "10.0.0.0/8")
    allowlist = host.outbound_allowlist
    assert "api.example.com" in allowlist.hostnames
    assert [str(net) for net in allowlist.networks] == ["10.0.0.0/8"]
    assert host.environment is not None and host.environment["id"] == "env-1"
    assert [node["nodeId"] for node in host.execution_nodes] == ["n-1", "n-2"]
    assert host.execution_node is not None and host.execution_node["nodeId"] == "n-1"
    assert host.caller_plugin_id == "com.wharttest.requirements"
    assert host.interop_export == "requirements.list@1"
    assert host.raw["tenantId"] == " t-1 "


def test_host_context_defaults_and_malformed_optional_fields_fail_closed() -> None:
    empty = HostContext.from_payload({})
    assert empty.tenant_id == "t-1"
    assert empty.project_id == ""
    assert empty.user_id == ""
    assert empty.has_host is False
    assert empty.actor_name == ""
    assert empty.outbound_targets == ()
    assert empty.outbound_allowlist.empty()
    assert empty.ai_limits is None
    assert empty.ai_job is None
    assert empty.ai_job_invalid is False
    assert empty.environment is None
    assert empty.execution_nodes == ()
    assert empty.execution_node is None
    assert empty.caller_plugin_id is None
    assert empty.interop_export is None

    fallback = HostContext.from_payload({"projectId": "p-from-body"}, default_tenant="t-9")
    assert fallback.tenant_id == "t-9"
    assert fallback.project_id == "p-from-body"
    assert fallback.has_host is False

    # An empty ``_host`` object carries no authoritative context: treated like an absent one.
    assert HostContext.from_payload({"_host": {}}).has_host is False
    assert HostContext.from_payload({"_host": {"projectId": "p-1"}}).has_host is True

    host = HostContext.from_payload(
        {
            "_host": {
                "projectId": "p-2",
                "aiLimits": {
                    "contextWindowTokens": True,
                    "maxPromptChars": 0,
                    "maxSystemChars": -5,
                    "maxOutputTokens": "4096",
                    "concurrency": 5000,
                },
                "aiJob": {"jobId": "", "batchIndex": 0},
                "outboundTargets": "api.example.com",
                "environment": "not-a-dict",
                "executionNodes": {"nodeId": "n"},
                "executionNode": [],
            }
        }
    )
    assert host.project_id == "p-2"
    assert host.ai_limits is not None
    assert host.ai_limits.context_window_tokens is None
    assert host.ai_limits.max_prompt_chars is None
    assert host.ai_limits.max_system_chars is None
    assert host.ai_limits.max_output_tokens == 4096
    assert host.ai_limits.concurrency == 1024
    assert host.ai_job is None
    assert host.ai_job_invalid is True
    assert host.outbound_targets == ()
    assert host.outbound_allowlist.empty()
    assert host.environment is None
    assert host.execution_nodes == ()
    assert host.execution_node is None

    missing_index = HostContext.from_payload({"_host": {"aiJob": {"jobId": "j"}}})
    assert missing_index.ai_job is None and missing_index.ai_job_invalid is True
    negative_index = HostContext.from_payload({"_host": {"aiJob": {"jobId": "j", "batchIndex": -1}}})
    assert negative_index.ai_job is None and negative_index.ai_job_invalid is True
    bool_index = HostContext.from_payload({"_host": {"aiJob": {"jobId": "j", "batchIndex": True}}})
    assert bool_index.ai_job is None and bool_index.ai_job_invalid is True
    scalar_job = HostContext.from_payload({"_host": {"aiJob": "not-a-dict"}})
    assert scalar_job.ai_job is None and scalar_job.ai_job_invalid is True
    # An explicit null / absent aiJob is "outside a job", not a malformed one.
    assert HostContext.from_payload({"_host": {"aiJob": None}}).ai_job_invalid is False
    assert HostContext.from_payload({"_host": {"projectId": "p"}}).ai_job_invalid is False

    assert HostContext.from_payload(None).tenant_id == "t-1"


def test_ai_limits_helpers() -> None:
    assert AiLimits.from_raw("not-a-dict") is None
    limits = AiLimits(concurrency=None)
    assert limits.concurrency_or() == 8
    assert limits.concurrency_or(4) == 4
    assert AiLimits(concurrency=0).concurrency_or() == 1
    assert AiLimits(concurrency=99999).concurrency_or() == 1024
    assert AiJobContext.from_raw({"jobId": "j", "batchIndex": 0}) == AiJobContext("j", 0, "")
