"""WHTEST-761: a newer tunnel for the same node credential must take over cleanly.

Starting a second local instance with the same saved credential used to ping-pong:
the gateway closed the superseded WebSocket with code 1000, both instances treated
that as a transient drop and kept reconnecting forever. The replacement close must
use private code 4409 so the old instance stops reconnecting, and the old handler's
detach must not drop the replacement session.
"""

from __future__ import annotations

import asyncio

import pytest
from wharttest_contracts import ServiceError
from wharttest_services.node_gateway import NodeGatewayService


class _RecordingWebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.close_code: int | None = None

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        _ = reason
        self.close_code = code


@pytest.mark.asyncio
async def test_attach_replaces_old_session_with_4409_and_detach_is_scoped() -> None:
    gw = NodeGatewayService()
    try:
        minted = gw.mint_registration_token(label="takeover-761")
        reg = await gw.register_node_async(
            registration_token=minted["registrationToken"], name="takeover-761"
        )
        cred = await gw.verify_node_token_async(reg["nodeToken"])
        hello = {
            "name": "takeover-761",
            "osName": "posix",
            "workdir": "/srv/w",
            "allowedRoots": ["/srv/w"],
        }

        ws_old, ws_new = _RecordingWebSocket(), _RecordingWebSocket()
        old_session = await gw.attach_node(credential=cred, websocket=ws_old, hello=hello)

        # An in-flight RPC on the old tunnel must fail cleanly when it is superseded.
        pending: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        old_session._pending["rpc-old"] = pending

        new_session = await gw.attach_node(credential=cred, websocket=ws_new, hello=hello)

        # 4409 (not 1000) tells the superseded instance to stop reconnecting.
        assert ws_old.close_code == 4409
        assert ws_new.close_code is None
        assert old_session.status == "offline"
        assert gw.get_node(reg["nodeId"]) is new_session
        with pytest.raises(ServiceError) as pending_err:
            await pending
        assert pending_err.value.code == "node_disconnected"

        # The old handler's cleanup must not drop the replacement session.
        await gw.detach_node(reg["nodeId"], websocket=ws_old)
        assert gw.get_node(reg["nodeId"]) is new_session

        # Detaching the live socket still works normally.
        await gw.detach_node(reg["nodeId"], websocket=ws_new)
        assert gw.get_node(reg["nodeId"]) is None
    finally:
        await gw.close_all()


@pytest.mark.asyncio
async def test_disconnect_and_revoke_keep_default_close_code() -> None:
    """Only the takeover path uses 4409; ordinary disconnect/revoke stay unchanged."""
    gw = NodeGatewayService()
    try:
        minted = gw.mint_registration_token(label="plain-761")
        reg = await gw.register_node_async(
            registration_token=minted["registrationToken"], name="plain-761"
        )
        cred = await gw.verify_node_token_async(reg["nodeToken"])
        hello = {"name": "plain-761", "osName": "posix", "allowedRoots": ["/srv/w"]}

        ws = _RecordingWebSocket()
        await gw.attach_node(credential=cred, websocket=ws, hello=hello)
        await gw.revoke_node_async(reg["nodeId"], tenant_id=cred.tenant_id)
        assert ws.close_code == 1000
        assert gw.get_node(reg["nodeId"]) is None
    finally:
        await gw.close_all()
