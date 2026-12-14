# Direct-Origin Endpoint Controller — Ops Runbook (P0)

## Architecture

```text
Client → Cloudflare (exact A/AAAA per ep-*) → VM:443 Host Caddy → container
```

Control plane: dstack server + PostgreSQL. Data path does **not** include the laptop/server.

## Prerequisites

1. PostgreSQL 16 (laptop Docker):

```bash
docker compose -f docker-compose.direct-origin-dev.yml up -d
```

2. `.env` (see `.env.example`):

```bash
DSTACK_DATABASE_URL=postgresql+asyncpg://dstack:dstack@127.0.0.1:5432/dstack
DSTACK_DIRECT_ORIGINS_ENABLED=1
DSTACK_DIRECT_ORIGIN_DOMAIN=winsli.com
DSTACK_CF_ZONE_ID=...
DSTACK_CF_API_TOKEN=...   # Zone DNS Edit + SSL and Certificates Edit + Zone Settings Edit
# DSTACK_DIRECT_ORIGIN_DNS_SOFT_LIMIT=150
# DSTACK_DIRECT_ORIGIN_TUNNEL_PORT_START=19000
# DSTACK_DIRECT_ORIGIN_TUNNEL_PORT_END=19999
```

3. SQLite is **rejected** for allocate/bind Direct-Origin APIs.

## Machines API (autonomous host onboarding)

Prefer this over laptop SSH / `prepare_node.sh` for production BYO VMs.

Base path: `/api/project/{project}/direct_origin/machines`

| Method | Path | Behavior |
|--------|------|----------|
| `POST` | `/` | Save IP + SSH user + PEM. `save_only=true` → DB only. `save_only=false` → also SSH probe. Returns `machine_id`. |
| `POST` | `/{machine_id}/connect` | SSH probe using stored PEM; refresh control tunnel if already prepared. |
| `POST` | `/{machine_id}/prepare` | Install Docker, Caddy, Origin CA, host-agent; open server SSH local-forward to `127.0.0.1:7420`; set zone SSL to **strict**. If the CF token cannot create Origin CA (needs SSL and Certificates Edit), reuses existing `/etc/caddy/certs/origin.{pem,key}` on the host. |
| `GET` | `/`, `/{machine_id}` | Status (`saved` / `ssh_ok` / `ready` / …). **Never returns PEM.** |
| `DELETE` | `/{machine_id}` | Drop row + close control tunnel. |

Example:

```bash
# 1) Save credentials only
curl -sS -X POST "$DSTACK_URL/api/project/main/direct_origin/machines" \
  -H "Authorization: Bearer $DSTACK_TOKEN" -H "Content-Type: application/json" \
  -d "{\"ip\":\"1.2.3.4\",\"ssh_user\":\"root\",\"ssh_private_key\":$(jq -Rs . < e2e.pem),\"save_only\":true}"

# 2) Probe SSH
curl -sS -X POST "$DSTACK_URL/api/project/main/direct_origin/machines/$MACHINE_ID/connect" \
  -H "Authorization: Bearer $DSTACK_TOKEN"

# 3) Full prepare (Docker/Caddy/agent/TLS + control tunnel)
curl -sS -X POST "$DSTACK_URL/api/project/main/direct_origin/machines/$MACHINE_ID/prepare" \
  -H "Authorization: Bearer $DSTACK_TOKEN"
```

After `prepare`, the server reaches host-agent via an **in-process SSH local-forward** (no laptop `ssh -L`). Deploy / public URL allocation remains a **separate** API that targets a `ready` machine.

## Deploy profiles, preflight, deploy, and kill

Profiles store the **same YAML as `dstack apply -f`** (for `image` / `port`) plus a preflight script (DB + local artifact store under `SERVER_DIR_PATH/direct_origin_artifacts`).

Deploy starts a **host-agent-managed Docker container** on the chosen machine (unique loopback publish port in `18080–18999`), allocates a unique exact Cloudflare hostname, upserts Host Caddy, and activates DNS. This does **not** use fleet `blocks` / `runs.apply_plan`, so **multiple containers can run concurrently on one VM**, each with its own `public_url`.

Kill stops the managed container and immediately tears down host route + Cloudflare DNS.

Base: `/api/project/{project}/direct_origin`

| Method | Path | Behavior |
|--------|------|----------|
| `POST` | `/deploy_profiles` | Create/update named profile: `apply_yaml` (required, `type: service`) + `preflight_script`. Image/port derived from YAML. |
| `GET` | `/deploy_profiles`, `/deploy_profiles/{id}` | List/get (includes `apply_yaml` + script text). |
| `DELETE` | `/deploy_profiles/{id}` | Delete profile + artifact file. |
| `POST` | `/deployments` | Body: `{profile_id, machine_id, run_name?}`. Returns immediately with `status=pending` and starts a **background** job (preflight → allocate URL → host-agent `containers/start` → Caddy + CF). |
| `GET` | `/deployments`, `/deployments/{id}`, `/deployments/{id}/logs` | **Poll** status from DB (`pending` → `preflight` → `deploying` → `active` / `failed`). Includes `public_url`, `hostname`, `host_port`, `container_id` when active. |
| `POST` | `/deployments/{id}/kill` | Stop container via host-agent + `force_release` + immediate `teardown_endpoint_infra` (Caddy route + CF DNS). |

Requirements:

- Machine must be `ready` (Machines `/prepare`) with control tunnel `up` (ensured on deploy create).
- Fleet link is **not** required for Deploy API packing.
- Use distinct `run_name` values (e.g. `whoami-a` / `whoami-b` / `whoami-c`) so container names stay unique.
- Preflight non-zero exit **blocks** container start; logs are stored.

Example:

```bash
# Save profile with the same YAML you would `dstack apply -f`
APPLY_YAML=$(jq -Rs . < ../e2e/service-whoami-e2e.dstack.yml)
curl -sS -X POST "$DSTACK_URL/api/project/main/direct_origin/deploy_profiles" \
  -H "Authorization: Bearer $DSTACK_TOKEN" -H "Content-Type: application/json" \
  -d "{\"name\":\"whoami\",\"apply_yaml\":$APPLY_YAML,\"preflight_script\":\"#!/bin/bash\\nset -euo pipefail\\necho ok\\n\"}"

# Start async deploy (returns pending immediately)
curl -sS -X POST "$DSTACK_URL/api/project/main/direct_origin/deployments" \
  -H "Authorization: Bearer $DSTACK_TOKEN" -H "Content-Type: application/json" \
  -d "{\"profile_id\":\"$PROFILE_ID\",\"machine_id\":\"$MACHINE_ID\"}"

# Poll until active / failed (reads DB; background job updates status)
curl -sS "$DSTACK_URL/api/project/main/direct_origin/deployments/$DEPLOYMENT_ID" \
  -H "Authorization: Bearer $DSTACK_TOKEN"

# Kill + free DNS
curl -sS -X POST "$DSTACK_URL/api/project/main/direct_origin/deployments/$DEPLOYMENT_ID/kill" \
  -H "Authorization: Bearer $DSTACK_TOKEN"
```

## Host prep (manual / E2E fallback)

```bash
../e2e/prepare_node.sh   # Docker, Caddy dirs, whoami image (offline debug)
```

Manual Origin CA paths (if not using `/prepare`):

```text
/etc/caddy/certs/origin.pem
/etc/caddy/certs/origin.key
```

Cloudflare SSL/TLS mode: **Full (strict)** (also set by `/prepare` via API).

SSH fleets: when `DSTACK_DIRECT_ORIGINS_ENABLED` is set, fleet SSH deploy installs host-agent (failure fails the deploy). Cloud user-data includes the same install commands when that env is present at provision time.

## Service YAML

```yaml
type: service
gateway: false
direct_endpoints:
  enabled: true
  mode: per-replica
  domain: winsli.com
  auth:
    mode: application
```

Do **not** set both `endpoints:` and `direct_endpoints:`. Regenerate E2E configs with `e2e/generate_configs.sh` (emits `direct_endpoints` only).

## Activation order

1. Bind private target + host route via agent  
2. Create/update exact Cloudflare A record (store `cloudflare_record_id`)  
3. Public HTTPS verify  
4. State → `ACTIVE`

## Offline traffic (FR-030)

With routes + DNS already active, **stop the dstack server**. `curl https://ep-….winsli.com/` must still succeed (CF → Caddy → container).

## Security checklist

- Host agent binds **127.0.0.1** only; optional `DSTACK_HOST_AGENT_TOKEN`
- Caddy admin on `127.0.0.1:2019`
- Cloudflare API token stays on the **server**, never on hosts
- Agent rejects non-private upstreams when owned-container labels are present
- Generation + `route_revision` fencing on route ACK / DNS mutate

## Health / recovery

| Check | Default interval |
|-------|------------------|
| Local via agent | 30s |
| Public HTTPS | 60s |
| Failure threshold → `RECOVERING` | 3 |

Recovery **never releases** hostname ownership. History retained 7 days (`direct_endpoint_health_history`).

## APIs

**Machines** under `/api/project/{project}/direct_origin/machines` — see above.

**Endpoints** under `/api/project/{project}/direct_endpoints/`:

`allocate`, `bind`, `get`, `list`, `release`, `force_release`, `reconcile`, `health/current`, `health/history`, `transfer`

## Acceptance (HTTP subset)

See `docs/DIRECT_ORIGIN_ACCEPTANCE.md`.
