#!/usr/bin/env python3
"""End-to-end deploy API; success = Cloudflare public HTTPS URL only (no localhost checks)."""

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
# Same document as `dstack apply -f` (override with APPLY_YAML_PATH if needed).
_REPO = pathlib.Path(__file__).resolve().parents[1]
APPLY_YAML_PATH = pathlib.Path(
    os.environ.get(
        "APPLY_YAML_PATH",
        str(_REPO.parent / "e2e" / "service-whoami-e2e.dstack.yml"),
    )
)
HDR = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
TERMINAL = {"active", "failed", "killed"}
CF_DOMAIN = os.environ.get("DSTACK_DIRECT_ORIGIN_DOMAIN", "winsli.com")


def is_cloudflare_public_url(url: str) -> bool:
    """True only for https://*.DIRECT_ORIGIN_DOMAIN URLs (Cloudflare edge), not localhost/proxy."""
    if not url or not url.startswith("https://"):
        return False
    lower = url.lower()
    if "127.0.0.1" in lower or "localhost" in lower:
        return False
    if "/proxy/" in lower:
        return False
    host = lower.split("://", 1)[1].split("/")[0].split(":")[0]
    return host.endswith(f".{CF_DOMAIN}") or host == CF_DOMAIN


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


def stop_run(run_name: str) -> None:
    try:
        call(
            "POST",
            f"/api/project/{PROJECT}/runs/stop",
            {"runs_names": [run_name], "abort": True},
            timeout=60,
        )
        log(f"stopped run {run_name}")
    except urllib.error.HTTPError:
        pass


def main() -> int:
    apply_yaml = APPLY_YAML_PATH.read_text()
    log(f"MACHINE_ID={MACHINE_ID}")
    log(f"APPLY_YAML_PATH={APPLY_YAML_PATH}")
    log("=== FREE FLEET (stop prior runs on same fleet) ===")
    for name in ("whoami-e2e", "whoami-do-api", "shy-goat-1"):
        stop_run(name)
    time.sleep(12)

    log("=== CONNECT (server onboarding; not a connectivity test) ===")
    conn = call(
        "POST",
        f"/api/project/{PROJECT}/direct_origin/machines/{MACHINE_ID}/connect",
        timeout=90,
    )
    log(json.dumps(conn, indent=2))

    log("=== MACHINE ===")
    m = call("GET", f"/api/project/{PROJECT}/direct_origin/machines/{MACHINE_ID}")
    log(
        json.dumps(
            {k: v for k, v in m.items() if k not in ("agent_base_url",)},
            indent=2,
        )
    )
    if m.get("status") != "ready":
        log("machine not ready")
        return 1

    log("=== PROFILE (apply_yaml = dstack apply document) ===")
    prof = call(
        "POST",
        f"/api/project/{PROJECT}/direct_origin/deploy_profiles",
        {
            "name": "whoami",
            "apply_yaml": apply_yaml,
            "preflight_script": "#!/bin/bash\nset -euo pipefail\necho ok\n",
        },
        timeout=60,
    )
    log(
        json.dumps(
            {k: prof[k] for k in prof if k not in ("preflight_script", "apply_yaml")},
            indent=2,
        )
    )
    profile_id = prof["profile_id"]
    pathlib.Path("/tmp/do_profile_id.txt").write_text(profile_id)

    log("=== DEPLOY (async apply_plan) ===")
    dep = call(
        "POST",
        f"/api/project/{PROJECT}/direct_origin/deployments",
        {
            "profile_id": profile_id,
            "machine_id": MACHINE_ID,
            "run_name": "whoami-do-api",
        },
        timeout=60,
    )
    log(json.dumps(dep, indent=2))
    if dep.get("status") not in ("pending", "preflight", "deploying"):
        log(f"unexpected initial status: {dep.get('status')}")
    dep_id = dep["deployment_id"]
    pathlib.Path("/tmp/do_deployment_id.txt").write_text(str(dep_id))
    pathlib.Path("/tmp/do_deploy.json").write_text(json.dumps(dep, indent=2))

    info = dep
    for i in range(120):
        info = call(
            "GET",
            f"/api/project/{PROJECT}/direct_origin/deployments/{dep_id}",
            timeout=60,
        )
        status = (info.get("status") or "").lower()
        url = info.get("public_url")
        err = (info.get("error") or "")[:400]
        log(f"poll {i}: status={status} url={url} err={err}")
        if url or status in TERMINAL:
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
    if not url or not is_cloudflare_public_url(url):
        log(f"NO_CLOUDFLARE_PUBLIC_URL (got {url!r})")
        return 2

    log(f"=== CLOUDFLARE PUBLIC HTTPS TEST === {url}")
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode(errors="replace")
            log(f"public_status {resp.status}")
            log(body[:1000])
            pathlib.Path("/tmp/do_public_url.txt").write_text(url)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            log(
                f"public_status {e.code} "
                "(Cloudflare/application auth — open URL in browser if prompted)"
            )
            pathlib.Path("/tmp/do_public_url.txt").write_text(url)
        else:
            log(f"public_curl_failed HTTP {e.code}")
            pathlib.Path("/tmp/do_public_url.txt").write_text(url)
            return 3
    except Exception as e:
        log(f"public_curl_failed {e}")
        pathlib.Path("/tmp/do_public_url.txt").write_text(url)
        return 3

    log(f"SUCCESS public_url={url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
