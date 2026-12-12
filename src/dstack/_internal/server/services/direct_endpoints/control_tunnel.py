"""Per-machine SSH local-forward to host-agent (Option A)."""

from __future__ import annotations

import logging
import socket
import threading
from typing import Dict, Optional, Tuple

from dstack._internal.core.errors import SSHError
from dstack._internal.core.services.ssh.tunnel import IPSocket, SocketPair, SSHTunnel
from dstack._internal.host_agent.install import HOST_AGENT_PORT
from dstack._internal.server import settings
from dstack._internal.utils.path import FileContent

logger = logging.getLogger(__name__)


class ControlTunnelManager:
    """In-process registry of SSH local-forwards to VM host-agent."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tunnels: Dict[str, SSHTunnel] = {}
        self._ports: Dict[str, int] = {}

    @staticmethod
    def _port_is_free(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                return False
            return True

    def _allocate_port(self) -> int:
        start = settings.DIRECT_ORIGIN_TUNNEL_PORT_START
        end = settings.DIRECT_ORIGIN_TUNNEL_PORT_END
        used = set(self._ports.values())
        for port in range(start, end + 1):
            if port in used:
                continue
            if self._port_is_free(port):
                return port
        raise SSHError(
            f"No free control-tunnel ports in {start}-{end}; "
            "raise DSTACK_DIRECT_ORIGIN_TUNNEL_PORT_END"
        )

    def ensure_tunnel(
        self,
        *,
        machine_id: str,
        host: str,
        port: int,
        user: str,
        private_key_pem: str,
        preferred_local_port: Optional[int] = None,
    ) -> Tuple[int, str]:
        """Open or reuse tunnel. Returns (local_port, agent_base_url)."""
        with self._lock:
            existing = self._tunnels.get(machine_id)
            if existing is not None:
                local_port = self._ports[machine_id]
                if existing.check():
                    return local_port, f"http://127.0.0.1:{local_port}"
                logger.info("Control tunnel stale for %s; reopening", machine_id)
                try:
                    existing.close()
                except Exception:
                    pass
                self._tunnels.pop(machine_id, None)
                self._ports.pop(machine_id, None)

            # Prefer the previously stored port only if it is still free. After a
            # server restart a zombie ssh -L can hold the old port.
            local_port = preferred_local_port
            if (
                local_port is None
                or local_port in self._ports.values()
                or not self._port_is_free(local_port)
            ):
                if local_port is not None and not self._port_is_free(local_port):
                    logger.info(
                        "Preferred control-tunnel port %s busy for %s; allocating another",
                        local_port,
                        machine_id,
                    )
                local_port = self._allocate_port()

            tunnel = SSHTunnel(
                destination=f"{user}@{host}",
                identity=FileContent(private_key_pem),
                port=port,
                forwarded_sockets=[
                    SocketPair(
                        local=IPSocket(host="127.0.0.1", port=local_port),
                        remote=IPSocket(host="127.0.0.1", port=HOST_AGENT_PORT),
                    )
                ],
                batch_mode=True,
                background=True,
            )
            tunnel.open()
            self._tunnels[machine_id] = tunnel
            self._ports[machine_id] = local_port
            url = f"http://127.0.0.1:{local_port}"
            logger.info("Opened control tunnel for %s at %s", machine_id, url)
            return local_port, url

    def close_tunnel(self, machine_id: str) -> None:
        with self._lock:
            tunnel = self._tunnels.pop(machine_id, None)
            self._ports.pop(machine_id, None)
            if tunnel is not None:
                try:
                    tunnel.close()
                except Exception as e:
                    logger.warning("Error closing tunnel for %s: %s", machine_id, e)

    def get_base_url(self, machine_id: str) -> Optional[str]:
        with self._lock:
            port = self._ports.get(machine_id)
            if port is None:
                return None
            return f"http://127.0.0.1:{port}"


_MANAGER = ControlTunnelManager()


def get_control_tunnel_manager() -> ControlTunnelManager:
    return _MANAGER
