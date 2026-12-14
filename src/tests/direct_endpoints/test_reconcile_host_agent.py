"""Resolve / activate / reconcile behavior when host-agent tunnel is down."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.core.errors import SSHProvisioningError
from dstack._internal.core.models.direct_endpoints import DirectEndpointState
from dstack._internal.server.models import DecryptedString
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectHostAgentError,
    DirectOriginError,
)
from dstack._internal.utils.common import get_current_datetime


def _capable_machine(**kwargs):
    m = MagicMock()
    m.machine_id = kwargs.get("machine_id", "m-abc")
    m.public_ipv4 = kwargs.get("ip", "1.2.3.4")
    m.ssh_user = "root"
    m.ssh_port = 22
    m.ssh_private_key_encrypted = DecryptedString(
        plaintext="-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----"
    )
    m.direct_origin_capable = True
    m.agent_local_port = kwargs.get("agent_local_port", 19001)
    m.agent_base_url = kwargs.get("agent_base_url", "http://127.0.0.1:19001")
    m.agent_token_encrypted = None
    m.control_tunnel_status = kwargs.get("control_tunnel_status", "up")
    m.updated_at = get_current_datetime()
    return m


def _binding_ep(**kwargs):
    ep = MagicMock()
    ep.id = kwargs.get("id", uuid.uuid4())
    ep.project_id = kwargs.get("project_id", uuid.uuid4())
    ep.state = kwargs.get("state", DirectEndpointState.BINDING.value)
    ep.hostname = "ep-test.winsli.com"
    ep.private_http_target = "10.0.0.2:8080"
    ep.origin_ip = "203.0.113.10"
    ep.readiness_path = "/healthz"
    ep.generation = 1
    ep.route_revision = 1
    ep.machine_id = kwargs.get("machine_id", "m-abc")
    ep.last_error = None
    ep.updated_at = get_current_datetime()
    return ep


@pytest.mark.asyncio
async def test_resolve_tunnel_success_returns_client():
    from dstack._internal.server.services.direct_endpoints import machines as machines_mod

    session = AsyncMock()
    machine = _capable_machine(agent_base_url="http://127.0.0.1:19001")
    session.get = AsyncMock(return_value=machine)

    tunnel_mgr = MagicMock()
    tunnel_mgr.ensure_tunnel.return_value = (19111, "http://127.0.0.1:19111")

    with patch.object(machines_mod, "get_control_tunnel_manager", return_value=tunnel_mgr), patch.object(
        machines_mod, "_get_pem", return_value="KEY"
    ):
        client, url = await machines_mod.resolve_agent_client_for_machine(session, "m-abc")

    assert url == "http://127.0.0.1:19111"
    assert client is not None
    assert client.base_url.rstrip("/") == "http://127.0.0.1:19111"
    assert machine.control_tunnel_status == "up"
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_resolve_tunnel_failure_returns_none_not_stale_url():
    from dstack._internal.server.services.direct_endpoints import machines as machines_mod

    session = AsyncMock()
    machine = _capable_machine(agent_base_url="http://127.0.0.1:19001")
    session.get = AsyncMock(return_value=machine)

    tunnel_mgr = MagicMock()
    tunnel_mgr.ensure_tunnel.side_effect = SSHProvisioningError("tunnel dead")

    with patch.object(machines_mod, "get_control_tunnel_manager", return_value=tunnel_mgr), patch.object(
        machines_mod, "_get_pem", return_value="KEY"
    ):
        client, url = await machines_mod.resolve_agent_client_for_machine(session, "m-abc")

    assert client is None
    assert url is None
    assert machine.control_tunnel_status == "error"
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_activate_host_agent_unreachable_sets_recovering():
    from dstack._internal.server.services.direct_endpoints.activation import (
        activate_bound_endpoint,
    )

    session = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    ep = _binding_ep(project_id=project.id)

    result = MagicMock()
    result.scalar_one_or_none.return_value = ep
    session.execute = AsyncMock(return_value=result)
    session.commit = AsyncMock()

    class DeadAgent:
        async def upsert_http_route(self, **kwargs):
            raise DirectHostAgentError("Host agent unreachable: connection refused")

    with patch(
        "dstack._internal.server.services.direct_endpoints.activation.metrics"
    ), pytest.raises(DirectHostAgentError):
        await activate_bound_endpoint(
            session,
            project,
            ep.id,
            agent_client=DeadAgent(),
        )

    assert ep.state == DirectEndpointState.RECOVERING.value
    assert ep.last_error is not None and "host route failed" in ep.last_error
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_activate_resolve_none_with_machine_id_no_blind_fallback():
    from dstack._internal.server.services.direct_endpoints.activation import (
        activate_bound_endpoint,
    )

    session = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    ep = _binding_ep(project_id=project.id, machine_id="m-abc")

    result = MagicMock()
    result.scalar_one_or_none.return_value = ep
    session.execute = AsyncMock(return_value=result)

    with patch(
        "dstack._internal.server.services.direct_endpoints.machines.resolve_agent_client_for_machine",
        AsyncMock(return_value=(None, None)),
    ), patch(
        "dstack._internal.server.services.direct_endpoints.activation.HostAgentClient"
    ) as host_client_cls, patch(
        "dstack._internal.server.services.direct_endpoints.activation.settings"
    ) as settings_mock:
        settings_mock.DIRECT_ORIGIN_HOST_AGENT_BASE_URL = "http://127.0.0.1:7420"
        with pytest.raises(DirectOriginError, match="host-agent unavailable"):
            await activate_bound_endpoint(session, project, ep.id)

    host_client_cls.assert_not_called()
    assert ep.state == DirectEndpointState.BINDING.value  # never marked ERROR


@pytest.mark.asyncio
async def test_activate_success_still_reaches_active():
    from dstack._internal.server.services.direct_endpoints.activation import (
        activate_bound_endpoint,
    )

    session = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    ep = _binding_ep(project_id=project.id)

    result = MagicMock()
    result.scalar_one_or_none.return_value = ep
    session.execute = AsyncMock(return_value=result)

    route = MagicMock()
    route.generation = 1
    route.route_revision = 1
    dns_row = None

    async def get_side(model, key):
        name = getattr(model, "__name__", str(model))
        if "HostRoute" in name:
            return route
        if "Dns" in name:
            return dns_row
        return None

    session.get = AsyncMock(side_effect=get_side)
    session.flush = AsyncMock()
    session.add = MagicMock()

    class FakeAgent:
        async def upsert_http_route(self, **kwargs):
            return {
                "ok": True,
                "generation": kwargs["generation"],
                "route_revision": kwargs["route_revision"],
                "agent_boot_id": "boot-1",
            }

    class FakeDns:
        async def upsert_a_record(self, **kwargs):
            return "cf-rec-1"

    with patch(
        "dstack._internal.server.services.direct_endpoints.activation.check_public_https",
        new=AsyncMock(return_value=(True, 200, None)),
    ), patch(
        "dstack._internal.server.services.direct_endpoints.activation.record_audit",
        new=AsyncMock(),
    ), patch(
        "dstack._internal.server.services.direct_endpoints.activation.settings"
    ) as settings_mock:
        settings_mock.DIRECT_ORIGIN_HOST_AGENT_BASE_URL = "http://127.0.0.1:7420"
        settings_mock.DIRECT_ORIGIN_CF_ZONE_ID = "zone"
        await activate_bound_endpoint(
            session,
            project,
            ep.id,
            agent_client=FakeAgent(),
            dns_client=FakeDns(),
        )

    assert ep.state == DirectEndpointState.ACTIVE.value


@pytest.mark.asyncio
async def test_reconcile_host_agent_unavailable_warns_not_exception():
    from dstack._internal.server.services.direct_endpoints import reconciliation as mod

    ep = _binding_ep(state=DirectEndpointState.RECOVERING.value)
    project = MagicMock()
    project.id = ep.project_id

    session = AsyncMock()
    session_ctx = MagicMock()
    session_ctx.__aenter__ = AsyncMock(return_value=session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    list_result = MagicMock()
    list_result.scalars.return_value.all.return_value = [ep]
    session.execute = AsyncMock(return_value=list_result)
    session.get = AsyncMock(return_value=project)

    with patch.object(mod, "settings") as settings_mock, patch.object(
        mod, "is_db_postgres", return_value=True
    ), patch.object(mod, "get_session_ctx", return_value=session_ctx), patch.object(
        mod,
        "activate_bound_endpoint",
        AsyncMock(side_effect=DirectHostAgentError("Host agent unreachable")),
    ), patch.object(mod.logger, "warning") as warn, patch.object(
        mod.logger, "exception"
    ) as exc_log:
        settings_mock.DIRECT_ORIGINS_ENABLED = True
        count = await mod.reconcile_direct_endpoint_routes()

    assert count == 0
    warn.assert_called_once()
    assert warn.call_args[0][1] == ep.id
    exc_log.assert_not_called()


@pytest.mark.asyncio
async def test_reconcile_unexpected_error_still_logs_exception():
    from dstack._internal.server.services.direct_endpoints import reconciliation as mod

    ep = _binding_ep(state=DirectEndpointState.BINDING.value)
    project = MagicMock()
    project.id = ep.project_id

    session = AsyncMock()
    session_ctx = MagicMock()
    session_ctx.__aenter__ = AsyncMock(return_value=session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)

    list_result = MagicMock()
    list_result.scalars.return_value.all.return_value = [ep]
    session.execute = AsyncMock(return_value=list_result)
    session.get = AsyncMock(return_value=project)

    with patch.object(mod, "settings") as settings_mock, patch.object(
        mod, "is_db_postgres", return_value=True
    ), patch.object(mod, "get_session_ctx", return_value=session_ctx), patch.object(
        mod,
        "activate_bound_endpoint",
        AsyncMock(side_effect=RuntimeError("unexpected bug")),
    ), patch.object(mod.logger, "warning") as warn, patch.object(
        mod.logger, "exception"
    ) as exc_log:
        settings_mock.DIRECT_ORIGINS_ENABLED = True
        await mod.reconcile_direct_endpoint_routes()

    exc_log.assert_called()
    warn.assert_not_called()
