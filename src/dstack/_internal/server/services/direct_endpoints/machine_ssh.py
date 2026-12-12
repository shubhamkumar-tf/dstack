"""Paramiko helpers for Direct-Origin BYO machine SSH probe / prepare."""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Generator, Optional, Tuple

import paramiko

from dstack._internal.core.errors import SSHProvisioningError
from dstack._internal.server.services.ssh_fleets.provisioning import (
    get_paramiko_connection,
    sftp_upload,
)
from dstack._internal.utils.ssh import pkey_from_str

logger = logging.getLogger(__name__)


def load_pkey(private_key_pem: str) -> paramiko.PKey:
    try:
        return pkey_from_str(private_key_pem)
    except ValueError as e:
        raise SSHProvisioningError(f"Unsupported or invalid SSH private key: {e}") from e


@contextmanager
def open_machine_ssh(
    *,
    host: str,
    port: int,
    user: str,
    private_key_pem: str,
) -> Generator[paramiko.SSHClient, None, None]:
    pkey = load_pkey(private_key_pem)
    with get_paramiko_connection(user, host, port, [pkey]) as client:
        yield client


def probe_ssh(
    *,
    host: str,
    port: int,
    user: str,
    private_key_pem: str,
) -> Tuple[bool, Optional[str]]:
    """Return (ok, error_message). Does not raise on auth/connect failure."""
    try:
        with open_machine_ssh(
            host=host, port=port, user=user, private_key_pem=private_key_pem
        ) as client:
            _, stdout, stderr = client.exec_command("echo dstack-ssh-ok", timeout=20)
            out = stdout.read().decode().strip()
            err = stderr.read().decode().strip()
            if "dstack-ssh-ok" in out:
                return True, None
            return False, err or f"unexpected probe output: {out!r}"
    except Exception as e:
        logger.info("SSH probe failed for %s@%s:%s: %s", user, host, port, e)
        return False, str(e)


def _bash_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def exec_remote(
    client: paramiko.SSHClient,
    script: str,
    *,
    timeout: int = 600,
    use_sudo: bool = True,
) -> Tuple[str, str]:
    prefix = "sudo bash -lc" if use_sudo else "bash -lc"
    _, stdout, stderr = client.exec_command(
        f"{prefix} {_bash_quote(script)}", timeout=timeout
    )
    out = stdout.read().decode()
    err = stderr.read().decode()
    exit_status = stdout.channel.recv_exit_status()
    if exit_status != 0:
        raise SSHProvisioningError(
            f"remote command failed (exit={exit_status}): "
            f"stdout={out[-2000:]!r} stderr={err[-2000:]!r}"
        )
    return out, err


def upload_text(client: paramiko.SSHClient, remote_path: str, body: str) -> None:
    sftp_upload(client, remote_path, body)
