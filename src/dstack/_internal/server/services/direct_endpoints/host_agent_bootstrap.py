"""Install dstack-host-agent + Caddy alongside shim (SSH / cloud-init)."""

from __future__ import annotations

import secrets
from typing import List, Optional

from dstack._internal.host_agent.install import (
    HOST_AGENT_CADDY_DIR,
    HOST_AGENT_OPT_DIR,
    HOST_AGENT_PORT,
    HOST_AGENT_STATE_DIR,
    get_full_prepare_script,
    get_host_agent_install_commands,
    get_host_agent_package_files,
    systemd_unit_text,
)


def get_host_agent_cloud_init_runcmd(
    *,
    agent_token: Optional[str] = None,
) -> List[List[str]]:
    script = get_full_prepare_script(agent_token=agent_token)
    return [["bash", "-lc", script]]


def run_host_agent_as_systemd_service(
    client,
    *,
    agent_token: Optional[str] = None,
) -> None:
    """Upload host-agent package + unit and enable via existing paramiko SSH client."""
    from dstack._internal.core.errors import SSHProvisioningError
    from dstack._internal.server.services.direct_endpoints.machine_ssh import (
        exec_remote,
        upload_text,
    )

    token = agent_token or secrets.token_urlsafe(32)
    try:
        for rel, body in get_host_agent_package_files().items():
            remote = f"{HOST_AGENT_OPT_DIR}/src/{rel}"
            parent = "/".join(remote.split("/")[:-1])
            exec_remote(client, f"mkdir -p {parent}", timeout=60)
            tmp = f"/tmp/dstack-ha-{secrets.token_hex(6)}"
            upload_text(client, tmp, body)
            exec_remote(client, f"mv {tmp} {remote}", timeout=60)

        script = get_full_prepare_script(agent_token=token)
        exec_remote(client, script, timeout=900)
        _ = HOST_AGENT_PORT
        _ = HOST_AGENT_STATE_DIR
        _ = HOST_AGENT_CADDY_DIR
        _ = systemd_unit_text
        _ = get_host_agent_install_commands
    except Exception as e:
        if isinstance(e, SSHProvisioningError):
            raise
        raise SSHProvisioningError(f"host-agent install failed: {e}") from e
