"""Host-route controller: project desired Caddy routes onto dstack-host-agent.

Network I/O (agent HTTP) must not run inside an open DB transaction.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx2

from dstack._internal.server.services.direct_endpoints.errors import DirectHostAgentError

logger = logging.getLogger(__name__)


class HostAgentClient:
    """HTTP client for dstack-host-agent (loopback or SSH-forwarded)."""

    def __init__(self, base_url: str, *, timeout: float = 30.0, token: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.token = token

    def _headers(self) -> Dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    async def get_capabilities(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/capabilities")

    async def upsert_http_route(
        self,
        *,
        hostname: str,
        private_target: str,
        generation: int,
        route_revision: int,
        readiness_path: str = "/healthz",
    ) -> Dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/routes/http/upsert",
            json={
                "hostname": hostname,
                "private_target": private_target,
                "generation": generation,
                "route_revision": route_revision,
                "readiness_path": readiness_path,
            },
        )

    async def remove_http_route(
        self,
        *,
        hostname: str,
        generation: int,
        route_revision: int,
    ) -> Dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/routes/http/remove",
            json={
                "hostname": hostname,
                "generation": generation,
                "route_revision": route_revision,
            },
        )

    async def verify_http_route(self, *, hostname: str) -> Dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/routes/http/verify",
            json={"hostname": hostname},
        )

    async def list_containers(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/containers")

    async def start_container(
        self,
        *,
        name: str,
        image: str,
        container_port: int,
        host_port: int,
        env: Optional[Dict[str, str]] = None,
        labels: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "name": name,
            "image": image,
            "container_port": container_port,
            "host_port": host_port,
        }
        if env:
            body["env"] = env
        if labels:
            body["labels"] = labels
        return await self._request("POST", "/v1/containers/start", json=body)

    async def stop_container(
        self,
        *,
        name: Optional[str] = None,
        container_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if name:
            body["name"] = name
        if container_id:
            body["container_id"] = container_id
        return await self._request("POST", "/v1/containers/stop", json=body)

    async def heartbeat(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/heartbeat")

    async def local_health(self, *, hostname: str, path: str = "/healthz") -> Dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/health/local",
            json={"hostname": hostname, "path": path},
        )

    async def _request(
        self,
        method: str,
        path: str,
        json: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            async with httpx2.AsyncClient(timeout=self.timeout) as client:
                resp = await client.request(
                    method, url, headers=self._headers(), json=json
                )
        except httpx2.HTTPError as e:
            raise DirectHostAgentError(f"Host agent unreachable: {e}") from e
        if resp.status_code >= 400:
            raise DirectHostAgentError(
                f"Host agent {method} {path} failed: {resp.status_code} {resp.text}"
            )
        if not resp.content:
            return {}
        return resp.json()


def agent_base_url_for_machine(
    public_ip: Optional[str] = None,
    port: int = 7420,
    *,
    agent_base_url: Optional[str] = None,
    agent_local_port: Optional[int] = None,
) -> str:
    """Resolve host-agent URL.

    Prefer an explicit per-machine tunnel URL / local port from Direct-Origin
    machine onboarding. Fall back to loopback (global POC tunnel).
    """
    if agent_base_url:
        return agent_base_url.rstrip("/")
    if agent_local_port:
        return f"http://127.0.0.1:{agent_local_port}"
    if public_ip and public_ip not in ("127.0.0.1", "localhost"):
        logger.debug(
            "Agent URL for remote IP %s — use Machines prepare/connect tunnel",
            public_ip,
        )
    return f"http://127.0.0.1:{port}"
