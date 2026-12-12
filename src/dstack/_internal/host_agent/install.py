"""Idempotent host install commands for dstack-host-agent + Caddy layout."""

from __future__ import annotations

import hashlib
from pathlib import Path
from textwrap import dedent
from typing import Dict, List, Optional

HOST_AGENT_PORT = 7420
HOST_AGENT_STATE_DIR = "/var/lib/dstack-host-agent"
HOST_AGENT_CADDY_DIR = "/etc/caddy"
HOST_AGENT_OPT_DIR = "/opt/dstack-host-agent"
HOST_AGENT_ENV_FILE = "/etc/dstack/host-agent.env"
HOST_AGENT_PYTHONPATH = f"{HOST_AGENT_OPT_DIR}/src"


def hash_agent_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def systemd_unit_text(
    *,
    listen: str = f"127.0.0.1:{HOST_AGENT_PORT}",
    python_module: str = "dstack._internal.host_agent",
    env_file: str = HOST_AGENT_ENV_FILE,
    pythonpath: str = HOST_AGENT_PYTHONPATH,
) -> str:
    return dedent(
        f"""\
        [Unit]
        Description=dstack-host-agent
        After=network-online.target
        Wants=network-online.target

        [Service]
        Type=simple
        User=root
        Restart=always
        RestartSec=5
        EnvironmentFile=-{env_file}
        Environment=DSTACK_HOST_AGENT_LISTEN={listen}
        Environment=DSTACK_HOST_AGENT_STATE_DIR={HOST_AGENT_STATE_DIR}
        Environment=DSTACK_HOST_AGENT_CADDY_DIR={HOST_AGENT_CADDY_DIR}
        Environment=PYTHONPATH={pythonpath}
        ExecStart=/usr/bin/env python3 -m {python_module}
        WorkingDirectory={HOST_AGENT_STATE_DIR}

        [Install]
        WantedBy=multi-user.target
        """
    )


def get_host_agent_package_files() -> Dict[str, str]:
    """Relative path under PYTHONPATH (src/) -> file contents for SFTP install."""
    package_root = Path(__file__).resolve().parent  # .../dstack/_internal/host_agent
    dstack_pkg = package_root.parent.parent  # .../dstack
    src_root = dstack_pkg.parent  # .../src
    files: Dict[str, str] = {
        "dstack/__init__.py": '"""dstack package stub for host-agent."""\n',
        "dstack/_internal/__init__.py": '"""dstack._internal stub for host-agent."""\n',
    }
    for path in package_root.rglob("*.py"):
        if not path.is_file():
            continue
        key = str(path.relative_to(src_root)).replace("\\", "/")
        files[key] = path.read_text(encoding="utf-8")
    return files


def get_os_baseline_commands() -> List[str]:
    return [
        "export DEBIAN_FRONTEND=noninteractive",
        "("
        "command -v apt-get >/dev/null 2>&1 && "
        "apt-get update -y && "
        "apt-get install -y curl ca-certificates python3 python3-venv sudo "
        ") || ("
        "command -v dnf >/dev/null 2>&1 && "
        "dnf install -y curl ca-certificates python3 sudo "
        ") || true",
    ]


def get_docker_install_commands() -> List[str]:
    return [
        "if ! command -v docker >/dev/null 2>&1; then "
        "("
        "command -v apt-get >/dev/null 2>&1 && "
        "apt-get install -y docker.io && systemctl enable --now docker"
        ") || ("
        "command -v dnf >/dev/null 2>&1 && "
        "dnf install -y docker && systemctl enable --now docker"
        ") || true; "
        "fi",
        "systemctl enable --now docker 2>/dev/null || true",
    ]


def get_caddy_install_commands() -> List[str]:
    return [
        f"mkdir -p {HOST_AGENT_STATE_DIR} {HOST_AGENT_CADDY_DIR}/endpoints {HOST_AGENT_CADDY_DIR}/certs",
        (
            f"test -f {HOST_AGENT_CADDY_DIR}/Caddyfile || "
            f"printf '%s\\n' "
            f"'{{' "
            f"'\\tadmin 127.0.0.1:2019' "
            f"'\\tauto_https disable_redirects' "
            f"'}}' "
            f"'import endpoints/*.caddy' "
            f"> {HOST_AGENT_CADDY_DIR}/Caddyfile"
        ),
        # Prefer existing caddy; else arch-aware GitHub release
        "if ! command -v caddy >/dev/null 2>&1; then "
        "ARCH=$(uname -m); "
        'case "$ARCH" in '
        "x86_64|amd64) CARCH=amd64 ;; "
        "aarch64|arm64) CARCH=arm64 ;; "
        "*) CARCH=amd64 ;; "
        "esac; "
        "curl -fsSL "
        '"https://github.com/caddyserver/caddy/releases/download/v2.8.4/caddy_2.8.4_linux_${CARCH}.tar.gz" '
        "| tar -xz -C /usr/local/bin caddy; "
        "chmod +x /usr/local/bin/caddy; "
        "fi",
        "command -v caddy >/dev/null 2>&1",
        "id caddy >/dev/null 2>&1 || useradd --system --home /var/lib/caddy --shell /usr/sbin/nologin caddy || true",
        f"chown -R caddy:caddy {HOST_AGENT_CADDY_DIR} 2>/dev/null || true",
    ]


def get_host_agent_systemd_commands(
    *,
    agent_token: Optional[str] = None,
) -> List[str]:
    unit = systemd_unit_text()
    token_line = ""
    if agent_token:
        token_line = f"DSTACK_HOST_AGENT_TOKEN={agent_token}\n"
    env_body = (
        f"DSTACK_HOST_AGENT_LISTEN=127.0.0.1:{HOST_AGENT_PORT}\n"
        f"DSTACK_HOST_AGENT_STATE_DIR={HOST_AGENT_STATE_DIR}\n"
        f"DSTACK_HOST_AGENT_CADDY_DIR={HOST_AGENT_CADDY_DIR}\n"
        f"{token_line}"
    )
    return [
        f"mkdir -p {HOST_AGENT_OPT_DIR}/src /etc/dstack {HOST_AGENT_STATE_DIR}",
        f"cat > {HOST_AGENT_ENV_FILE} <<'EOF'\n{env_body}EOF",
        f"chmod 600 {HOST_AGENT_ENV_FILE}",
        f"cat > /etc/systemd/system/dstack-host-agent.service <<'EOF'\n{unit}EOF",
        "systemctl daemon-reload",
        "systemctl enable dstack-host-agent.service",
        "systemctl restart dstack-host-agent.service",
        "systemctl is-active dstack-host-agent.service",
    ]


def get_host_agent_install_commands(
    *,
    agent_token: Optional[str] = None,
) -> List[str]:
    """Shell commands for cloud-init / SSH (idempotent)."""
    return (
        get_os_baseline_commands()
        + get_docker_install_commands()
        + get_caddy_install_commands()
        + get_host_agent_systemd_commands(agent_token=agent_token)
    )


def get_full_prepare_script(*, agent_token: Optional[str] = None) -> str:
    cmds = get_host_agent_install_commands(agent_token=agent_token)
    return "set -euo pipefail\n" + "\n".join(cmds) + "\n"
