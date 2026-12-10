# HTTP API

Use the full configured HTTPS base URL including its path and trailing slash. The OpenAPI 3.1 contract is available at `openapi.json` relative to that URL. The local loopback origin exposes telemetry for local users. The managed HTTPS route enforces the configured client networks and requires a session or read-only token for telemetry.

Create a token in **Settings → Manage sign-in, passkeys and API tokens**. Copy its value once and store it as a secret. Revoking the token takes effect on its next request. To query from an interactive Bash terminal without putting the secret in shell history or the curl process arguments:

```bash
read -rsp 'Monitor API token: ' MONITOR_TOKEN; echo
BASE=https://workstation.example.org/monitor
printf 'Authorization: Bearer %s\n' "$MONITOR_TOKEN" | curl -fsS -H @- "$BASE/api/status"
unset MONITOR_TOKEN
```

| Request | Response |
| --- | --- |
| GET `api/version` | Public application version. Example: `{"version":"2.2.0"}`. |
| GET `api/status` | Live snapshot including host, epoch time, CPU, memory, GPUs, filesystems, disks, cooling, services and alerts. During startup it can return `{"starting":true}`. Missing sensor readings can be null. |
| GET `api/series` | Map of series names to current numeric readings. Use the returned names for history. |
| GET `api/history?series=cpu.total,mem.used&range=3600` | Fields `start`, `end`, `step`, `tier` and `series`. Each series contains triples of Unix time in seconds, average and maximum. Unknown series are empty. Up to 24 series per call, at most 600 target buckets per series. |
| GET `api/events?range=3600` | Event objects with `ts`, `kind`, `key` and `message`. The time range for history and events is seconds, clamped to 60–31536000. |
| GET `api/config` | Threshold definitions with key, display label, unit, limits and defaults, plus current values. |
| POST `api/config` | Browser administrator session required. Send a JSON object of threshold keys to numbers, the configured HTTPS Origin, and `X-Monitor-Client: web`. The response contains the merged values and a change summary. Validation errors return 400. |
| GET `metrics` | Legacy exposition with one series label per available reading. |
| GET `metrics/prometheus` | Prometheus metric families in base units, including sample freshness and collector state. See the [scrape configuration and metric reference](PROMETHEUS.md). |

Once sampling starts, `api/status` includes `alerts.webhook` with configured, enabled, sender_active, loaded_at, pending, dropped, last_success, last_failure, failing_since and last_error. Times are Unix seconds or null. Receiver credentials and URL are private. The [webhook guide](WEBHOOK.md) documents the outgoing event schema, headers, retry and deduplication contract.

The browser uses `auth/state`, `auth/setup`, `auth/login` and `auth/logout`. WebAuthn uses the paired `login-begin`/`login-finish` and `register-begin`/`register-finish` endpoints. Preserve cookies between begin and finish. The browser supplies the public-key credential response. Challenges expire after two minutes. Account changes require a session established in the last five minutes. Sessions expire after 12 hours or a service restart. Password changes and passkey removal invalidate prior sessions. The OpenAPI file lists request bodies for password, passkey and token management. Read-only tokens authorize telemetry and metrics only.

HTTP 401 means credentials are needed. HTTP 403 can indicate a disallowed network, wrong browser Origin or required fresh sign-in. HTTP 409 means the proposed change conflicts with account state. HTTP 429 means to wait before retrying.
