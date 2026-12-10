# Linux System Monitor

A terminal and web dashboard for Linux servers and workstations across a fleet. Each machine hosts its own dashboard. Monitor CPU, memory, processes, disks, network interfaces, systemd services, Intel Xe GPUs and NVIDIA GPUs. The dashboard keeps historical measurements and can send alerts through a local mail server or an optional webhook.

The CPU view includes every Intel `coretemp` package and AMD `k10temp` device. It identifies the hottest measured package or die and displays AMD fan-control readings separately. [CPU temperature fields and alerts](docs/API.md#cpu-temperature-readings)

On supported HP systems, the Cooling tab shows firmware fan speeds and temperature readings. The package activates the driver during installation, upgrade and boot. [Cooling diagnostics](docs/INSTALL.md#chassis-fans-and-ambient-temperature)

## Install on Ubuntu 26.04 LTS

On amd64 or arm64, run the following command on the server. It installs the project’s scoped APT signing key and repository, then starts the package installer.

```sh
curl -fsSL https://raw.githubusercontent.com/penica/linux-system-monitor/main/install.sh | sudo sh
```

Installed 2.x and 3.x systems receive updates through APT. The first 2.x upgrade briefly stops collection while it copies the existing history and accounts.

```sh
sudo apt update
sudo apt upgrade
```

For a one-time installation, download the versioned Debian package and SHA256SUMS from the release, check its hash and install the local file. The bootstrap command above also enrolls existing local-package installations in updates. [Latest release and downloads](https://github.com/penica/linux-system-monitor/releases/latest) · [Manual source enrollment and fingerprint](docs/INSTALL.md)

## Open the monitor

- **Terminal:** run `linux-system-monitor`.
- **Local-only dashboard:** open `http://127.0.0.1:8098/`.
- **HTTPS dashboard:** choose **Yes** when the installer offers web access. It lists existing sites, detects Nginx or Caddy and offers to install or start your choice when needed. Enter a URL such as `https://workstation.example.org/monitor/` and the client networks that may access it.
- **Certificates:** reuse a matching certificate, supply PEM files, request Let's Encrypt over HTTP-01, or use Cloudflare DNS-01 for a private or split-DNS host. DNS-01 checks public TXT visibility with independent external resolvers.
- **First login:** open the HTTPS URL. Run `sudo linux-system-monitor-setup setup-code` on the server and enter the code to choose your own password. In **Settings → Manage sign-in, passkeys and API tokens**, register a platform passkey or hardware FIDO2 key. Sign in with a passkey once to enable passwordless-only access.
- **Existing 2.x servers** keep their APT source and existing HTTPS URL. The [upgrade guide](docs/UPGRADE.md) covers verification, recovery and moving to another machine.

Check deployment with `sudo linux-system-monitor-setup status`. Change HTTPS settings with `sudo dpkg-reconfigure linux-system-monitor`.

## Documentation

| Guide | Contents |
| --- | --- |
| [Installation and operations](docs/INSTALL.md) | Requirements, files, proxy and ACME setup, credential recovery, backups, upgrades and removal |
| [API reference](docs/API.md) · [OpenAPI 3.1](web/openapi.json) | Endpoints, authentication, examples, units and errors |
| [Alert webhooks](docs/WEBHOOK.md) | Configure a receiver, test delivery and track alert resolution |
| [Prometheus integration](docs/PROMETHEUS.md) | Fleet scrape setup, metric names, units, labels and alert rules |
| [Code overview](docs/ARCHITECTURE.md) | Services, privilege boundaries and data flow |
| [Contributing](CONTRIBUTING.md) | Development, testing and release process |
| [Changelog](CHANGELOG.md) · [Roadmap](ROADMAP.md) | Released changes and planned validation |

Licensed under [Apache-2.0](LICENSE).
