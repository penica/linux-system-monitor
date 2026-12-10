#!/usr/bin/env bash
# This test installs and purges real packages on a dedicated GitHub-hosted VM.
set -euo pipefail

leg=${1:?expected fresh or upgrade}
[[ $leg == fresh || $leg == upgrade ]]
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
units=(hp-z4-monitor-helper hp-z4-monitor-alerts hp-z4-monitor-web)
apt_get() { sudo --preserve-env=DEBIAN_FRONTEND apt-get -o Acquire::Retries=3 "$@"; }
diagnose() {
    sudo journalctl -b --no-pager -n 40 -u hp-z4-monitor-web -u hp-z4-monitor-alerts -u hp-z4-monitor-helper >&2
}
trap 'result=$?; if ((result)); then diagnose; fi; exit "$result"' EXIT

verify_running() {
    local expected=$1
    for _ in {1..30}; do
        if curl -fsS "$base/api/version" | jq -e --arg v "$expected" '.version == $v' >/dev/null &&
            systemctl is-active --quiet hp-z4-monitor-web; then break; fi
        sleep 1
    done
    curl -fsS "$base/api/version" | jq -e --arg v "$expected" '.version == $v'
    for unit in "${units[@]}"; do systemctl is-active "$unit"; done
}

verify_removal() {
    apt_get remove -y "$@"
    for unit in "${units[@]}"; do
        if systemctl is-active --quiet "$unit"; then echo "$unit still active after remove"; exit 1; fi
    done
    if systemctl is-active --quiet hp-z4-monitor-webhook; then echo "Webhook still active"; exit 1; fi
    if [[ $leg == fresh ]]; then sudo test -f /etc/linux-system-monitor/webhook.json; fi
    sudo test -f /etc/hp-z4-monitor-web/write.secret
    apt_get purge -y "$@"
    sudo test ! -e /etc/linux-system-monitor/webhook.json
    sudo test ! -e /var/lib/hp-z4-monitor-webhook
    sudo test ! -e /etc/linux-system-monitor/webhook.enabled
    sudo test ! -e /etc/hp-z4-monitor-web/write.secret
    sudo test -s /var/lib/hp-z4-monitor-web/history.sqlite3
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
    baseline=""
    while read -r previous; do
        if dpkg --compare-versions "$previous" lt "$package" &&
           { [[ -z $baseline ]] || dpkg --compare-versions "$previous" gt "$baseline"; }; then
            baseline=$previous
        fi
    done < <(apt-cache madison linux-system-monitor | awk '{print $3}')
    if [[ -z $baseline ]]; then echo "No previous signed package below $package in the public index."; exit 1; fi
    echo "Testing the public $baseline to candidate $package upgrade"
    apt_get install -y "hp-z4-monitor=$baseline" "linux-system-monitor=$baseline"
    verify_running "${baseline%-*}"
    history_url="$base/api/history?series=cpu.total&range=600"
    history_ts=""
    for _ in {1..45}; do
        history_ts=$(curl -fsS "$history_url" | jq -r '.series["cpu.total"][0][0] // empty')
        [[ -z $history_ts ]] || break
        sleep 1
    done
    [[ -n $history_ts ]]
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
echo "deb [signed-by=$key_dir/lsm-ci-candidate.asc] file:$tmp/apt stable main" | sudo tee "$source_dir/lsm-ci-candidate.list" >/dev/null
apt_get update -o APT::Update::Error-Mode=any
apt-cache policy linux-system-monitor
# Fetch from the candidate-only monitor source. This also covers same-version
# PR builds whose payload differs from the currently published release.
mkdir "$tmp/download"
(cd "$tmp/download" && apt-get download "linux-system-monitor=$package" "hp-z4-monitor=$package" && sha256sum -c "$root/dist/SHA256SUMS")
if [[ $leg == upgrade ]]; then
    apt_get install -y --only-upgrade linux-system-monitor hp-z4-monitor
    [[ $(dpkg-query -W -f='${Version}' hp-z4-monitor) == "$package" ]]
else
    apt_get install -y linux-system-monitor
fi
[[ $(dpkg-query -W -f='${Version}' linux-system-monitor) == "$package" ]]
unpacked="$tmp/unpacked"
dpkg-deb -x "dist/linux-system-monitor_${package}_all.deb" "$unpacked"
diff -qr --exclude=__pycache__ "$unpacked/usr/lib/hp-z4-monitor" /usr/lib/hp-z4-monitor
verify_running "$version"
curl -fsS --retry 8 --retry-all-errors --retry-delay 1 "$base/metrics/prometheus" > "$tmp/native.prom"
promtool check metrics < "$tmp/native.prom"
grep -Fqx "sysmon_build_info{version=\"$version\"} 1" "$tmp/native.prom"
curl -fsS "$base/metrics" | grep '^# TYPE hp_z4_monitor gauge$'
if systemctl is-active --quiet hp-z4-monitor-webhook || systemctl is-enabled --quiet hp-z4-monitor-webhook; then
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
    verify_removal hp-z4-monitor linux-system-monitor
else
    verify_removal linux-system-monitor

    # Exercise the checkout's bootstrap with job control and a real sudo TTY.
    # The public archive supplies the package for this separate installation.
    sudo rm -- "$source_dir/lsm-ci-candidate.list"
    (
        sleep 30
        sudo ps -eo pid,ppid,pgid,sid,tpgid,stat,tty,wchan:24,comm --forest
        for pid in $(pgrep -x apt-get) $(pgrep -x dpkg); do
            sudo cat "/proc/$pid/syscall" || true
            sudo awk '{print $1, $2, $3, "exit code", $52}' "/proc/$pid/stat" || true
        done
        systemctl list-jobs --no-pager
    ) &
    diagnostics=$!
    timeout --kill-after=5s 180s script -qec \
        'bash -mo pipefail -c "cat ./install.sh | sudo -n --preserve-env=DEBIAN_FRONTEND sh"' /dev/null
    kill "$diagnostics" 2>/dev/null || true
    [[ $(dpkg-query -W -f='${Status}' linux-system-monitor) == "install ok installed" ]]
    grep -Eq '^Commandline: apt-get .*Dpkg::Use-Pty=0 .*linux-system-monitor$' /var/log/apt/history.log
fi
