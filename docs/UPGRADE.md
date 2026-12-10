# Upgrade Linux System Monitor

## Upgrade this server through APT

Starting with 3.0.1, a server on the project's signed `stable` or `v3` suite receives the current release through APT. Leave the existing source and signing key in place. Allow a brief monitoring interruption and enough free space for the retained snapshot plus the restored databases. Keep a recoverable system backup.

```sh
sudo apt update
apt-cache policy linux-system-monitor
sudo apt upgrade
dpkg-query -W linux-system-monitor
sudo linux-system-monitor-setup status
```

On an installed 2.x server, dpkg stops the monitor writers, checks SQLite snapshots, and restores them under the new service accounts. It preserves the password, passkeys, tokens, settings, webhook queue, thresholds, HTTPS origin and unit enablement. Sign in again at the existing URL. An installed compatibility package upgrades to 2.3.2-1 in the same transaction. The original databases and the root-only recovery snapshot under `/var/lib/linux-system-monitor-import.applied` remain available. On a managed server, verify existing sign-in, a historical sample, certificate renewal and your API token. The series-label gauge on `/metrics` changes to `linux_system_monitor`; the native `sysmon_*` names remain stable.

The proxy continues to own the same route, certificate and external configuration identifiers. Existing Certbot lineages, executable DNS hooks and scoped credential paths remain in place. Check renewal with `sudo certbot renew --dry-run --cert-name LINEAGE` when using Certbot. For Caddy-managed certificates, preserve its persistent storage. The package migrates the origin and protection settings before the new web daemon starts.

Root-owned per-unit drop-ins are copied when their contents remain valid with the renamed service. An independent 3.x installation, a pending manual import, a locally replaced unit, or a drop-in referencing the previous namespace needs operator review. The pre-install check identifies the conflict before replacing package files. Use the cold transfer below for these customized installations or to restore on a different machine. If configuration was interrupted after unpack, correct the reported error and run `sudo dpkg --configure -a`. Retain the recovery snapshot until verifying the new installation. Use a pre-upgrade system snapshot to roll back the package, proxy and data together.

## Cold transfer to another installation

## Before the maintenance window

Use this cold transfer for the **same logical server**. Keep the public HTTPS hostname for existing passkeys. Allow downtime for export, import and proxy verification. On a replacement host review hardware-specific SMART entries, mail configuration, network rules, backup mounts and webhook destinations. A replacement must have the dependencies and local accounts named in those files.

For a manual transfer, start from the packaged 2.3.1 release. To prepare an older packaged system, select version `2.3.1-1` explicitly from the signed archive for the application and any installed compatibility package. Take a recoverable system snapshot, including systemd overrides and masks, the TLS proxy and its persistent volumes, the entire Certbot configuration, renewal hooks, DNS credentials and APT sources. Retain the old package and record enabled units, the HTTPS URL/path, CIDRs, certificate expiry, a history timestamp and a working account/API login. The regular history backup covers only part of this data.

Get the transfer tool from the verified 3.x Debian package. On the source server, set PACKAGE to the downloaded file and verify SHA256SUMS before extracting it. Use a private root-owned directory for the utility.

```sh
tools_dir=$(sudo mktemp -d /root/monitor-v3-tools.XXXXXXXX)
sudo dpkg-deb -x "$PACKAGE" "$tools_dir"
prefix=$(basename "$(dirname "$(readlink -f /usr/bin/linux-system-monitor)")")
systemctl list-unit-files "$prefix-*" --no-pager
sudo systemctl stop "$prefix-access.timer" "$prefix-backup.timer"
sudo systemctl stop "$prefix-*.service"
sudo python3 -I "$tools_dir/usr/lib/linux-system-monitor/cold-transfer.py" export /root/monitor-transfer
```

Choose a new, empty export path on each attempt. A complete export has a manifest and verified SQLite copies. Keep the directory private. The tool copies history, the account and API-token database, the webhook queue and settings, SMART baselines, alerts, thresholds, mail defaults, unit watch list, drive allowlist, backup settings and the web setup secret when present. It updates references to the monitor's own units in the watch list and active incident keys. Historical event payloads retain the names recorded at the time. The saved `https-plan.json` records the previous routing choices. TLS keys, raw proxy configuration, renewal material and systemd overrides belong to the separate system backup.

## Install on the target

On the same host, use `sudo apt remove linux-system-monitor` after export. Review APT's removal list, including any installed 2.x transition package. Removal lets the old setup tool withdraw its owned HTTPS route. Stop if removal reports configuration drift or the previous proxy still serves that route. Keep the original data directories and Certbot hooks for rollback and renewal. On a replacement host keep the source stopped while transferring the snapshot over a private channel.

On the target, stage the root-owned export **before** installing 3.x. The destination must be a fresh installation with no existing 3.x history or account. Run the following in a root shell, with the verified export available under /root.

```sh
set -eu
test ! -e /var/lib/linux-system-monitor-import
test ! -e /var/lib/linux-system-monitor-import.applied
stage=$(mktemp -d /var/lib/.monitor-import.XXXXXXXX)
cp -a /root/monitor-transfer/. "$stage/"
chown -R root:root "$stage"
chmod 0700 "$stage"
mv -T "$stage" /var/lib/linux-system-monitor-import
curl -fsSLo /root/install-monitor.sh https://raw.githubusercontent.com/penica/linux-system-monitor/main/install.sh
sh /root/install-monitor.sh
```

The installer verifies checksums, assigns the target service identities and imports the files before starting its units. An import conflict stops package configuration. Compare the indicated file with the export and your system snapshot before retrying with `dpkg --configure linux-system-monitor`. A successful import moves the protected transfer directory to `/var/lib/linux-system-monitor-import.applied`. Move this sensitive copy to protected recovery storage after acceptance.

## Restore web access and verify

- Use the installer wizard or `sudo dpkg-reconfigure linux-system-monitor`. Re-enter the saved URL, path, client networks and proxy. Keep the hostname and HTTPS origin for passkey sign-in. Select existing valid PEMs or use **files** to select the original certificate and key. For container Caddy, ensure it can read the pair and use the documented TLS mount. For a replacement host, restore the certificate, hook, original credential paths and proxy volumes from recovery storage or explicitly provision a new certificate.
- Existing DNS-01 lineages refer to their original hook and credential paths. Keep those paths and the renewal scheduler working while using the certificate. Verify with `sudo certbot renew --dry-run --cert-name LINEAGE`. Caddy-managed certificates require their persistent storage and a successful external TLS check. Keep old material until all consumers have moved.
- Confirm `sudo linux-system-monitor-setup status` reports **ready**. Open the dashboard in a fresh browser session, sign in with the existing password or passkey and check the history timestamp. An authenticated API token should work; an anonymous request to the managed status endpoint should return HTTP 401. On a managed server, direct loopback telemetry also requires authentication. Local-only deployments retain their loopback dashboard.
- Update integrations using the series-label family on `/metrics` to `linux_system_monitor`. The native `sysmon_*` families on `/metrics/prometheus` keep their names. Browser preferences reset and sign-in needs a new session. An unclaimed installation displays a new setup code.
- Confirm the helper, alerts, web and any configured webhook service work. Check webhook status and delivery, and reapply any reviewed unit overrides, masks or disabled services. Test the configured backup mount and job before re-enabling `linux-system-monitor-backup.timer`. Check `apt-cache policy linux-system-monitor` for the current candidate on `stable` or `v3`.

For rollback, stop the target and restore the pre-cutover system snapshot, previous APT source, proxy state and certificate material together. Restart the previously enabled units and confirm the original URL and history. Preserve any post-cutover samples separately before restoring an earlier snapshot.

## Standalone installations predating the signed 2.x archive

The original 1.x package has a different package identity. First install the two matching 2.3.1-1 packages from the signed stable suite together, then use the normal APT upgrade above. For an unpackaged service copied by hand, use its project recovery procedure before installing a Debian package.
