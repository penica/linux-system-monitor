# Installation and operations

## Requirements and installation

Ubuntu Server 26.04 LTS on amd64 or arm64, systemd and APT are the supported baseline. The Universe component supplies python3-fido2 2.x and Caddy. The APT archive serves amd64 and arm64. Release rehearsals run on amd64; sensor availability on arm64 depends on the kernel and hardware. GPU drivers remain optional. Install the matching vendor driver separately for GPU telemetry. The package uses the host’s existing NVIDIA `nvidia-smi` or Intel Xe interfaces.

The one-line installer enrolls the signed stable repository and installs the package:

```sh
curl -fsSL https://raw.githubusercontent.com/penica/linux-system-monitor/main/install.sh | sudo sh
```

To review it first, download the script with `curl -fsSLo install-monitor.sh https://raw.githubusercontent.com/penica/linux-system-monitor/main/install.sh`, inspect it, and run `sudo sh install-monitor.sh`. The archive primary key fingerprint is **8AD1 D5E7 A650 B6AB 1BF4 AD2C 9BA2 D525 1C1F A41D**. The installer verifies that fingerprint, places the key at `/etc/apt/keyrings/linux-system-monitor.asc`, and writes `/etc/apt/sources.list.d/linux-system-monitor.sources` with a repository-specific Signed-By field. The signed stable archive is published on the project's apt branch. Check `apt-cache policy linux-system-monitor` for the installed and candidate versions.

For a standalone installation:

```sh
release=https://github.com/penica/linux-system-monitor/releases/download/v2.3.1
curl -fLO "$release/linux-system-monitor_2.3.1-1_all.deb"
curl -fLO "$release/SHA256SUMS"
sha256sum --check --ignore-missing SHA256SUMS
sudo apt install ./linux-system-monitor_2.3.1-1_all.deb
```

The checksum list covers both the primary package and the legacy transition package. For an offline upgrade from 1.1, download the matching hp-z4-monitor transition .deb as well, verify both files and pass both paths to apt install. Enroll the signed repository for ongoing updates, then use `sudo apt update && sudo apt upgrade`. Normal system update scheduling controls when an upgrade is installed. No separate updater daemon is required.

## HTTPS wizard

1. Choose **Yes** to publish the dashboard. Unattended installs default to loopback. The wizard shows existing sites and which proxy owns ports 80/443. Choose the active proxy, or select Nginx or Caddy and approve installing/starting it. A conflicting listener stops setup. Optional packages install after the original APT transaction releases its lock.
2. Enter the complete URL with the path, for example `https://workstation.example.org/monitor/`. Configure DNS for your clients. Enter your management LAN/VPN CIDRs. Loopback is retained for verification.
3. Review the certificate check. It verifies validity dates, DNS SANs and the public/private key match. A wildcard covers one label. Select **existing** to reuse a discovered certificate or **files** to supply PEM fullchain and key paths. Use the ACME choices below for a new certificate.
4. Check `sudo linux-system-monitor-setup status`. **ready** means the sign-in page, protected API, trusted TLS hostname and backend identity were verified. The timer restores owned Caddy routes after reload and reloads renewed PEM certificates. For failures use `sudo journalctl -u hp-z4-monitor-access.service`, then `sudo linux-system-monitor-setup apply` to retry immediately. Change choices with `sudo dpkg-reconfigure linux-system-monitor`.

### Let's Encrypt HTTP-01

Choose **letsencrypt-http**, enter the account contact email, review the subscriber agreement and approve issuance. Public A and any AAAA records must lead to the server. Allow inbound TCP/80 for validation and TCP/443 for clients, plus outbound HTTPS to the CA. Nginx uses Certbot with its Nginx plugin and scheduled renewal. Caddy uses its own ACME issuer and certificate storage with a policy limited to the requested hostname. This flow requests a certificate for the selected hostname. **automatic** also supports an existing Caddy issuer configuration. [Let's Encrypt challenges](https://letsencrypt.org/docs/challenge-types/) · [Subscriber agreement](https://letsencrypt.org/repository/)

### Cloudflare DNS-01 and external confirmation

Choose **cloudflare-dns** for private, split-DNS or externally unreachable hosts. Supply the Let's Encrypt email and consent, the public Cloudflare zone that owns the challenge target, and at least two external recursive resolver addresses. The defaults are 1.1.1.1 and 8.8.8.8. All selected resolvers must be reachable over DNS. The host needs outbound HTTPS to Cloudflare and Let's Encrypt. The dashboard can stay on a private address.

Create a Cloudflare API token limited to that zone with **Zone → Zone → Read** and **Zone → DNS → Edit**. Select **scoped-token** and enter it at the masked prompt. The optional **global-key** choice requires the Cloudflare account email and its Global API Key. The wizard clears the debconf password value and stores the credential under `/etc/hp-z4-monitor-acme/<hostname>.json` with root-only access. Reconfigure to rotate it. Keep credentials outside source control, logs and support tickets. [Cloudflare token permissions](https://developers.cloudflare.com/fundamentals/api/reference/permissions/)

Certbot creates a dedicated lineage named `hp-z4-monitor-<hostname>`. The authorization hook resolves any public challenge CNAME, checks the target zone, creates one TXT record and waits up to ten minutes for the exact value at **every** configured external resolver. The cleanup hook verifies the record identity and value before deleting it. Renewal reuses the saved hooks and configuration. Run `sudo certbot renew --cert-name hp-z4-monitor-<hostname> --dry-run` to exercise staging issuance against your own zone. The timer reconciles the renewed certificate. Native Caddy receives restricted-readable copies. Host-network Docker Caddy needs its local admin API and a persistent writable /data mount when newly issued files are outside existing mounts.

## Account, browser and recovery

Open the managed HTTPS URL directly. The first operator obtains the claim code with `sudo linux-system-monitor-setup setup-code`, then chooses a password of 12–256 characters. On upgrade from 1.1 the previous generated password is also the claim code. After claim, it cannot sign in. The single administrator manages thresholds, passkeys and API readers. WebAuthn credentials belong to the HTTPS hostname. Turn password sign-in on before moving to another hostname.

In Settings open **Manage sign-in, passkeys and API tokens**. Register a passkey, sign out, test passkey sign-in, then turn off password access if desired. Synced platform passkeys and user-verifying FIDO2 security keys use the same flow. Account changes require a recent login. If a browser cannot use an authenticator it can still use the configured password. For passwordless-only use, enroll a second independent passkey for recovery.

If all methods are lost, run the following on the server as root. This archives the old authentication database and starts fresh enrollment. It revokes old API tokens and registrations and preserves metrics history:

```sh
sudo systemctl stop hp-z4-monitor-web
sudo sh -ec 'umask 077; d=$(mktemp -d /root/hp-z4-monitor-account.XXXXXXXX); mv /var/lib/hp-z4-monitor-web/account.sqlite3 "$d/"; echo "$d"'
sudo systemctl start hp-z4-monitor-web
sudo linux-system-monitor-setup setup-code
```

## Files and services

| Location | Purpose |
| --- | --- |
| /usr/lib/hp-z4-monitor, /usr/share/hp-z4-monitor/web | Packaged runtime and UI assets. |
| /etc/hp-z4-monitor-system | Service watch list, SMART allowlist, backup settings, and root-generated public endpoint metadata. |
| /etc/hp-z4-monitor/thresholds.json | Validated thresholds writable by the web service. |
| /etc/hp-z4-monitor-web | Root-owned setup/health secret and legacy authenticated Nginx include. |
| /etc/default/hp-z4-monitor | Optional alert sender and recipient; configure a sendmail-compatible relay. |
| /var/lib/hp-z4-monitor-web | History and private account database. Secure any backups of both. |
| /var/lib/hp-z4-monitor-access | Desired HTTPS configuration, ownership journal and last deployment status. |
| /run/hp-z4-monitor | Helper telemetry including NVIDIA samples. |

`hp-z4-monitor-helper.service`, `hp-z4-monitor-web.service` and `hp-z4-monitor-alerts.service` start on installation. SMART polling defaults to an empty list. Opt in using exact drive by-id, model and serial entries in drives.json. The web service runs unprivileged on 127.0.0.1:8098. Nginx scoped configuration uses /etc/nginx/hp-z4-monitor-managed.locations and, for new hosts, /etc/nginx/hp-z4-monitor-managed.site. A native or host-network Docker Caddy uses an ETag-guarded update to its local admin API at 127.0.0.1:2019. Keep this API reachable during route removal.

## Alert webhooks

Root can enable, test or disable an optional webhook with `linux-system-monitor-webhook`. The destination configuration belongs in `/etc/linux-system-monitor/webhook.json` with mode 0600. The durable delivery queue lives under `/var/lib/hp-z4-monitor-webhook/`. [Setup, rotation, delivery and recovery](WEBHOOK.md)

## Backup, restore and removal

Configure the exact NFS export, mount and backup user in /etc/hp-z4-monitor-system/backup.conf. Run `sudo systemctl start hp-z4-monitor-backup.service` and confirm a readable archive and restore before enabling `hp-z4-monitor-backup.timer`. The job verifies the mounted source and SHA-256 readback. The 14 latest archives are retained per hostname. Back up the account database, root web secret, ACME data, Cloudflare credentials and proxy configuration separately in protected storage. For a consistent account backup stop the web service or use SQLite's online backup API.

To restore, stop the monitor services, restore the history and account databases with hp-z4-monitor ownership and private permissions, restore the chosen configuration and secrets, and start the services. Verify a fresh sample, historical data and an authenticated HTTPS login. Retain the matching Debian package with your recovery materials. Existing source installations using units in /etc/systemd/system take precedence over packaged units in /usr/lib/systemd/system. Save and move the old units before converting, and check `systemctl show -p FragmentPath hp-z4-monitor-web`.

To remove only the HTTPS route select **No** in `sudo dpkg-reconfigure linux-system-monitor`. To remove the application use `sudo apt remove linux-system-monitor`. Purge also removes packaged configuration and the generated setup secret. Review retained state and ACME renewal material separately. To unsubscribe, remove the project's .sources file and keyring shown above, then run `sudo apt update`.

## Previous package name

The production package is `linux-system-monitor`. A small transitional `hp-z4-monitor` package lets APT move existing machines to the new package. Managed upgrades keep the existing systemd unit names, loopback port, configuration and data paths. Use `linux-system-monitor` and `sudo linux-system-monitor-setup status` on any machine. The original command names remain available.

On a dedicated host-network Docker Caddy, existing PEMs outside the container must be supplied through an appropriate read-only mount for **files** mode. For **cloudflare-dns**, the provisioner can stream the validated pair into a private, package-owned directory in the container’s /data volume. Cloudflare credentials stay on the host. Certbot DNS renewal keeps an independent executable hook at /var/lib/hp-z4-monitor-acme/dns-hook. To retire that certificate, review the lineage with `sudo certbot certificates`; remove the corresponding renewal and credentials only after confirming all consumers have moved.

## CPU temperature setup

The monitor discovers Linux `coretemp` (Intel) and `k10temp` (AMD) sensors automatically. Check the CPU view after installation. On an AMD host with only a Tctl reading, CPU temperature alerts are off by default. To enable them, open Settings and set **AMD Tctl alert on control-only hosts** above zero, in degrees on the fan-control scale. Set it back to zero to disable the alert. Both dashboards display the current alert state beside the reading. Virtual machines may expose no CPU sensor. [Sensor selection and API fields](API.md#cpu-temperature-readings)
