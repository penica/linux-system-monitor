# HTTP API

A local-only installation serves the read API on loopback. Once a managed HTTPS endpoint exists, the backend requires a signed-in session or a read-only bearer token on both the proxy and loopback paths. `GET api/version` remains public.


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
| GET `api/version` | Public application version. Example: `{"version":"3.0.0"}`. |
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

## CPU temperature readings

All temperatures are degrees Celsius. The headline identifies its driver (`cpu.temp_source`), device (`cpu.temp_package`), kind (`package`, `die`, `control` or null) and exact kernel label (`cpu.temp_label`). On a multi-device host, `cpu.pkg_temp` is the maximum of the physical readings selected for each device. The terminal, General view, CPU detail and temperature alerts use the same selection.

| Field in `cpu` | Selection |
| --- | --- |
| `pkg_temp` | Intel package, or AMD Tdie when available. On an AMD device without Tdie, use its hottest readable Tccd. Null on a control-only host. |
| `control_temp` | Highest AMD Tctl reading on its fan-control scale. Null when unavailable. |
| `core_temp_max` | Hottest readable Intel core across all packages. |
| `packages[]` | One record per supported hwmon device. Each has `id`, `source`, `kind`, `label`, `temp` (physical only), `control_temp` and `ccd_max`. Missing readings are null. Intel package IDs come from “Package id N” when present. AMD IDs use the backing PCI address. These identify sensor devices. |

For a device with Tctl 92, Tdie 72 and Tccd1 81, the API reports `pkg_temp: 72`, `control_temp: 92` and per-device `ccd_max: 81`. The series `cpu.temp` keeps physical-temperature history. A control-only host records `cpu.tctl` and leaves gaps in `cpu.temp`. Historical data from earlier versions retains its original meaning.

The `temp:cpu` alert uses `cpu_temp_alert` (default 95 °C). On hosts with only Tctl, set `cpu_control_temp_alert` in Settings to enable the independent `temp:cpu_control` alert. Its default is 0 (off). Physical readings take precedence for alerting whenever available. Choose thresholds appropriate for the processor and its cooling configuration. [Linux k10temp driver](https://docs.kernel.org/hwmon/k10temp.html) · [Linux coretemp driver](https://docs.kernel.org/hwmon/coretemp.html)
