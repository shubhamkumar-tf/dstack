"""Cloudflare Origin CA + SSL mode helpers for Direct-Origin prepare."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import httpx2
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from dstack._internal.server import settings
from dstack._internal.server.services.direct_endpoints.errors import DirectOriginError

logger = logging.getLogger(__name__)

CF_API = "https://api.cloudflare.com/client/v4"


class CloudflareTlsClient:
    def __init__(
        self,
        *,
        zone_id: Optional[str] = None,
        api_token: Optional[str] = None,
        timeout: float = 60.0,
    ):
        self.zone_id = zone_id or settings.DIRECT_ORIGIN_CF_ZONE_ID
        self.api_token = api_token or settings.DIRECT_ORIGIN_CF_API_TOKEN
        self.timeout = timeout

    def _headers(self) -> Dict[str, str]:
        if not self.api_token:
            raise DirectOriginError("DSTACK_CF_API_TOKEN is not configured")
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
        }

    def _require_zone(self) -> str:
        if not self.zone_id:
            raise DirectOriginError("DSTACK_CF_ZONE_ID is not configured")
        return self.zone_id

    @staticmethod
    def generate_origin_key_and_csr(hostnames: List[str]) -> Tuple[str, str]:
        """Return (private_key_pem, csr_pem)."""
        key = ec.generate_private_key(ec.SECP256R1())
        csr_builder = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0])])
            )
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName(h) for h in hostnames]
                ),
                critical=False,
            )
        )
        csr = csr_builder.sign(key, hashes.SHA256())
        key_pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()
        csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode()
        return key_pem, csr_pem

    async def create_origin_certificate(
        self,
        *,
        hostnames: Optional[List[str]] = None,
        requested_validity: int = 5475,
        request_type: str = "origin-ecc",
    ) -> Dict[str, Any]:
        """
        Create Cloudflare Origin CA certificate.

        Returns dict with keys: id, certificate, private_key, expires_on.
        Private key is generated locally (CF Origin CA signs the CSR).
        """
        domain = settings.DIRECT_ORIGIN_DOMAIN
        if not domain:
            raise DirectOriginError("DSTACK_DIRECT_ORIGIN_DOMAIN is not configured")
        names = hostnames or [f"*.{domain}", domain]
        key_pem, csr_pem = self.generate_origin_key_and_csr(names)
        payload = {
            "csr": csr_pem,
            "hostnames": names,
            "request_type": request_type,
            "requested_validity": requested_validity,
        }
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(
                f"{CF_API}/certificates",
                headers=self._headers(),
                json=payload,
            )
        data = self._parse(resp)
        result = data.get("result") or {}
        return {
            "id": str(result.get("id") or ""),
            "certificate": str(result.get("certificate") or ""),
            "private_key": key_pem,
            "expires_on": result.get("expires_on"),
        }

    async def list_certificates(self) -> List[Dict[str, Any]]:
        zone = self._require_zone()
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(
                f"{CF_API}/certificates",
                headers=self._headers(),
                params={"zone_id": zone},
            )
        data = self._parse(resp)
        return list(data.get("result") or [])

    async def revoke_certificate(self, cert_id: str) -> None:
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            resp = await client.delete(
                f"{CF_API}/certificates/{cert_id}",
                headers=self._headers(),
            )
        self._parse(resp)

    async def get_ssl_mode(self) -> Optional[str]:
        zone = self._require_zone()
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            resp = await client.get(
                f"{CF_API}/zones/{zone}/settings/ssl",
                headers=self._headers(),
            )
        data = self._parse(resp)
        result = data.get("result") or {}
        return result.get("value")

    async def set_ssl_mode(self, mode: str = "strict") -> str:
        zone = self._require_zone()
        async with httpx2.AsyncClient(timeout=self.timeout) as client:
            resp = await client.patch(
                f"{CF_API}/zones/{zone}/settings/ssl",
                headers=self._headers(),
                json={"value": mode},
            )
        data = self._parse(resp)
        result = data.get("result") or {}
        return str(result.get("value") or mode)

    async def ensure_ssl_strict(self) -> str:
        current = await self.get_ssl_mode()
        if current == "strict":
            return current
        return await self.set_ssl_mode("strict")

    @staticmethod
    def parse_expires_on(value: Any) -> Optional[datetime]:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        text = str(value).replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text).replace(tzinfo=None)
        except ValueError:
            return None

    def _parse(self, resp: httpx2.Response) -> Dict[str, Any]:
        try:
            data = resp.json()
        except Exception as e:
            raise DirectOriginError(
                f"Cloudflare TLS API invalid JSON ({resp.status_code}): {resp.text[:500]}"
            ) from e
        if resp.status_code >= 400 or not data.get("success", False):
            errors = data.get("errors") or [{"message": resp.text[:500]}]
            raise DirectOriginError(f"Cloudflare TLS API error: {errors}")
        return data
