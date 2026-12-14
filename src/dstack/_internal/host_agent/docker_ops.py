"""Start/stop Direct-Origin managed containers (loopback publish ports)."""

from __future__ import annotations

import logging
import socket
import subprocess
from typing import Any, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

HOST_PORT_MIN = 18080
HOST_PORT_MAX = 18999

OWNED_LABEL = "ai.dstack.owned"
DIRECT_ORIGIN_LABEL = "dstack.direct_origin"


class DockerOpsError(Exception):
    def __init__(self, message: str, *, code: int = 400):
        super().__init__(message)
        self.code = code


def validate_host_port(host_port: int) -> None:
    if host_port < HOST_PORT_MIN or host_port > HOST_PORT_MAX:
        raise DockerOpsError(
            f"host_port must be in {HOST_PORT_MIN}-{HOST_PORT_MAX}",
            code=400,
        )


def _port_in_use(host_port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", host_port))
        except OSError:
            return True
    return False


def start_container(
    *,
    name: str,
    image: str,
    container_port: int,
    host_port: int,
    env: Optional[Mapping[str, str]] = None,
    labels: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """
    Run a container publishing ``127.0.0.1:host_port → container_port``.

    Idempotent for the same name: removes any existing container with that name first.
    """
    name = (name or "").strip()
    image = (image or "").strip()
    if not name:
        raise DockerOpsError("name is required")
    if not image:
        raise DockerOpsError("image is required")
    if container_port < 1 or container_port > 65535:
        raise DockerOpsError("container_port must be 1-65535")
    validate_host_port(host_port)
    _rm_container(name)
    if _port_in_use(host_port):
        raise DockerOpsError(f"host_port {host_port} already in use", code=409)

    label_map: Dict[str, str] = {
        OWNED_LABEL: "1",
        DIRECT_ORIGIN_LABEL: "1",
    }
    if labels:
        for k, v in labels.items():
            if k and v is not None:
                label_map[str(k)] = str(v)

    cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        "--restart",
        "unless-stopped",
        "-p",
        f"127.0.0.1:{host_port}:{container_port}",
    ]
    for k, v in label_map.items():
        cmd.extend(["--label", f"{k}={v}"])
    if env:
        for k, v in env.items():
            cmd.extend(["-e", f"{k}={v}"])
    cmd.append(image)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DockerOpsError(f"docker run failed: {e}", code=500) from e
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise DockerOpsError(f"docker run failed: {err or proc.returncode}", code=500)

    container_id = (proc.stdout or "").strip()
    private_target = f"127.0.0.1:{host_port}"
    return {
        "ok": True,
        "container_id": container_id,
        "name": name,
        "private_target": private_target,
        "host_port": host_port,
        "container_port": container_port,
    }


def stop_container(
    *,
    name: Optional[str] = None,
    container_id: Optional[str] = None,
) -> Dict[str, Any]:
    ref = (name or container_id or "").strip()
    if not ref:
        raise DockerOpsError("name or container_id is required")
    try:
        proc = subprocess.run(
            ["docker", "rm", "-f", ref],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise DockerOpsError(f"docker rm failed: {e}", code=500) from e
    # Treat missing container as success (idempotent kill).
    if proc.returncode != 0:
        err = (proc.stderr or "").lower()
        if "no such container" not in err:
            raise DockerOpsError(
                f"docker rm failed: {(proc.stderr or proc.stdout or '').strip()}",
                code=500,
            )
    return {"ok": True, "removed": ref}


def _rm_container(name: str) -> None:
    try:
        subprocess.run(
            ["docker", "rm", "-f", name],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.warning("failed to remove existing container %s", name, exc_info=True)
