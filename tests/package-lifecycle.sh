#!/usr/bin/env bash
# This test installs and purges real packages on a dedicated GitHub-hosted VM.
set -euo pipefail

leg=${1:?expected fresh or upgrade}
case "$leg" in
    fresh) ;;
    upgrade-nginx|upgrade-caddy) proxy=${leg#upgrade-}; leg=upgrade ;;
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
    for unit in helper alerts web; do systemctl is-active "$prefix-$unit"; done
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

if [[ $leg == upgrade ]]; then
    sudo install -m 644 packaging/apt/archive-key.asc "$key_dir/lsm-ci-public.asc"
    echo "deb [signed-by=$key_dir/lsm-ci-public.asc] https://raw.githubusercontent.com/penica/linux-system-monitor/apt stable main" | sudo tee "$public_source" >/dev/null
    apt_get update -o APT::Update::Error-Mode=any
    baseline=2.3.1-1
    apt_get install -y "linux-system-monitor=$baseline"
    prefix=$(basename "$(dirname "$(readlink -f /usr/bin/linux-system-monitor)")")
    # The 2.x transition package has the name of the previous runtime directory.
    apt_get install -y "$prefix=$baseline"
    verify_running "${baseline%-*}" "$prefix"
    # Direct dpkg upgrades must leave the baseline installed and operational.
    if sudo dpkg --unpack "dist/linux-system-monitor_${package}_all.deb"; then exit 1; fi
    verify_running "${baseline%-*}" "$prefix"
    history_url="$base/api/history?series=cpu.total&range=600"
    history_ts=""
    for _ in {1..45}; do
        history_ts=$(curl -fsS "$history_url" | jq -r '.series["cpu.total"][0][0] // empty')
        [[ -z $history_ts ]] || break
        sleep 1
    done
    [[ -n $history_ts ]]
    prepare_https
    activate_https
    account_check seed
    sudo systemctl stop "$prefix-access.timer" "$prefix-backup.timer"
    sudo systemctl stop "$prefix-*.service"
    sudo install -m 0644 /dev/null "/etc/$prefix/thresholds.json"
    echo '{"fs_warn_percent":79}' | sudo tee "/etc/$prefix/thresholds.json" >/dev/null
    sudo python3 -I tools/cold-transfer.py export /var/lib/linux-system-monitor-import
    apt_get remove -y linux-system-monitor
    sudo rm -- "$public_source"
fi

# Use the release publisher and the job's temporary signing identity.
gpg --batch --pinentry-mode loopback --passphrase '' --quick-generate-key 'Monitor lifecycle test' ed25519 sign 1d
fingerprint=$(gpg --with-colons --list-keys | awk -F: '$1=="fpr"{print $10; exit}')
mkdir "$tmp/apt" "$tmp/publisher"
cp packaging/apt/publish.py "$tmp/publisher/"
echo "$fingerprint" > "$tmp/publisher/fingerprint"
python3 "$tmp/publisher/publish.py" "$tmp/apt" dist/*.deb
gpg --armor --export "$fingerprint" | sudo tee "$key_dir/lsm-ci-candidate.asc" >/dev/null
echo "deb [signed-by=$key_dir/lsm-ci-candidate.asc] file:$tmp/apt v3 main" | sudo tee "$source_dir/lsm-ci-candidate.list" >/dev/null
apt_get update -o APT::Update::Error-Mode=any
apt-cache policy linux-system-monitor
# Fetch from the candidate-only monitor source. This also covers same-version
# PR builds whose payload differs from the currently published release.
mkdir "$tmp/download"
(cd "$tmp/download" && apt-get download "linux-system-monitor=$package" && sha256sum -c "$root/dist/SHA256SUMS")
apt_get install -y linux-system-monitor
[[ $(dpkg-query -W -f='${Version}' linux-system-monitor) == "$package" ]]
unpacked="$tmp/unpacked"
dpkg-deb -x "dist/linux-system-monitor_${package}_all.deb" "$unpacked"
diff -qr --exclude=__pycache__ "$unpacked/usr/lib/linux-system-monitor" /usr/lib/linux-system-monitor
verify_running "$version"
curl -fsS --retry 8 --retry-all-errors --retry-delay 1 "$base/metrics/prometheus" > "$tmp/native.prom"
promtool check metrics < "$tmp/native.prom"
grep -Fqx "sysmon_build_info{version=\"$version\"} 1" "$tmp/native.prom"
curl -fsS "$base/metrics" | grep '^# TYPE linux_system_monitor gauge$'
if systemctl is-active --quiet linux-system-monitor-webhook || systemctl is-enabled --quiet linux-system-monitor-webhook; then
    echo "Webhook unexpectedly active or enabled on an unconfigured installation."
    exit 1
fi
curl -fsS "$base/api/status" | jq -e '
    .alerts.webhook.enabled == false and
    (.cpu | has("control_temp") and (.packages | type == "array") and
        (.pkg_temp == ([.packages[].temp | numbers] | max)) and
        (.control_temp == ([.packages[].control_temp | numbers] | max)))'
if [[ $leg == fresh ]]; then python3 tests/webhook-lifecycle.py; fi
if [[ $leg == upgrade ]]; then
    curl -fsS "$history_url" | jq -e --argjson ts "$history_ts" '.series["cpu.total"] | any(.[][0]; . == $ts)'
    sudo test -f /var/lib/linux-system-monitor-import.applied/manifest.json
    curl -fsS "$base/api/config" | jq -e '.values.fs_warn_percent == 79'
    activate_https
    account_check migrated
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
