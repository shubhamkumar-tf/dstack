# Whoami triple (one machine, three public URLs)

Use three profiles / deployments against the **same** Direct-Origin machine.
The Deploy API starts host-agent containers on distinct loopback ports and assigns
one exact `ep-*` URL each. Fleet `blocks` do **not** limit concurrency for this path.

YAMLs (`whoami-a|b|c.dstack.yml`) supply `image` + `port` for the profile `apply_yaml`.

```bash
# Create three profiles (same image/port YAML, distinct names)
# Then deploy with distinct run_name values:

curl -sS -X POST "$DSTACK_URL/api/project/$PROJECT/direct_origin/deployments" \
  -H "Authorization: Bearer $DSTACK_TOKEN" -H "Content-Type: application/json" \
  -d "{\"profile_id\":\"$PROFILE_A\",\"machine_id\":\"$MACHINE_ID\",\"run_name\":\"whoami-a\"}"

curl -sS -X POST "$DSTACK_URL/api/project/$PROJECT/direct_origin/deployments" \
  -H "Authorization: Bearer $DSTACK_TOKEN" -H "Content-Type: application/json" \
  -d "{\"profile_id\":\"$PROFILE_B\",\"machine_id\":\"$MACHINE_ID\",\"run_name\":\"whoami-b\"}"

curl -sS -X POST "$DSTACK_URL/api/project/$PROJECT/direct_origin/deployments" \
  -H "Authorization: Bearer $DSTACK_TOKEN" -H "Content-Type: application/json" \
  -d "{\"profile_id\":\"$PROFILE_C\",\"machine_id\":\"$MACHINE_ID\",\"run_name\":\"whoami-c\"}"
```

Poll each deployment until `status=active` and note three different `public_url` values.
Kill each deployment to free its container, Caddy route, and Cloudflare DNS record.
