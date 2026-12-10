# Changelog

Versions follow Semantic Versioning 2.0.0. Debian packaging revisions follow the upstream version after a hyphen.

## 3.0.2

- Activate HP firmware cooling sensors on supported machines during package installation, upgrade and boot. Both dashboards pick up sensors that appear while the monitor is running. Install kmod as a dependency and recommend lm-sensors for diagnostics.

## 3.0.1

- Existing stable installations upgrade from 2.x with ordinary APT and retain history, account credentials, proxy ownership and TLS renewal paths. The final 2.3.2 compatibility package lifts the old exact-version dependency. The v3 suite continues to receive releases.

- Fixed the online installer leaving APT suspended during a piped installation under sudo when APT flushed input or restored the terminal. The fix also covers installation of the GnuPG prerequisite.

## 3.0.0

- Standardized the CLI, services, filesystem paths, web interface, proxy configuration and Debian package on Linux System Monitor.
- The series-label gauge on `/metrics` is now `linux_system_monitor`. Existing read-only tokens still work after transfer. Sign in again after migration.
- Filesystem monitoring now considers all eligible local and network mounts, including mount points previously excluded on the original installation.
- Added a signed `v3` APT suite and an offline transfer for 2.x data. Existing subscriptions remain on `stable`. [Major upgrade guide](docs/UPGRADE.md)

## 2.3.1

- Show the CPU temperature alert state next to the fan-control reading on Tctl-only hosts, including how to enable the alert in Settings.

## 2.3.0

- Added AMD k10temp die, CCD and fan-control measurements to both dashboards, history and Prometheus. Tctl-only alerts have a separate, opt-in threshold.
- Fixed multi-package Intel readings. The dashboard, history and measured-temperature alerts now agree on the hottest package. CPU thermal colours in the terminal respect the configured thresholds.

## 2.2.0

- Added opt-in webhook delivery for confirmed alerts, reminders, resolutions, weekly heartbeat and systemd unit failures.
- Added a persistent retry queue, root configuration and test commands, and delivery health in the Alerts view and status API.

## 2.1.0

- Added `metrics/prometheus` for fleet scrapers. It reports freshness, collector status, CPU, memory, pressure, ECC, Intel and NVIDIA GPUs, filesystem space and network byte counters.
- Added a token-authenticated scrape example, alert rules and a stable 2.x metric contract. Existing `metrics` scrapes keep their names and labels.

## 2.0.1

- Normalize the Debian package build umask and compatibility package root mode. Builds from different shell umasks now produce identical release assets.

## 2.0.0

The 2.0 package is named `linux-system-monitor`. A transitional Debian package preserves upgrades from the previous name and existing machines retain their configuration and data paths.

- First public Apache-2.0 release with versioned GitHub assets and a signed APT repository.
- **Breaking:** managed HTTPS replaces Basic Auth with an HTML setup/sign-in page and secure sessions. Existing generated passwords serve as first-time setup codes. Automated readers migrate to bearer tokens.
- Added user-selected passwords, browser password changes, passkey enrollment and removal, verified passkey-only sign-in and token revocation.
- Added visible application version, version API, API reference and OpenAPI 3.1 contract.
- Added explicit Let's Encrypt HTTP-01 and Cloudflare DNS-01 choices, contact and consent collection, external TXT verification and renewal hooks.

## 1.1.0 — previous local distribution

- Added optional managed HTTPS installation for Nginx and Caddy, existing certificate discovery and route verification.

## 1.0.0 — previous local distribution

- Packaged the terminal and web dashboards, telemetry helper, alerts, optional backups and Intel/NVIDIA monitoring for Ubuntu.
