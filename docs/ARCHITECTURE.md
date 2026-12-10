# Code overview

| Component | Responsibility |
| --- | --- |
| `system-monitor.py` | Interactive terminal dashboard installed as linux-system-monitor. |
| `linux_system_monitor_collect.py`, `linux_system_monitor_nvidia.py` | Shared sensors and GPU sampling. Each sample discovers HP firmware cooling channels exposed by hwmon so later driver activation is visible. The CPU temperature reader selects physical and control readings for each hwmon device on every sample. Alerts, both dashboards, history and metrics consume that selection. NVIDIA devices are tracked by UUID. |
| `linux-system-monitor-helper.py` | Privileged telemetry collector. Validates the explicit SMART drive allowlist. Serves sampled state through runtime files. |
| `linux-system-monitor-web.py` | Unprivileged loopback HTTP service, sampling, SQLite history tiers, static assets and telemetry API. |
| `monitor_prometheus.py` | Renders one completed sampler snapshot for Prometheus. Scrapes read cached measurements and report their freshness. |
| `monitor_auth.py` | Single administrator account. SQLite stores scrypt password verifiers, registered public-key credentials and token hashes. Sessions and WebAuthn challenges are bounded, short-lived process state. Yubico python-fido2 verifies challenge, exact origin, RP ID, user verification and the assertion signature. |
| `web/` | Dashboard, account pages and the machine-readable API contract. Browser calls are relative to the configured path. |
| `linux-system-monitor-alerts.py`, `backup/` | Threshold alerts, optional email and a separately enabled backup timer. |
| `monitor_access*.py` | Root-only provisioning, certificate discovery, proxy configuration ownership, HTTPS identity and access checks, and reconciliation after reloads. A scoped health proof is independent of administrator credentials. |
| `monitor_hook_queue.py`, `monitor_webhook.py` | Persist independent alert occurrences and ordered deliveries through SQLite. The alerts and notify units enqueue events. A separate service identity reads its systemd credential and performs the POST. The web service reads sanitized runtime status. |
| `monitor_dns.py` | Certbot authorization and cleanup hooks. Creates one Cloudflare TXT record, confirms the exact value externally and cleans up the record it created. |
| `packaging/`, `build-deb.py` | Debian metadata, configuration wizard, lifecycle, explicit install manifest and signed APT publication. |

The backend binds to loopback. Managed proxy requests carry a forced marker header, and the root-owned endpoint configuration pins the WebAuthn origin and cookie path. The dashboard service receives a systemd credential for setup and health verification. Cloudflare credentials and signing keys are separate from the dashboard account. Systemd isolates the web service from arbitrary writes and devices.
