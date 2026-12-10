#!/bin/sh
set -eu
if [ "${1:-}" = --check ]; then
    cd "$(dirname "$(readlink -f "$0")")"
    python3 -I -m unittest discover -s tests
    exec python3 build-deb.py
fi
[ "$#" = 0 ] || { echo "Usage: install.sh [--check]" >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "Run the installer with sudo sh." >&2; exit 1; }
case "$(dpkg --print-architecture)" in amd64|arm64) ;; *) echo "Unsupported APT architecture" >&2; exit 1;; esac
command -v curl >/dev/null || { echo "Install curl and ca-certificates first." >&2; exit 1; }
installed=$(dpkg-query -W -f='${db:Status-Status} ${Version}' linux-system-monitor 2>/dev/null || true)
case "$installed" in
    installed\ 2.*|unpacked\ 2.*|half-configured\ 2.*)
        echo "This host has a 2.x installation. Keep its APT source until the cold migration:" >&2
        echo "https://github.com/penica/linux-system-monitor/blob/main/docs/UPGRADE.md" >&2
        exit 1;;
esac
install_input=/dev/null
if ( : </dev/tty ) 2>/dev/null; then install_input=/dev/tty; fi
install_packages() {
    # With a piped sudo command, restoring a nested PTY or draining stdin
    # can stop APT with SIGTTOU or SIGTTIN. Leave the input to debconf.
    apt-get -o Dpkg::Use-Pty=0 -o DPkg::FlushSTDIN=0 install -y "$@" <"$install_input"
}
if ! command -v gpg >/dev/null; then apt-get update; install_packages gpg; fi
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
base=https://raw.githubusercontent.com/penica/linux-system-monitor
curl --proto '=https' -fsSL --retry 3 "$base/main/packaging/apt/archive-key.asc" -o "$tmp/key.asc"
fingerprint=$(gpg --no-options --homedir "$tmp" --batch --show-keys --with-colons "$tmp/key.asc" | awk -F: '$1=="pub"{n++} $1=="fpr" && !fp{fp=$10} END{if(n==1) print fp}')
[ "$fingerprint" = 8AD1D5E7A650B6AB1BF4AD2C9BA2D5251C1FA41D ] || { echo "Unexpected archive signing key." >&2; exit 1; }
install -d -m 755 /etc/apt/keyrings /etc/apt/sources.list.d
install -m 644 "$tmp/key.asc" /etc/apt/keyrings/linux-system-monitor.asc
cat > "$tmp/monitor.sources" <<EOF
Types: deb
URIs: $base/apt
Suites: v3
Components: main
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/linux-system-monitor.asc
EOF
install -m644 "$tmp/monitor.sources" /etc/apt/sources.list.d/linux-system-monitor.sources
apt-get update -o APT::Update::Error-Mode=any
install_packages linux-system-monitor
