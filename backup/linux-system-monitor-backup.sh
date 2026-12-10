#!/bin/bash
set -euo pipefail
umask 077
: "${BACKUP_MOUNT:?configure BACKUP_MOUNT}" "${BACKUP_EXPORT:?configure BACKUP_EXPORT}" "${BACKUP_USER:?configure BACKUP_USER}"
export LC_ALL=C
check_mount() {
    runuser -u "$BACKUP_USER" -- timeout 15 stat "$BACKUP_MOUNT/." >/dev/null
    [[ $(findmnt --kernel -rn -t nfs,nfs4 -M "$BACKUP_MOUNT" -o SOURCE) == "$BACKUP_EXPORT" ]]
}
check_mount
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
mkdir "$stage/state"
python3 -I - "$stage/state/history.sqlite3" <<'PY'
import sqlite3,sys
with sqlite3.connect("file:/var/lib/linux-system-monitor-web/history.sqlite3?mode=ro", uri=True) as src, sqlite3.connect(sys.argv[1]) as dst:
    src.backup(dst)
    dst.execute("PRAGMA journal_mode=DELETE")
    if dst.execute("PRAGMA integrity_check").fetchall() != [('ok',)]:
        raise SystemExit('SQLite backup verification failed')
PY
for file in /var/lib/linux-system-monitor/smart-baseline.json /var/lib/linux-system-monitor-alerts/alerts.json /etc/linux-system-monitor-thresholds/thresholds.json; do
    if [[ -f $file && ! -L $file ]]; then cp -p "$file" "$stage/state/"; fi
done
cp -a /etc/linux-system-monitor-system "$stage/state/"
dpkg-query -W linux-system-monitor > "$stage/state/package-version"
tar -C "$stage" -czf "$stage/state.tar.gz" state
digest=$(sha256sum "$stage/state.tar.gz" | cut -d' ' -f1)
check_mount
# An open working directory on this mount pins the destination through write and readback.
runuser -u "$BACKUP_USER" -- bash -euc '
    umask 077
    cd "$1"
    [[ $(findmnt -rn -T . -o SOURCE) == "$2" ]]
    mkdir -p "backup/system-monitor/$3"
    cd "backup/system-monitor/$3"
    [[ $(findmnt -rn -T . -o SOURCE) == "$2" ]]
    tmp=$(mktemp .incoming.XXXXXXXX)
    trap '\''unlink "$tmp" 2>/dev/null || true'\'' EXIT
    cat > "$tmp"
    [[ $(sha256sum "$tmp" | cut -d" " -f1) == "$4" ]]
    archive="system-monitor-$(date -u +%Y%m%dT%H%M%S%NZ).tar.gz"
    mv -T "$tmp" "$archive"
    mapfile -t old < <(find . -maxdepth 1 -type f -name "system-monitor-*.tar.gz" -printf "%f\n" | sort -r | tail -n +15)
    for file in "${old[@]}"; do unlink "$file"; done
    echo "$PWD/$archive"
' bash "$BACKUP_MOUNT" "$BACKUP_EXPORT" "$(hostname -s)" "$digest" < "$stage/state.tar.gz"
