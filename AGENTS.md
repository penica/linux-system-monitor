# Linux System Monitor
The project owns the installable system monitor, its terminal and web interfaces, telemetry helper, alerts, HTTPS setup and optional backup. Keep machine-specific information, credentials, history and production configurations outside the repository.

Use Semantic Versioning 2.0.0. Version tags use vMAJOR.MINOR.PATCH. Ubuntu package versions append a Debian packaging revision. Keep the release, package metadata, installation instructions and checksums consistent.

The web service runs unprivileged on loopback. Managed HTTPS uses an administrator-claimed account with a user-selected password and optional FIDO2 passkeys. Preserve the client-network restrictions and the standalone local dashboard. Use an established WebAuthn verifier. Check both upgrade and first-time setup and protect the final usable sign-in method.

The piped bootstrap uses the controlling terminal for package prompts when available and leaves terminal input to package prompts by disabling APT’s nested terminal and input flush for those installs. Exercise this path with sudo and a real terminal as part of lifecycle CI.

Run the checks in CONTRIBUTING.md before release. All package lifecycle jobs must pass before publishing. Publish the tested .deb and SHA256SUMS as GitHub Release assets. Keep the public README, operations guide and code description current.

Use the coder pane for integration and releases, the designer pane for assigned UI work, and the planner pane for advice on the roadmap and future features. Record inter-pane requests and replies in the private coordination log. Keep the public changelog, dashboard version and API documentation aligned with the release.

For expansion requests, consult the planning-only pane, record the agreed scope and acceptance criteria, then implement and verify the feature in the same assignment.

Use linux-system-monitor for installed files, users, services and documentation. Use linux_system_monitor for the series-label metric and preserve the sysmon_* families. Publish compatible releases to signed stable and v3 indexes. Existing fleet installations must upgrade through ordinary APT, including those with the older exact-version transition package. Verify data, login, proxy and TLS continuity and retain root ownership of webhook configuration. Check the scrape fixtures with promtool.

Webhook producers and email are independent. Keep destination credentials with the dedicated sender. Preserve event IDs across retries, confirmation and resolution semantics, and the public payload and redacted status contracts. Exercise deliveries only against local receivers during automated tests.

CPU thermal consumers share the hwmon selector. Preserve measured package/die series separately from AMD fan-control readings. Show whether an alert is active beside a control-only CPU reading. Test single-device, multi-device, control-only and missing-sensor behavior through the status, alert and metrics paths.

For firmware cooling, match the HP numeric WMI interface on install, upgrade and boot. Honor module blacklists and avoid probing unrelated hardware. Keep hardware detection in the host packaging and read sensor values through unprivileged hwmon.

## Child DOX Index

The root owns the application, packaging, tests and documentation.
