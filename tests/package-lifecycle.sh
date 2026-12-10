#!/usr/bin/env bash
# This test installs and purges real packages on a dedicated GitHub-hosted VM.
set -euo pipefail

leg=${1:?expected fresh or upgrade}
case "$leg" in
    fresh|upgrade-v3|upgrade-local) ;;
    upgrade-nginx|upgrade-caddy|upgrade-early) proxy=${leg#upgrade-}; leg=upgrade ;;
    *) exit 2 ;;
esac
source "$(dirname "$0")/lifecycle-https.sh"
[[ ${RUNNER_ENVIRONMENT:-} == github-hosted && $(cat /proc/1/comm) == systemd ]]
if dpkg-query -W linux-system-monitor >/dev/null 2>&1 || ss -Hln 'sport = :8098' | grep -q .; then
    echo "Lifecycle test needs a fresh VM with the monitor port free." >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
root=$(pwd)
version=$(cat VERSION)
package=$(dpkg-deb -f "dist/linux-system-monitor_${version}-1_all.deb" Version)
tmp=$(mktemp -d /var/tmp/monitor-lifecycle.XXXXXXXX)
chmod 755 "$tmp"
export GNUPGHOME="$tmp/gnupg"
install -d -m 700 "$GNUPGHOME"
source_dir=/etc/apt/sources.list.d
public_source="$source_dir/lsm-ci-public.list"
key_dir=/etc/apt/keyrings
base=http://127.0.0.1:8098
units=(linux-system-monitor-helper linux-system-monitor-alerts linux-system-monitor-web)
apt_get() { sudo --preserve-env=DEBIAN_FRONTEND apt-get -o Acquire::Retries=3 "$@"; }
diagnose() {
    sudo journalctl -b --no-pager -n 40 -u linux-system-monitor-web -u linux-system-monitor-alerts -u linux-system-monitor-helper >&2
}
trap 'result=$?; if ((result)); then diagnose; fi; exit "$result"' EXIT

verify_running() {
    local expected=$1 prefix=${2:-linux-system-monitor}
    for _ in {1..30}; do
        if curl -fsS "$base/api/version" | jq -e --arg v "$expected" '.version == $v' >/dev/null &&
            systemctl is-active --quiet "$prefix-web"; then break; fi
        sleep 1
    done
    curl -fsS "$base/api/version" | jq -e --arg v "$expected" '.version == $v'
    for unit in helper alerts web; do
        if [[ $leg == upgrade-local && $expected == "$version" && $unit == alerts ]]; then continue; fi
        systemctl is-active "$prefix-$unit"
    done
}

verify_removal() {
    apt_get remove -y "$@"
    for unit in "${units[@]}"; do
        if systemctl is-active --quiet "$unit"; then echo "$unit still active after remove"; exit 1; fi
    done
    if systemctl is-active --quiet linux-system-monitor-webhook; then echo "Webhook still active"; exit 1; fi
    if [[ $leg == fresh ]]; then sudo test -f /etc/linux-system-monitor/webhook.json; fi
    sudo test -f /etc/linux-system-monitor-web/write.secret
    apt_get purge -y "$@"
    sudo test ! -e /etc/linux-system-monitor/webhook.json
    sudo test ! -e /var/lib/linux-system-monitor-webhook
    sudo test ! -e /etc/linux-system-monitor/webhook.enabled
    sudo test ! -e /etc/linux-system-monitor-web/write.secret
    sudo test -s /var/lib/linux-system-monitor-web/history.sqlite3
    for unit in "${units[@]}"; do
        [[ $(systemctl show --property=LoadState --value "$unit.service") == not-found ]]
    done
}

(cd dist && sha256sum -c SHA256SUMS)
sudo install -d -m 755 "$key_dir"
apt_get update -o APT::Update::Error-Mode=any
apt_get install -y --no-install-recommends dpkg-dev promtool jq

if [[ $leg != fresh ]]; then
    sudo install -m 644 packaging/apt/archive-key.asc "$key_dir/lsm-ci-public.asc"
    suite=stable
    baseline=2.3.1-1
    if [[ $leg == upgrade-v3 ]]; then suite=v3; baseline=3.0.1-1; fi
    if [[ ${proxy:-} == early ]]; then baseline=2.0.0-1; proxy=nginx; fi
    echo "deb [signed-by=$key_dir/lsm-ci-public.asc] https://raw.githubusercontent.com/penica/linux-system-monitor/apt $suite main" | sudo tee "$public_source" >/dev/null
    apt_get update -o APT::Update::Error-Mode=any
    apt_get install -y "linux-system-monitor=$baseline"
    prefix=$(basename "$(dirname "$(readlink -f /usr/bin/linux-system-monitor)")")
    if [[ $leg == upgrade && ${proxy:-} == nginx ]]; then
        apt_get install -y "$prefix=$baseline"
    fi
    verify_running "${baseline%-*}" "$prefix"
    if [[ $leg == upgrade-local ]]; then
        sudo install -d -m 0755 "/etc/systemd/system/$prefix-web.service.d"
        printf '[Service]\nCPUWeight=73\n' | sudo tee "/etc/systemd/system/$prefix-web.service.d/local.conf" >/dev/null
        sudo systemctl daemon-reload
        sudo systemctl disable --now "$prefix-alerts.service"
    fi
fi
if [[ $leg == upgrade ]]; then
    history_url="$base/api/history?series=cpu.total&range=600"
    history_ts=""
    for _ in {1..45}; do
        history_ts=$(curl -fsS "$history_url" | jq -r '.series["cpu.total"][0][0] // empty')
        [[ -z $history_ts ]] || break
        sleep 1
    done
    [[ -n $history_ts ]]
    prepare_https
    if [[ $proxy == caddy ]]; then
        lineage="/etc/letsencrypt/live/$prefix-monitor.example.test"
        sudo install -d -m 0755 "$lineage"
        sudo cp -p /etc/ssl/monitor-ci/{server.crt,server.key} "$lineage/"
        sudo mv "$lineage/server.crt" "$lineage/fullchain.pem"
        sudo mv "$lineage/server.key" "$lineage/privkey.pem"
        hook="/var/lib/$prefix-acme/dns-hook"
        sudo install -D -m 0700 "/usr/lib/$prefix/monitor_dns.py" "$hook"
        printf '%s\n' disposable-dns-test-token | sudo linux-system-monitor-setup cloudflare-credential --url https://monitor.example.test/monitor/ --zone example.test
        sudo linux-system-monitor-setup request --proxy caddy --tls cloudflare-dns --agree-tos --email operator@example.test --url https://monitor.example.test/monitor/ --networks 127.0.0.1/32
        sudo linux-system-monitor-setup apply
        sudo sha256sum "$hook" "/etc/$prefix-acme/monitor.example.test.json" > "$tmp/renewal.sha256"
    else
        activate_https
    fi
    account_check seed
    original_cert=$(openssl s_client -connect monitor.example.test:443 -servername monitor.example.test </dev/null 2>/dev/null | openssl x509 -fingerprint -sha256 -noout)
    sudo systemctl enable --now "$prefix-access.timer"
    sudo systemctl mask "$prefix-backup.timer"
    sudo install -m 0644 /dev/null "/etc/$prefix/thresholds.json"
    echo '{"fs_warn_percent":79}' | sudo tee "/etc/$prefix/thresholds.json" >/dev/null
fi
if [[ $leg != fresh ]]; then
    sudo rm -- "$public_source"
fi

# Use the release publisher and the job's temporary signing identity.
gpg --batch --pinentry-mode loopback --passphrase '' --quick-generate-key 'Monitor lifecycle test' ed25519 sign 1d
fingerprint=$(gpg --with-colons --list-keys | awk -F: '$1=="fpr"{print $10; exit}')
mkdir "$tmp/apt" "$tmp/publisher"
git fetch --depth=1 origin apt
git archive FETCH_HEAD pool/main | tar -x -C "$tmp/apt"
cp packaging/apt/publish.py "$tmp/publisher/"
echo "$fingerprint" > "$tmp/publisher/fingerprint"
python3 "$tmp/publisher/publish.py" "$tmp/apt" dist/*.deb
gpg --armor --export "$fingerprint" | sudo tee "$key_dir/lsm-ci-candidate.asc" >/dev/null
suite=${suite:-stable}
echo "deb [signed-by=$key_dir/lsm-ci-candidate.asc] file:$tmp/apt $suite main" | sudo tee "$source_dir/lsm-ci-candidate.list" >/dev/null
apt_get update -o APT::Update::Error-Mode=any
apt-cache policy linux-system-monitor
# Fetch from the candidate-only monitor source. This also covers same-version
# PR builds whose payload differs from the currently published release.
mkdir "$tmp/download"
(cd "$tmp/download" && apt-get download "linux-system-monitor=$package" && sha256sum -c "$root/dist/SHA256SUMS")
if [[ $leg == fresh ]]; then
    apt_get install -y linux-system-monitor
else
    # Keep the distribution repositories available for new dependencies. Hold
    # unrelated upgrades on this disposable VM so runner software stays intact.
    mapfile -t unrelated < <(LC_ALL=C apt list --upgradable 2>/dev/null |
        awk -F/ -v old="$prefix" 'NF > 1 && $1 != "linux-system-monitor" && $1 != old {print $1}')
    if (( ${#unrelated[@]} )); then sudo apt-mark hold "${unrelated[@]}" >/dev/null; fi
    sudo --preserve-env=DEBIAN_FRONTEND apt -y upgrade
    if [[ $leg == upgrade && ${proxy:-} == nginx ]]; then
        [[ $(dpkg-query -W -f='${Version}' "$prefix") == 2.3.2-1 ]]
    fi
fi
[[ $(dpkg-query -W -f='${Version}' linux-system-monitor) == "$package" ]]
unpacked="$tmp/unpacked"
dpkg-deb -x "dist/linux-system-monitor_${package}_all.deb" "$unpacked"
diff -qr --exclude=__pycache__ "$unpacked/usr/lib/linux-system-monitor" /usr/lib/linux-system-monitor
# Kernel modules are host-specific. Validate kmod resolution using the installed
# package without loading a driver on the hosted VM.
dpkg-query -W -f='${db:Status-Status}\n' kmod lm-sensors | diff -u <(printf 'installed\ninstalled\n') -
alias_file=/usr/lib/modprobe.d/linux-system-monitor-hwmon.conf
sensor_alias=wmi:8F1F6435-9F42-42C8-BADC-0E9424F20C9A
[[ $(dpkg-query -S "$alias_file") == "linux-system-monitor: $alias_file" ]]
# kmod normalizes hyphens to underscores when it prints configuration.
modprobe --showconfig | tr '-' '_' | grep -Fx "alias ${sensor_alias//-/_} hp_wmi_sensors" > "$tmp/module-alias"
verify_running "$version"
read_api() {
    local opts=()
    if [[ $leg == upgrade ]]; then opts=(-H "Authorization: Bearer $(cat "$tmp/reader-token")"); fi
    curl -fsS "${opts[@]}" "$@"
}
if [[ $leg == upgrade-local ]]; then
    [[ $(systemctl is-enabled linux-system-monitor-alerts.service) == disabled ]]
    if systemctl is-active --quiet linux-system-monitor-alerts.service; then exit 1; fi
    sudo test ! -e /etc/linux-system-monitor-system/web-endpoint.json
    [[ $(systemctl show linux-system-monitor-web.service -p CPUWeight --value) == 73 ]]
fi
read_api --retry 8 --retry-all-errors --retry-delay 1 "$base/metrics/prometheus" > "$tmp/native.prom"
promtool check metrics < "$tmp/native.prom"
grep -Fqx "sysmon_build_info{version=\"$version\"} 1" "$tmp/native.prom"
read_api "$base/metrics" | grep '^# TYPE linux_system_monitor gauge$'
if systemctl is-active --quiet linux-system-monitor-webhook || systemctl is-enabled --quiet linux-system-monitor-webhook; then
    echo "Webhook unexpectedly active or enabled on an unconfigured installation."
    exit 1
fi
read_api "$base/api/status" | jq -e '
    .alerts.webhook.enabled == false and
    (.cpu | has("control_temp") and (.packages | type == "array") and
        (.pkg_temp == ([.packages[].temp | numbers] | max)) and
        (.control_temp == ([.packages[].control_temp | numbers] | max)))'
if [[ $leg == fresh ]]; then python3 tests/webhook-lifecycle.py; fi
if [[ $leg == upgrade ]]; then
    read_api "$history_url" | jq -e --argjson ts "$history_ts" '.series["cpu.total"] | any(.[][0]; . == $ts)'
    sudo test -f /var/lib/linux-system-monitor-import.applied/manifest.json
    read_api "$base/api/config" | jq -e '.values.fs_warn_percent == 79'
    account_check migrated
    if [[ $proxy == caddy ]]; then sudo sha256sum -c "$tmp/renewal.sha256"; fi
    sudo linux-system-monitor-setup apply
    account_check migrated
    sudo linux-system-monitor-setup status | jq -e '.status == "ready"'
    [[ $(systemctl is-enabled linux-system-monitor-backup.timer) == masked ]]
    systemctl is-active linux-system-monitor-access.timer
    [[ $(openssl s_client -connect monitor.example.test:443 -servername monitor.example.test </dev/null 2>/dev/null | openssl x509 -fingerprint -sha256 -noout) == "$original_cert" ]]
    verify_removal linux-system-monitor
else
    verify_removal linux-system-monitor

    # Exercise the candidate bootstrap under sudo and job control. Substitute only
    # this VM's archive, key download and pin; the tty and apt paths are unchanged.
    sudo rm -- "$source_dir/lsm-ci-candidate.list"
    sed -e "s|\$base/apt|file:$tmp/apt|" \
        -e "s|^curl --proto .*|cp $key_dir/lsm-ci-candidate.asc \"\$tmp/key.asc\"|" \
        -e "s/8AD1D5E7A650B6AB1BF4AD2C9BA2D5251C1FA41D/$fingerprint/" \
        ./install.sh > "$tmp/bootstrap.sh"
    timeout --kill-after=5s 180s script -qec \
        "bash -mo pipefail -c 'cat $tmp/bootstrap.sh | sudo -n --preserve-env=DEBIAN_FRONTEND sh'" /dev/null
    [[ $(dpkg-query -W -f='${Status}' linux-system-monitor) == "install ok installed" ]]
    grep -Eq '^Commandline: apt-get .*Dpkg::Use-Pty=0 .*DPkg::FlushSTDIN=0 .*linux-system-monitor$' /var/log/apt/history.log
fi
