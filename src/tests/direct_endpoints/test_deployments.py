"""Unit tests for Direct-Origin deploy profiles / preflight / kill / apply_yaml."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.core.models.direct_endpoints import (
    DirectOriginDeploymentCreateRequest,
    DirectOriginDeploymentStatus,
    DirectOriginDeployProfileCreateRequest,
    DirectOriginMachineStatus,
)

WHOAMI_APPLY_YAML = """\
type: service
name: whoami-e2e
image: whoami-poc:local
entrypoint: /whoami
user: root
port: 80
auth: false
gateway: false
replicas: 1
fleets: [e2e-ssh-fleet]
resources:
  cpu: x86:1..
  memory: 512MB..
  disk: 10GB..
direct_endpoints:
  enabled: true
  mode: per-replica
  domain: winsli.com
"""


@pytest.mark.asyncio
async def test_create_profile_stores_apply_yaml(tmp_path):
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
        apply_yaml=WHOAMI_APPLY_YAML,
        preflight_script="#!/bin/bash\necho ok\n",
    )

    with patch.object(mod, "get_artifact_store", return_value=store):
        info = await mod.create_or_update_profile(session, project, body)

    assert info.name == "whoami"
    assert info.image == "whoami-poc:local"
    assert info.port == 80
    assert "type: service" in info.apply_yaml
    assert info.preflight_sha256
    assert info.preflight_script == "#!/bin/bash\necho ok\n"
    rel = f"projects/{project.id}/deploy_profiles/{info.profile_id}/preflight.sh"
    assert store.exists(rel)


@pytest.mark.asyncio
async def test_create_deployment_returns_pending_and_spawns_job():
    from dstack._internal.server.services.direct_endpoints import deployments as mod

    session = AsyncMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    user = MagicMock()
    user.id = uuid.uuid4()
    user.ssh_public_key = "ssh-rsa A"
    project = MagicMock()
    project.id = uuid.uuid4()

    profile = MagicMock()
    profile.id = uuid.uuid4()
    profile.preflight_script_path = "p/preflight.sh"
    profile.configuration_json = '{"apply_yaml": "type: service\\nimage: nginx\\nport: 80\\n"}'

    machine = MagicMock()
    machine.machine_id = "m-1"
    machine.status = DirectOriginMachineStatus.READY.value
    machine.direct_origin_capable = True

    with patch.object(mod, "get_profile", AsyncMock(return_value=profile)), patch.object(
        mod, "get_machine", AsyncMock(return_value=machine)
    ), patch.object(
        mod, "ensure_machine_fleet_link_or_error", AsyncMock()
    ), patch.object(
        mod, "link_machine_to_fleet_instance", AsyncMock(return_value=True)
    ), patch.object(
        mod, "get_artifact_store"
    ) as store_mock, patch.object(
        mod, "_spawn_deployment_job"
    ) as spawn:
        store_mock.return_value.exists.return_value = True
        body = DirectOriginDeploymentCreateRequest(
            profile_id=profile.id, machine_id=machine.machine_id
        )
        result = await mod.create_deployment(session, user, project, body)

    assert result.status == DirectOriginDeploymentStatus.PENDING
    spawn.assert_called_once()
    assert spawn.call_args.kwargs["user_id"] == user.id
    assert spawn.call_args.kwargs["project_id"] == project.id


@pytest.mark.asyncio
async def test_background_job_preflight_failure_blocks_apply_plan():
    from dstack._internal.server.services.direct_endpoints import deployments as mod

    user = MagicMock()
    user.id = uuid.uuid4()
    user.ssh_public_key = "ssh-rsa A"
    project = MagicMock()
    project.id = uuid.uuid4()

    profile = MagicMock()
    profile.id = uuid.uuid4()
    profile.name = "whoami"
    profile.image = "whoami-poc:local"
    profile.port = 80
    profile.configuration_json = '{"apply_yaml": ' + repr(WHOAMI_APPLY_YAML) + "}"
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
    dep = MagicMock()
    dep.id = dep_id
    dep.profile_id = profile.id
    dep.machine_id = machine.machine_id
    dep.status = DirectOriginDeploymentStatus.PENDING.value
    dep.preflight_exit_code = None
    dep.error = None
    dep.finished_at = None

    async def _session_get(model, key):
        name = getattr(model, "__name__", str(model))
        if "Project" in name:
            return project
        if "User" in name:
            return user
        return None

    session = AsyncMock()
    session_ctx = MagicMock()
    session_ctx.__aenter__ = AsyncMock(return_value=session)
    session_ctx.__aexit__ = AsyncMock(return_value=False)
    session.get = AsyncMock(side_effect=_session_get)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()

    with patch.object(mod, "get_session_ctx", return_value=session_ctx), patch.object(
        mod, "get_deployment", AsyncMock(return_value=dep)
    ), patch.object(
        mod, "get_profile", AsyncMock(return_value=profile)
    ), patch.object(
        mod, "get_machine", AsyncMock(return_value=machine)
    ), patch.object(
        mod, "get_artifact_store"
    ) as store_mock, patch.object(
        mod, "_get_pem", return_value="KEY"
    ), patch.object(
        mod, "run_async", AsyncMock(return_value=(1, "missing cuda"))
    ), patch.object(
        mod, "append_deployment_log", AsyncMock()
    ), patch.object(
        mod, "apply_plan", AsyncMock()
    ) as apply:
        store_mock.return_value.read_text.return_value = "#!/bin/bash\nexit 1\n"
        await mod._run_deployment_job(
            deployment_id=dep_id,
            user_id=user.id,
            project_id=project.id,
            run_name=None,
        )

    apply.assert_not_called()
    assert dep.status == DirectOriginDeploymentStatus.FAILED.value
    assert dep.preflight_exit_code == 1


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


def test_load_apply_yaml_matches_dstack_apply_document():
    from dstack._internal.server.services.direct_endpoints.apply_config import (
        load_service_configuration_from_apply_yaml,
    )

    cfg = load_service_configuration_from_apply_yaml(
        WHOAMI_APPLY_YAML,
        fleet_name="fallback-fleet",
    )
    assert cfg.type == "service"
    assert cfg.image == "whoami-poc:local"
    assert cfg.gateway is False
    assert cfg.direct_endpoints is not None and cfg.direct_endpoints.enabled
    # fleets from YAML win over machine-linked fallback
    assert [f.name for f in cfg.fleets] == ["e2e-ssh-fleet"]
    assert cfg.resources is not None
