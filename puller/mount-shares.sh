
#!/bin/sh
# mount-shares.sh - mount every disk share of the Windows PC in one go.
# Written in strict POSIX sh: runs under sh, dash and bash alike.
#
# Usage:   sudo ./mount-shares.sh <windows-ip> [mount-base]
# Example: sudo ./mount-shares.sh 192.168.1.50
#          sudo ./mount-shares.sh 192.168.1.50 /mnt/shares
#
# Needs:   sudo apt install cifs-utils smbclient
# Auth:    /etc/smb.cred - two lines, "username=YOURUSER" and "password=...",
#          chmod 600. Same file mount.cifs uses. Override with CRED=/path/to/cred.
#
# Discovers the share list from the machine itself: modern Windows no longer
# answers the legacy browse requests that desktop file managers use, so the
# network UI looks empty - this script asks the SMB service directly instead.
# Administrative shares (C$, IPC$, ADMIN$, print$) are skipped. Each share is
# mounted read-only under <mount-base>/<sharename>; names don't matter,
# diskpuller.py matches manifests to mounted shares by content fingerprint.
#
# Unmount everything afterwards:  sudo umount /mnt/shares/*

set -eu

IP="${1:?usage: sudo $0 <windows-ip> [mount-base]}"
BASE="${2:-/mnt/shares}"
CRED="${CRED:-/etc/smb.cred}"

[ "$(id -u)" -eq 0 ] || { echo "ERROR: run with sudo (mounting needs root)." >&2; exit 1; }
[ -r "$CRED" ] || { echo "ERROR: credentials file $CRED missing or unreadable." >&2; exit 1; }
command -v smbclient >/dev/null || { echo "ERROR: smbclient missing (apt install smbclient)" >&2; exit 1; }
command -v mount.cifs >/dev/null || { echo "ERROR: cifs-utils missing (apt install cifs-utils)" >&2; exit 1; }

echo "Listing shares on //$IP ..."
SMBERR=$(mktemp)
SHARES=$(smbclient -L "//$IP" -A "$CRED" -g 2>"$SMBERR" |
    awk -F'|' '$1=="Disk" && $2 !~ /\$$/ && tolower($2) !~ /^(ipc|admin|print)/ {print $2}')

if [ -z "$SHARES" ]; then
    # Some smbclient builds mis-handle -g. Fall back to the human-readable
    # listing (which is known to work interactively) and parse the share
    # table's "name Type" columns. Share names with spaces would break this
    # parser; keep share names single-word.
    RAW=$(smbclient -L "//$IP" -A "$CRED" 2>"$SMBERR") || RAW=""
    SHARES=$(printf '%s\n' "$RAW" |
        awk '($2 == "Disk" || $2 == "disk") &&
             $1 !~ /\$$/ && tolower($1) !~ /^(ipc|admin|print)/ {print $1}')
fi

if [ -z "$SHARES" ]; then
    echo "ERROR: no disk shares found on //$IP." >&2
    RAW=$(smbclient -L "//$IP" -A "$CRED" 2>/dev/null) || RAW=""
    if [ -n "$RAW" ]; then
        echo "--- raw smbclient output (unparsed):" >&2
        printf '%s\n' "$RAW" | sed 's/^/    /' >&2
    else
        echo "  (smbclient returned nothing at all)" >&2
    fi
    if [ -s "$SMBERR" ]; then
        echo "--- smbclient errors:" >&2
        sed 's/^/    /' "$SMBERR" >&2
    fi
    echo "  Check: IP reachable? credentials right? Windows: net share lists them?" >&2
    echo "  Firewall: File and Printer Sharing allowed, network profile Private." >&2
    rm -f "$SMBERR"
    exit 1
fi
rm -f "$SMBERR"

mkdir -p "$BASE"
mounted=0 skipped=0 failed=0
while IFS= read -r s; do
    dir="$BASE/$s"
    mkdir -p "$dir"
    if findmnt "$dir" >/dev/null 2>&1; then
        echo "  $s -> already mounted at $dir"
        skipped=$((skipped+1))
        continue
    fi
    if mount -t cifs "//$IP/$s" "$dir" -o \
        "credentials=$CRED,vers=3.0,ro,iocharset=utf8,uid=${SUDO_UID:-1000},gid=${SUDO_GID:-1000}"; then
        echo "  $s -> $dir ($(find "$dir" -maxdepth 1 | tail -n +2 | wc -l) top-level entries)"
        mounted=$((mounted+1))
    else
        echo "  $s -> FAILED (hint: very old servers need vers=2.1; check share permissions)" >&2
        failed=$((failed+1))
    fi
done <<EOF
$SHARES
EOF

echo "Mounted $mounted new, $skipped already up, $failed failed - all under $BASE."
echo "Pull with:"
echo "  python3 diskpuller.py pull --manifest '/srv/manifests/manifest-*.jsonl' \\"
echo "    --src-root $BASE --dest /mnt/archive --state /srv/state/copied.jsonl"
[ "$failed" -eq 0 ]
