# Roadmap

## 3.0 fleet deployment

Use neutral service identities on Debian-based hosts. Release gates cover package contents, a fresh systemd install and ordinary fleet upgrades from both signed suites. Production cutovers require an operator to verify the existing TLS renewal and the same public sign-in origin. Hardware acceptance on additional physical hosts remains ongoing.


The public release series follows Semantic Versioning 2.0.0. The package version adds a Debian revision. Shipped changes belong in CHANGELOG.md.

## 2.0.0 release scope

| Area | Acceptance |
| --- | --- |
| Browser access | First visit lets the owner choose a password. Account settings support password changes, enrollment and removal of FIDO2 passkeys, and passkey-only access. Rehearse in Chromium and WebKit. |
| Automation | Publish the API contract, read-only bearer tokens and visible application version. Verify responses through the configured HTTPS path. |
| Deployment | Offer Nginx or Caddy when missing. Check existing certificates, collect ACME contact and consent, and offer HTTP-01 or Cloudflare DNS-01. Verify DNS-01 visibility using independent recursive resolvers and clean up the challenge record. |
| Distribution | Ship the Apache-2.0 source, installation and operations guides, architecture notes, contribution rules, changelog, versioned Debian package and SHA-256 checksum on GitHub. |

## Next validation milestones

- Exercise Safari on macOS and iOS with a platform passkey and a physical FIDO2 security key. Record browser and authenticator versions with the results.
- Run a complete ACME staging issuance and renewal against an operator-owned DNS zone, including a delegated challenge and a split-DNS installation. Record redacted results.
- Expand the package CI matrix to additional Debian-family releases once their packaged WebAuthn dependency and systemd service behavior pass the same checks.

## Distribution operations

Each version tag builds and tests the Debian package, publishes matching GitHub Release assets and updates the signed APT repository. CI exercises fresh installation, a signed upgrade from the previous package, retained history, removal and purge on separate systemd VMs. Validate the public bootstrap and update path as part of release acceptance.

## Fleet monitoring in 2.1.0

The compatible native scrape endpoint, sample freshness, collector state and core host and GPU metrics ship in 2.1.0. The operational examples and metric contract are in the [Prometheus guide](docs/PROMETHEUS.md).

## Alert delivery in 2.2.0

The opt-in generic webhook, independent queue, test command and operator-visible delivery status ship in 2.2.0. [Receiver contract](docs/WEBHOOK.md)

## CPU temperatures in 2.3.0

The shared CPU collector covers Intel coretemp packages and AMD k10temp devices. Synthetic fixtures cover die, CCD, control-only and multiple-device layouts. A comparison with `sensors` and an alert and recovery on real AMD hardware remain open.

## Candidate work after 2.3

| Priority | Candidate | Acceptance signal |
| --- | --- | --- |
| Next | More telemetry and API compatibility fixtures | Extend native metrics to disk and service health. Publish representative JSON responses and check compatibility across minor releases. |
| Next | Hardware coverage | Collect redacted AMD hardware evidence and investigate ARM and board sensors using identified sources. |
| Later | Receiver presets, signing and routing | Operators can select a compatible format and verify signatures for supported receivers. |
| Later | Sign-in audit and token lifecycle | Record redacted security events, expose token expiry/last use and verify revocation. |
| Later | Customizable general view | Operators can select summary measurements while detail tabs and accessible navigation remain available. |

These are planning proposals. Version commitments follow implementation and acceptance testing.
