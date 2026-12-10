# Roadmap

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

Each version tag builds and tests the Debian package, publishes matching GitHub Release assets and updates the signed APT repository. Validate a clean bootstrap and an APT upgrade from an earlier package as part of release acceptance.

## Fleet monitoring in 2.1.0

The compatible native scrape endpoint, sample freshness, collector state and core host and GPU metrics ship in 2.1.0. The operational examples and metric contract are in the [Prometheus guide](docs/PROMETHEUS.md).

## Candidate work after 2.1

| Priority | Candidate | Acceptance signal |
| --- | --- | --- |
| First | Package lifecycle CI | Boot a disposable systemd guest and test a fresh install, signed upgrade from the previous release, removal and purge. |
| Next | More telemetry and API compatibility fixtures | Extend native metrics to disk and service health. Publish representative JSON responses and check compatibility across minor releases. |
| Next | Hardware coverage | Capture AMD and ARM fixtures for optional temperature sensors. |
| Next | Useful alert destinations | An administrator can test a webhook and see delivery failures without losing local events. |
| Later | Sign-in audit and token lifecycle | Record redacted security events, expose token expiry/last use and verify revocation. |
| Later | Customizable general view | Operators can select summary measurements while detail tabs and accessible navigation remain available. |

These are planning proposals. Version commitments follow implementation and acceptance testing.
