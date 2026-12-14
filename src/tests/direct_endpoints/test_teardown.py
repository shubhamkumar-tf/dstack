"""Unit tests for Direct-Origin teardown_endpoint_infra tunnel + soft-log behavior."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.server.services.direct_endpoints.errors import DirectHostAgentError


@pytest.mark.asyncio
async def test_teardown_unreachable_agent_warns_without_raising():
    from dstack._internal.server.services.direct_endpoints import activation as mod

    agent = AsyncMock()
    agent.remove_http_route = AsyncMock(
        side_effect=DirectHostAgentError("Host agent unreachable: All connection attempts failed")
    )
    dns = AsyncMock()
    dns.delete_record = AsyncMock()

    with patch.object(mod.logger, "warning") as warn, patch.object(
        mod.logger, "exception"
    ) as exc_log:
        await mod.teardown_endpoint_infra(
            hostname="ep-test.winsli.com",
            origin_record_id="cf-1",
            generation=1,
            route_revision=2,
            agent_client=agent,
            dns_client=dns,
        )

    agent.remove_http_route.assert_awaited_once()
    dns.delete_record.assert_awaited_once_with("cf-1")
    warn.assert_called()
    assert warn.call_args[0][1] == "ep-test.winsli.com"
    exc_log.assert_not_called()


@pytest.mark.asyncio
async def test_teardown_resolves_agent_via_machine_id():
    from dstack._internal.server.services.direct_endpoints import activation as mod

    agent = AsyncMock()
    agent.remove_http_route = AsyncMock(return_value={"ok": True})
    dns = AsyncMock()

    session = AsyncMock()
    session_ctx = MagicMock()
    session_ctx.__aenter__ = AsyncMock(return_value=session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    with patch(
        "dstack._internal.server.db.get_session_ctx", return_value=session_ctx
    ), patch(
        "dstack._internal.server.services.direct_endpoints.machines.resolve_agent_client_for_machine",
        AsyncMock(return_value=(agent, "http://127.0.0.1:19001")),
    ) as resolve:
        await mod.teardown_endpoint_infra(
            hostname="ep-b.winsli.com",
            origin_record_id=None,
            generation=3,
            route_revision=1,
            machine_id="m-abc",
            dns_client=dns,
        )

    resolve.assert_awaited_once()
    assert resolve.await_args.args[1] == "m-abc"
    agent.remove_http_route.assert_awaited_once_with(
        hostname="ep-b.winsli.com",
        generation=3,
        route_revision=1,
    )
    dns.delete_record.assert_not_called()


@pytest.mark.asyncio
async def test_teardown_unexpected_error_still_logs_exception():
    from dstack._internal.server.services.direct_endpoints import activation as mod

    agent = AsyncMock()
    agent.remove_http_route = AsyncMock(side_effect=RuntimeError("boom"))
    dns = AsyncMock()

    with patch.object(mod.logger, "exception") as exc_log, patch.object(
        mod.logger, "warning"
    ) as warn:
        await mod.teardown_endpoint_infra(
            hostname="ep-c.winsli.com",
            origin_record_id=None,
            generation=1,
            route_revision=0,
            agent_client=agent,
            dns_client=dns,
        )

    exc_log.assert_called()
    warn.assert_not_called()
