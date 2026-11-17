#!/bin/sh
# Point an EKEN BT60 Plus / ciapp camera at the local AIWIT backend.
#
# Run this ON THE CAMERA as root (UART shell), or upload it with:
#
#   python3 ../aiwit_mitm/camera_serial.py script \
#       ../backend/scripts/camera_point_backend.sh 10.209.203.201
#
# It writes an idempotent block to /etc/hosts, so running it again replaces
# the old entries instead of appending duplicates.
#
# Usage:
#   sh camera_point_backend.sh 10.209.203.201
#   sh camera_point_backend.sh --print
#   sh camera_point_backend.sh --remove
#
# /etc is the camera's persistent ext4 partition. The camera's musl resolver
# checks /etc/hosts before DNS, so these entries survive normal reboots.

set -eu

HOSTS=${AIWIT_HOSTS:-/etc/hosts}
CONFIG=${AIWIT_CICONFIG:-/etc/ciconfig.ini}
BEGIN='# BEGIN AIWIT LOCAL BACKEND'
END='# END AIWIT LOCAL BACKEND'
ACTION=install
IP=''

usage() {
    cat <<'EOF'
usage: sh camera_point_backend.sh <backend-ip>
       sh camera_point_backend.sh --print
       sh camera_point_backend.sh --remove

Examples:
  sh camera_point_backend.sh 10.209.203.201
  sh camera_point_backend.sh --remove
EOF
}

die() {
    echo "[-] $*" >&2
    exit 1
}

need_root() {
    uid=$(grep '^Uid:' /proc/self/status | awk '{print $2}')
    [ "$uid" = "0" ] || die "run as root"
}

# ciapp keeps the command/heartbeat server map in /etc/ciconfig.ini. On this
# firmware the file survives reboots (/etc is a separate ext4 partition), and
# the app copies it to /mnt/UDISK as a backup. The low 16 bits of
# cmd_server_port/udp_server_port are the real ports (8891/9307); the high
# bits select TLS mode, so keep the existing port values and only change IPs.
update_server_config() {
    [ -f "$CONFIG" ] || die "missing $CONFIG"

    if [ "$ACTION" = install ] && [ ! -f "$CONFIG.aiwit.bak" ]; then
        cp -f "$CONFIG" "$CONFIG.aiwit.bak" || die "cannot back up $CONFIG"
    fi

    case "$ACTION" in
        install)
            for key in cmd_server_ip udp_server_ip stun_server_ip p2p_server_ip; do
                if ! grep -q "^$key[[:space:]]*=" "$CONFIG"; then
                    echo "$key = $IP" >> "$CONFIG"
                    continue
                fi
                sed -i "s|^$key[[:space:]]*=.*|$key = $IP|" "$CONFIG" \
                    || die "cannot update $key in $CONFIG"
            done
            # Keep the web API and push API local too. push.gdxp.com is also
            # redirected through /etc/hosts, but an explicit URL avoids a DNS
            # lookup on firmwares that ignore /etc/hosts for HTTPS.
            sed -i "s|^web_server_url[[:space:]]*=.*|web_server_url = https://$IP/|" "$CONFIG" \
                || true
            sed -i "s|^push_server_url[[:space:]]*=.*|push_server_url = http://$IP:80|" "$CONFIG" \
                || true
            # revserve1 is ciapp's heartbeat_protocol.  "udp" selects the plain
            # JSON standby path instead of the encrypted TCP standby path.
            sed -i "s|^revserve1[[:space:]]*=.*|revserve1 = udp|" "$CONFIG" \
                || true
            ;;
        remove)
            if [ -f "$CONFIG.aiwit.bak" ]; then
                cp -f "$CONFIG.aiwit.bak" "$CONFIG" || die "cannot restore $CONFIG"
            fi
            ;;
    esac

    # Mirror to /mnt/UDISK when it is mounted; ciapp restores from there after
    # a factory reset, and a stale copy can otherwise resurrect the old cloud
    # addresses.
    if [ -d /mnt/UDISK ]; then
        cp -f "$CONFIG" /mnt/UDISK/ciconfig.ini 2>/dev/null || true
    fi
    sync
}

while [ $# -gt 0 ]; do
    case "$1" in
        --print|--show)
            ACTION=print
            ;;
        --remove|--uninstall)
            ACTION=remove
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            die "unknown option: $1"
            ;;
        *)
            [ -z "$IP" ] || die "only one IP address is accepted"
            IP="$1"
            ;;
    esac
    shift
done

need_root
[ -f "$HOSTS" ] || touch "$HOSTS"

case "$ACTION" in
    install)
        [ -n "$IP" ] || { usage >&2; exit 1; }
        # Basic IPv4 validation; reject hostnames here on purpose.
        printf '%s\n' "$IP" | awk -F. '
            NF != 4 { exit 1 }
            {
                for (i = 1; i <= 4; i++) {
                    if ($i !~ /^[0-9]+$/ || $i < 0 || $i > 255) exit 1
                }
            }
        ' || die "not a valid IPv4 address: $IP"
        ;;
    remove|print)
        ;;
esac

# /etc is a separate ext4 mount on this firmware. Remount it rw if needed.
mount -o remount,rw /etc 2>/dev/null || true
mount -o remount,rw / 2>/dev/null || true

# Keep a backup before the first modification. Do not overwrite an existing
# backup on every run: it is more useful as the original factory file.
if [ "$ACTION" = install ] && [ ! -f "$HOSTS.aiwit.bak" ]; then
    cp -f "$HOSTS" "$HOSTS.aiwit.bak" 2>/dev/null || true
fi

tmp="/tmp/hosts.aiwit.$$"
trap 'rm -f "$tmp"' EXIT HUP INT TERM

# Drop an existing block (including duplicates) and keep everything else.
awk -v b="$BEGIN" -v e="$END" '
    $0 == b { skip = 1; next }
    $0 == e { skip = 0; next }
    !skip   { print }
' "$HOSTS" > "$tmp" || die "cannot rewrite $HOSTS"

case "$ACTION" in
    print)
        cat "$HOSTS"
        ;;
    remove)
        ;;
    install)
        {
            echo "$BEGIN"
            for name in \
                api.v2.gdxp.com \
                push.gdxp.com \
                oss-eu-central-1.aliyuncs.com \
                de1-aiwit.oss-eu-central-1.aliyuncs.com \
                de1-aiwit-file-push.oss-eu-central-1.aliyuncs.com \
                oss-eu-west-1.aliyuncs.com \
                de1-aiwit.oss-eu-west-1.aliyuncs.com \
                britain.oss-eu-west-1.aliyuncs.com \
                britain-file-push.oss-eu-west-1.aliyuncs.com \
                sz-aiwit.oss-cn-shenzhen.aliyuncs.com \
                sz-aiwit-file-push.oss-cn-shenzhen.aliyuncs.com
            do
                echo "$IP $name"
            done
            echo "$END"
        } >> "$tmp"
        ;;
esac

# Copy the file contents instead of moving, preserving owner/mode of /etc/hosts.
cat "$tmp" > "$HOSTS" || die "cannot write $HOSTS"
update_server_config

if [ "$ACTION" = install ]; then
    echo "[*] pointed camera cloud hostnames at $IP"
    echo "[*] entries:"
    sed -n "/$BEGIN/,/$END/p" "$HOSTS"
    echo
    echo "[*] command/heartbeat server config:"
    sed -n '/^\[server\]/,/^\[other\]/p' "$CONFIG"
    echo
    echo "[*] resolution check:"
    if command -v getent >/dev/null 2>&1; then
        getent hosts api.v2.gdxp.com 2>&1 | sed -n '1,4p'
    else
        ping -c 1 -W 1 api.v2.gdxp.com 2>&1 | sed -n '1,4p' || true
    fi
    echo
    echo "[*] done. Reboot the camera or restart ciapp for a clean connection."
elif [ "$ACTION" = print ]; then
    echo
    echo "[*] command/heartbeat server config:"
    sed -n '/^\[server\]/,/^\[other\]/p' "$CONFIG"
else
    echo "[*] removed local AIWIT backend entries from $HOSTS"
    echo "[*] command/heartbeat server config:"
    sed -n '/^\[server\]/,/^\[other\]/p' "$CONFIG"
fi
