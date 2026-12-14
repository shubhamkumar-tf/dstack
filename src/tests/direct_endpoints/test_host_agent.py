"""Host agent route state + fencing + docker_ops unit tests."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dstack._internal.host_agent.docker_ops import (
    HOST_PORT_MAX,
    HOST_PORT_MIN,
    DockerOpsError,
    start_container,
    stop_container,
    validate_host_port,
)
from dstack._internal.host_agent.route_manager import CaddyRouteManager
from dstack._internal.host_agent.state import RouteStateStore, StaleRouteError


def test_upsert_and_persist(tmp_path: Path):
    store = RouteStateStore(tmp_path / "state")
    entry = store.upsert(
        "ep-a.winsli.com",
        private_target="127.0.0.1:8080",
        generation=1,
        route_revision=1,
    )
    assert entry["hostname"] == "ep-a.winsli.com"
    reloaded = RouteStateStore(tmp_path / "state")
    assert "ep-a.winsli.com" in reloaded.list_routes()


def test_stale_generation_rejected(tmp_path: Path):
    store = RouteStateStore(tmp_path / "state")
    store.upsert("ep-a.winsli.com", private_target="127.0.0.1:1", generation=2, route_revision=1)
    with pytest.raises(StaleRouteError):
        store.upsert(
            "ep-a.winsli.com", private_target="127.0.0.1:2", generation=1, route_revision=99
        )


def test_caddy_snippet_written_without_binary(tmp_path: Path):
    store = RouteStateStore(tmp_path / "state")
    caddy_dir = tmp_path / "caddy"
    mgr = CaddyRouteManager(store, caddy_dir=caddy_dir, caddy_bin="caddy-not-installed-xyz")
    entry = store.upsert(
        "ep-b.winsli.com",
        private_target="10.0.0.5:9000",
        generation=1,
        route_revision=0,
    )
    mgr.upsert(entry)
    snippet = (caddy_dir / "endpoints" / "ep-b.winsli.com.caddy").read_text()
    assert "ep-b.winsli.com" in snippet
    assert "reverse_proxy http://10.0.0.5:9000" in snippet
    assert "admin" in (caddy_dir / "Caddyfile").read_text()


def test_remove_and_reapply(tmp_path: Path):
    store = RouteStateStore(tmp_path / "state")
    store.upsert("ep-c.winsli.com", private_target="127.0.0.1:1", generation=1, route_revision=0)
    store.remove("ep-c.winsli.com", generation=1, route_revision=0)
    assert store.list_routes() == {}


def test_validate_host_port_range():
    validate_host_port(HOST_PORT_MIN)
    validate_host_port(HOST_PORT_MAX)
    with pytest.raises(DockerOpsError):
        validate_host_port(HOST_PORT_MIN - 1)
    with pytest.raises(DockerOpsError):
        validate_host_port(HOST_PORT_MAX + 1)


def test_start_container_publishes_loopback():
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = "abc123deadbeef\n"
        proc.stderr = ""
        return proc

    with patch(
        "dstack._internal.host_agent.docker_ops.subprocess.run", side_effect=fake_run
    ), patch(
        "dstack._internal.host_agent.docker_ops._port_in_use", return_value=False
    ):
        result = start_container(
            name="whoami-a",
            image="whoami-poc:local",
            container_port=80,
            host_port=18081,
            labels={"dstack.deployment_id": "dep-1"},
        )

    assert result["ok"] is True
    assert result["private_target"] == "127.0.0.1:18081"
    assert result["container_id"] == "abc123deadbeef"
    run_cmd = calls[-1]
    assert run_cmd[:3] == ["docker", "run", "-d"]
    assert "127.0.0.1:18081:80" in run_cmd


def test_start_container_rejects_busy_port():
    with patch(
        "dstack._internal.host_agent.docker_ops.subprocess.run",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ), patch(
        "dstack._internal.host_agent.docker_ops._port_in_use", return_value=True
    ):
        with pytest.raises(DockerOpsError) as ei:
            start_container(
                name="x",
                image="img",
                container_port=80,
                host_port=18080,
            )
    assert ei.value.code == 409


def test_stop_container_idempotent_missing():
    proc = MagicMock()
    proc.returncode = 1
    proc.stderr = "Error: No such container: missing"
    proc.stdout = ""
    with patch(
        "dstack._internal.host_agent.docker_ops.subprocess.run", return_value=proc
    ):
        result = stop_container(name="missing")
    assert result["ok"] is True
