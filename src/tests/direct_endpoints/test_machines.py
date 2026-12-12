"""Unit tests for Direct-Origin Machines API orchestration."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.core.models.direct_endpoints import DirectOriginMachineStatus
from dstack._internal.server.models import DecryptedString
from dstack._internal.utils.common import get_current_datetime


def _project():
    p = MagicMock()
    p.id = uuid.uuid4()
    p.name = "main"
    return p


def _machine(**kwargs):
    now = get_current_datetime()
    m = MagicMock()
    m.machine_id = kwargs.get("machine_id", "m-abc")
    m.project_id = kwargs.get("project_id")
    m.public_ipv4 = kwargs.get("ip", "1.2.3.4")
    m.ssh_user = kwargs.get("ssh_user", "root")
    m.ssh_port = kwargs.get("ssh_port", 22)
    m.ssh_private_key_encrypted = DecryptedString(
        plaintext=kwargs.get("pem", "-----BEGIN OPENSSH PRIVATE KEY-----\nfake\n-----END OPENSSH PRIVATE KEY-----")
    )
    m.ssh_fingerprint = "fp"
    m.status = kwargs.get("status", DirectOriginMachineStatus.SAVED.value)
    m.ssh_last_error = None
    m.prepare_status = None
    m.prepare_error = None
    m.direct_origin_capable = kwargs.get("capable", False)
    m.control_tunnel_status = "down"
    m.agent_base_url = None
    m.agent_local_port = None
    m.agent_token_encrypted = None
    m.origin_ca_cert_id = None
    m.origin_ca_expires_on = None
    m.created_at = now
    m.updated_at = now
    m.prepared_at = None
    m.last_agent_heartbeat = None
    return m


@pytest.mark.asyncio
async def test_save_only_skips_ssh():
    from dstack._internal.server.services.direct_endpoints import machines as machines_mod

    session = AsyncMock()
    project = _project()
    with patch.object(machines_mod, "probe_ssh") as probe, patch.object(
        machines_mod, "_pem_fingerprint", return_value="fp"
    ), patch.object(machines_mod, "_new_machine_id", return_value="m-test1"):
        result = await machines_mod.save_machine(
            session,
            project,
            ip="1.2.3.4",
            ssh_user="root",
            ssh_private_key="KEY",
            save_only=True,
        )
        probe.assert_not_called()
    assert result.machine_id == "m-test1"
    assert result.status == DirectOriginMachineStatus.SAVED
    assert result.ssh_ok is None
    session.add.assert_called_once()
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_save_with_probe_success():
    from dstack._internal.server.services.direct_endpoints import machines as machines_mod

    session = AsyncMock()
    project = _project()
    with patch.object(machines_mod, "probe_ssh", return_value=(True, None)), patch.object(
        machines_mod, "_pem_fingerprint", return_value="fp"
    ), patch.object(machines_mod, "_new_machine_id", return_value="m-test2"):
        # refresh returns the machine that was added
        added = []

        def _add(obj):
            added.append(obj)

        session.add.side_effect = _add
        session.refresh = AsyncMock()

        result = await machines_mod.save_machine(
            session,
            project,
            ip="1.2.3.4",
            ssh_user="root",
            ssh_private_key="KEY",
            save_only=False,
        )
    assert result.ssh_ok is True
    assert result.status == DirectOriginMachineStatus.SSH_OK


@pytest.mark.asyncio
async def test_save_with_probe_failure():
    from dstack._internal.server.services.direct_endpoints import machines as machines_mod

    session = AsyncMock()
    project = _project()
    with patch.object(
        machines_mod, "probe_ssh", return_value=(False, "auth failed")
    ), patch.object(machines_mod, "_pem_fingerprint", return_value="fp"), patch.object(
        machines_mod, "_new_machine_id", return_value="m-test3"
    ):
        result = await machines_mod.save_machine(
            session,
            project,
            ip="1.2.3.4",
            ssh_user="root",
            ssh_private_key="KEY",
            save_only=False,
        )
    assert result.ssh_ok is False
    assert result.status == DirectOriginMachineStatus.SSH_FAILED
    assert result.ssh_error == "auth failed"


@pytest.mark.asyncio
async def test_connect_updates_status():
    from dstack._internal.server.services.direct_endpoints import machines as machines_mod

    session = AsyncMock()
    project = _project()
    machine = _machine(project_id=project.id)
    with patch.object(machines_mod, "get_machine", AsyncMock(return_value=machine)), patch.object(
        machines_mod, "probe_ssh", return_value=(True, None)
    ), patch.object(machines_mod, "_get_pem", return_value="KEY"):
        result = await machines_mod.connect_machine(session, project, machine.machine_id)
    assert result.connected is True
    assert result.status == DirectOriginMachineStatus.SSH_OK


@pytest.mark.asyncio
async def test_prepare_success_marks_ready():
    from dstack._internal.server.services.direct_endpoints import machines as machines_mod

    session = AsyncMock()
    project = _project()
    machine = _machine(project_id=project.id)

    tls = MagicMock()
    tls.create_origin_certificate = AsyncMock(
        return_value={
            "id": "cert-1",
            "certificate": "CERT",
            "private_key": "PKEY",
            "expires_on": None,
        }
    )
    tls.parse_expires_on = MagicMock(return_value=None)
    tls.ensure_ssl_strict = AsyncMock(return_value="strict")

    tunnel_mgr = MagicMock()
    tunnel_mgr.ensure_tunnel.return_value = (19101, "http://127.0.0.1:19101")
    tunnel_mgr.close_tunnel = MagicMock()

    agent = MagicMock()
    agent.heartbeat = AsyncMock(return_value={"ok": True})

    ssh_cm = MagicMock()
    ssh_cm.__enter__.return_value = MagicMock()
    ssh_cm.__exit__.return_value = False

    with patch.object(
        machines_mod, "get_machine", AsyncMock(return_value=machine)
    ), patch.object(machines_mod, "_get_pem", return_value="KEY"), patch.object(
        machines_mod, "CloudflareTlsClient", return_value=tls
    ), patch.object(
        machines_mod, "get_control_tunnel_manager", return_value=tunnel_mgr
    ), patch.object(
        machines_mod, "HostAgentClient", return_value=agent
    ), patch.object(
        machines_mod, "open_machine_ssh", return_value=ssh_cm
    ), patch.object(
        machines_mod, "get_host_agent_package_files", return_value={"dstack/__init__.py": ""}
    ), patch.object(
        machines_mod, "upload_text"
    ), patch.object(
        machines_mod, "exec_remote"
    ), patch.object(
        machines_mod, "get_full_prepare_script", return_value="true"
    ):
        result = await machines_mod.prepare_machine(session, project, machine.machine_id)

    assert result.ready is True
    assert result.status == DirectOriginMachineStatus.READY
    assert result.agent_base_url == "http://127.0.0.1:19101"


@pytest.mark.asyncio
async def test_prepare_reuses_host_origin_ca_when_cf_create_fails():
    from dstack._internal.server.services.direct_endpoints import machines as machines_mod

    session = AsyncMock()
    project = _project()
    machine = _machine(project_id=project.id)

    tls = MagicMock()
    tls.create_origin_certificate = AsyncMock(
        side_effect=Exception("User is not authorized to perform this action")
    )
    tls.ensure_ssl_strict = AsyncMock(return_value="strict")

    tunnel_mgr = MagicMock()
    tunnel_mgr.ensure_tunnel.return_value = (19102, "http://127.0.0.1:19102")
    tunnel_mgr.close_tunnel = MagicMock()

    agent = MagicMock()
    agent.heartbeat = AsyncMock(return_value={"ok": True})

    ssh_cm = MagicMock()
    ssh_cm.__enter__.return_value = MagicMock()
    ssh_cm.__exit__.return_value = False

    def _exec_remote(_client, script, **_kwargs):
        if "ORIGIN_CA_OK" in script or "origin.pem" in script:
            return "ORIGIN_CA_OK\n", ""
        return "", ""

    with patch.object(
        machines_mod, "get_machine", AsyncMock(return_value=machine)
    ), patch.object(machines_mod, "_get_pem", return_value="KEY"), patch.object(
        machines_mod, "CloudflareTlsClient", return_value=tls
    ), patch.object(
        machines_mod, "get_control_tunnel_manager", return_value=tunnel_mgr
    ), patch.object(
        machines_mod, "HostAgentClient", return_value=agent
    ), patch.object(
        machines_mod, "open_machine_ssh", return_value=ssh_cm
    ), patch.object(
        machines_mod, "get_host_agent_package_files", return_value={"dstack/__init__.py": ""}
    ), patch.object(
        machines_mod, "upload_text"
    ), patch.object(
        machines_mod, "exec_remote", side_effect=_exec_remote
    ), patch.object(
        machines_mod, "get_full_prepare_script", return_value="true"
    ):
        result = await machines_mod.prepare_machine(session, project, machine.machine_id)

    assert result.ready is True
    assert result.status == DirectOriginMachineStatus.READY
    assert result.agent_base_url == "http://127.0.0.1:19102"


def test_install_commands_include_docker_and_caddy():
    from dstack._internal.host_agent.install import get_host_agent_install_commands

    cmds = "\n".join(get_host_agent_install_commands(agent_token="tok"))
    assert "docker" in cmds
    assert "caddy" in cmds
    assert "DSTACK_HOST_AGENT_TOKEN=tok" in cmds
    assert "dstack-host-agent.service" in cmds


def test_cloudflare_tls_csr_generation():
    from dstack._internal.server.services.direct_endpoints.cloudflare_tls import (
        CloudflareTlsClient,
    )

    key, csr = CloudflareTlsClient.generate_origin_key_and_csr(["*.example.com", "example.com"])
    assert "BEGIN" in key and "PRIVATE" in key
    assert "BEGIN CERTIFICATE REQUEST" in csr
