"""Unit tests for Direct-Origin deploy profiles / preflight / kill."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.core.models.direct_endpoints import (
    DirectOriginDeploymentCreateRequest,
    DirectOriginDeploymentStatus,
    DirectOriginDeployProfileCreateRequest,
    DirectOriginMachineStatus,
)
from dstack._internal.utils.common import get_current_datetime


@pytest.mark.asyncio
async def test_create_profile_writes_artifact(tmp_path):
    from dstack._internal.server.services.direct_endpoints import deploy_profiles as mod
    from dstack._internal.server.services.direct_endpoints.artifact_store import (
        LocalArtifactStore,
    )

    session = AsyncMock()
    session.execute = AsyncMock(
        return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=None))
    )
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()

    store = LocalArtifactStore(root=tmp_path)
    body = DirectOriginDeployProfileCreateRequest(
        name="whoami",
        image="traefik/whoami:latest",
        port=80,
        preflight_script="#!/bin/bash\necho ok\n",
    )

    with patch.object(mod, "get_artifact_store", return_value=store):
        info = await mod.create_or_update_profile(session, project, body)

    assert info.name == "whoami"
    assert info.image == "traefik/whoami:latest"
    assert info.preflight_sha256
    assert info.preflight_script == "#!/bin/bash\necho ok\n"
    rel = f"projects/{project.id}/deploy_profiles/{info.profile_id}/preflight.sh"
    assert store.exists(rel)


@pytest.mark.asyncio
async def test_preflight_failure_blocks_submit_run():
    from dstack._internal.server.services.direct_endpoints import deployments as mod

    session = AsyncMock()
    user = MagicMock()
    user.ssh_public_key = "ssh-rsa A"
    project = MagicMock()
    project.id = uuid.uuid4()

    profile = MagicMock()
    profile.id = uuid.uuid4()
    profile.image = "traefik/whoami"
    profile.port = 80
    profile.configuration_json = "{}"
    profile.preflight_script_path = "p/preflight.sh"
    profile.preflight_timeout_seconds = 60

    machine = MagicMock()
    machine.machine_id = "m-1"
    machine.status = DirectOriginMachineStatus.READY.value
    machine.direct_origin_capable = True
    machine.public_ipv4 = "1.2.3.4"
    machine.linked_fleet_name = "fleet-1"
    machine.ssh_user = "root"
    machine.ssh_port = 22

    dep_id = uuid.uuid4()

    async def _get_dep(*_a, **_k):
        d = MagicMock()
        d.id = dep_id
        d.profile_id = profile.id
        d.machine_id = machine.machine_id
        d.status = DirectOriginDeploymentStatus.FAILED.value
        d.run_name = None
        d.run_id = None
        d.endpoint_id = None
        d.public_url = None
        d.hostname = None
        d.preflight_exit_code = 1
        d.error = "preflight failed with exit code 1"
        d.created_at = get_current_datetime()
        d.updated_at = get_current_datetime()
        d.finished_at = get_current_datetime()
        return d

    with patch.object(mod, "get_profile", AsyncMock(return_value=profile)), patch.object(
        mod, "get_machine", AsyncMock(return_value=machine)
    ), patch.object(
        mod, "ensure_machine_fleet_link_or_error", AsyncMock()
    ), patch.object(
        mod, "link_machine_to_fleet_instance", AsyncMock(return_value=True)
    ), patch.object(
        mod, "get_artifact_store"
    ) as store_mock, patch.object(
        mod, "_get_pem", return_value="KEY"
    ), patch.object(
        mod, "run_preflight_on_machine", return_value=(1, "missing cuda")
    ), patch.object(
        mod, "append_deployment_log", AsyncMock()
    ), patch.object(
        mod, "get_deployment", AsyncMock(side_effect=_get_dep)
    ), patch.object(
        mod, "submit_run", AsyncMock()
    ) as submit:
        store_mock.return_value.exists.return_value = True
        store_mock.return_value.read_text.return_value = "#!/bin/bash\nexit 1\n"
        body = DirectOriginDeploymentCreateRequest(
            profile_id=profile.id, machine_id=machine.machine_id
        )
        result = await mod.create_deployment(session, user, project, body)

    submit.assert_not_called()
    assert result.status == DirectOriginDeploymentStatus.FAILED
    assert result.preflight_exit_code == 1


@pytest.mark.asyncio
async def test_kill_calls_teardown():
    from dstack._internal.server.services.direct_endpoints import deployments as mod

    session = AsyncMock()
    user = MagicMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    dep_id = uuid.uuid4()
    endpoint_id = uuid.uuid4()

    dep = MagicMock()
    dep.id = dep_id
    dep.project_id = project.id
    dep.status = DirectOriginDeploymentStatus.ACTIVE.value
    dep.run_name = "svc-1"
    dep.run_id = uuid.uuid4()
    dep.endpoint_id = endpoint_id
    dep.machine_id = "m-1"
    dep.error = None

    ep = MagicMock()
    ep.id = endpoint_id
    ep.hostname = "ep-abc.winsli.com"
    ep.generation = 2
    ep.route_revision = 3
    ep.machine_id = "m-1"

    dns = MagicMock()
    dns.cloudflare_record_id = "cf-rec-1"

    machine = MagicMock()
    machine.agent_base_url = "http://127.0.0.1:19101"

    session.get = AsyncMock(side_effect=lambda model, key: {
        type(ep): ep,
        # fallbacks
    }.get(model))

    async def _session_get(model, key):
        name = getattr(model, "__name__", str(model))
        if "DirectEndpointDns" in name:
            return dns
        if "DirectEndpointModel" in name or "DirectEndpoint" in name and "Dns" not in name:
            return ep
        if "DirectOriginMachine" in name:
            return machine
        if "DirectOriginDeployment" in name:
            return dep
        return None

    session.get = AsyncMock(side_effect=_session_get)

    with patch.object(mod, "get_deployment", AsyncMock(return_value=dep)), patch.object(
        mod, "stop_runs", AsyncMock()
    ) as stop, patch.object(
        mod, "force_release_direct_endpoint", AsyncMock()
    ) as force_rel, patch.object(
        mod, "teardown_endpoint_infra", AsyncMock()
    ) as teardown, patch.object(
        mod, "append_deployment_log", AsyncMock()
    ):
        result = await mod.kill_deployment(session, user, project, dep_id)

    stop.assert_awaited()
    force_rel.assert_awaited()
    teardown.assert_awaited()
    assert result.status == DirectOriginDeploymentStatus.KILLED
    assert result.run_stopped is True
    assert result.route_removed is True
    assert result.dns_freed is True


def test_build_service_configuration_pins_hostname():
    from dstack._internal.server.services.direct_endpoints.deployments import (
        _build_service_configuration,
    )

    cfg = _build_service_configuration(
        image="nginx:alpine",
        port=8080,
        configuration={"env": {"A": "1"}},
        run_name="web",
        machine_ip="10.0.0.5",
        fleet_name="do-fleet",
    )
    assert cfg.gateway is False
    assert cfg.direct_endpoints is not None and cfg.direct_endpoints.enabled
    assert cfg.instances is not None
    assert cfg.instances[0].hostname == "10.0.0.5"
