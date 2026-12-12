#!/usr/bin/env python3
"""End-to-end: connect ready machine → deploy whoami → print public URL."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ["DSTACK_URL"].rstrip("/")
TOKEN = os.environ["DSTACK_TOKEN"]
PROJECT = os.environ.get("DSTACK_PROJECT", "main")
MACHINE_ID = (
    os.environ.get("MACHINE_ID")
    or pathlib.Path("/tmp/do_machine_id.txt").read_text().strip()
)
HDR = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}


def log(msg: str) -> None:
    print(msg, flush=True)


def call(method: str, path: str, body=None, timeout: float = 120):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"{BASE}{path}", data=data, headers=HDR, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            log(f"HTTP {resp.status} {method} {path} bytes={len(raw)}")
            if not raw:
                return None
            return json.loads(raw.decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        log(f"HTTP {e.code} {method} {path}: {raw[:2000]}")
        raise


def main() -> int:
    log(f"MACHINE_ID={MACHINE_ID}")
    log("=== CONNECT ===")
    conn = call(
        "POST",
        f"/api/project/{PROJECT}/direct_origin/machines/{MACHINE_ID}/connect",
        timeout=90,
    )
    log(json.dumps(conn, indent=2))

    log("=== MACHINE ===")
    m = call("GET", f"/api/project/{PROJECT}/direct_origin/machines/{MACHINE_ID}")
    log(json.dumps(m, indent=2))
    if m.get("status") != "ready":
        log("machine not ready")
        return 1
    if m.get("control_tunnel") != "up":
        log("control tunnel not up; continuing deploy may still work if fleet-linked")

    log("=== PROFILE ===")
    prof = call(
        "POST",
        f"/api/project/{PROJECT}/direct_origin/deploy_profiles",
        {
            "name": "whoami",
            "image": "traefik/whoami:latest",
            "port": 80,
            "preflight_script": "#!/bin/bash\nset -euo pipefail\necho ok\n",
        },
        timeout=60,
    )
    log(json.dumps({k: prof[k] for k in prof if k != "preflight_script"}, indent=2))
    profile_id = prof["profile_id"]
    pathlib.Path("/tmp/do_profile_id.txt").write_text(profile_id)

    log("=== DEPLOY ===")
    dep = call(
        "POST",
        f"/api/project/{PROJECT}/direct_origin/deployments",
        {"profile_id": profile_id, "machine_id": MACHINE_ID},
        timeout=600,
    )
    log(json.dumps(dep, indent=2))
    dep_id = dep["deployment_id"]
    pathlib.Path("/tmp/do_deployment_id.txt").write_text(str(dep_id))
    pathlib.Path("/tmp/do_deploy.json").write_text(json.dumps(dep, indent=2))

    info = dep
    for i in range(90):
        info = call(
            "GET",
            f"/api/project/{PROJECT}/direct_origin/deployments/{dep_id}",
            timeout=60,
        )
        status = info.get("status")
        url = info.get("public_url")
        err = (info.get("error") or "")[:400]
        log(f"poll {i}: status={status} url={url} err={err}")
        if url or status in ("failed", "active", "killed"):
            break
        time.sleep(5)

    pathlib.Path("/tmp/do_deploy_final.json").write_text(json.dumps(info, indent=2))

    try:
        logs = call(
            "GET",
            f"/api/project/{PROJECT}/direct_origin/deployments/{dep_id}/logs",
            timeout=60,
        )
        log("=== LOGS ===")
        log(json.dumps(logs, indent=2)[-5000:])
    except Exception as e:
        log(f"logs fetch failed: {e}")

    url = (info or {}).get("public_url")
    if not url:
        log("NO_PUBLIC_URL")
        return 2

    log(f"=== PUBLIC CURL === {url}")
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode(errors="replace")
            log(f"public_status {resp.status}")
            log(body[:1000])
            pathlib.Path("/tmp/do_public_url.txt").write_text(url)
    except Exception as e:
        log(f"public_curl_failed {e}")
        pathlib.Path("/tmp/do_public_url.txt").write_text(url)
        return 3

    log(f"SUCCESS public_url={url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
