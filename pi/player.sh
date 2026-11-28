#!/bin/bash
#
# Projektor player supervisor.
#
#   USB drive plugged in -> shuffle every video in the drive's root folder, forever.
#                           Videos moved into the drive's off/ folder are skipped.
#   No USB drive         -> play the RTSP stream from rtsp_url.txt.
#
# That is the "auto" source. The web panel can also pin the source to usb
# (test pattern when there's no drive), stream, or the test pattern.
#
# Polls every few seconds, so hot-plugging a drive switches sources with no reboot.
# Started from crontab (@reboot). Replaces the old start_rtsp_stream.sh.

export DISPLAY=:0

RTSP_FILE=/home/projektor/rtsp_url.txt
IDLE_PATTERN=/home/projektor/idle_pattern.xbm
PATTERN_TOOL=/home/projektor/make_idle_pattern.py
MARGINS_TOOL=/home/projektor/display_margins.py
FILES_TOOL=/home/projektor/usb_files.py
FILES_REQUEST=/tmp/projektor-files-request.json   # queued by the web panel
FIT_FILE=/home/projektor/video_fit.txt            # fit | stretch | fill, set by the web panel
SOURCE_FILE=/home/projektor/source_mode.txt       # auto | usb | stream | pattern, set by the web panel
NET_REQUEST=/run/projektor-net/request.json       # applied by projektor-net.service (root)
# Art-Net (artnet.py): while a desk is in charge it writes these, and they win
# over the panel's source and fit. It sends SIGUSR1 to the PID below to wake us.
ARTNET_SOURCE=/tmp/projektor-artnet-source
ARTNET_FIT=/tmp/projektor-artnet-fit
ARTNET_PAUSED=/tmp/projektor-artnet-paused        # exists while the desk holds playback paused
PID_FILE=/tmp/projektor-player.pid
# VLC's command interface, loopback only: artnet.py uses it for clip, pause and speed.
VLC_CONTROL=(-I cli --lua-config 'cli={host="127.0.0.1:4212"}')
MOUNT_POINT=/media/usbvideo
LOG=/home/projektor/player.log
LOCK=/tmp/projektor-player.lock
POLL=3
RETRY_WAIT=10
# Same extensions as VIDEO_EXTS in usb_files.py - keep the two in sync.
VIDEO_RE='.*\.(mp4|mkv|avi|mov|m4v|mpg|mpeg|wmv|flv|webm|ts|m2ts|mts|vob|3gp|divx|ogv|asf)'

VLC_PID=""
CURRENT_KEY=""
LAST_START=0
NET_RESET_DRIVE=""   # UUID of the drive a network reset was last requested for
X_MISSES=0           # consecutive polls on which X didn't answer
LAST_X_RESTART=0
IDLE_CHECKS=0        # consecutive checks on which VLC used almost no CPU
LAST_TICKS=""
LAST_TICK_CHECK=0
PATTERN_TEXT=""      # what the pattern file currently says (refresh_pattern)

log() {
    # Keep the log from growing without bound across long uptimes.
    [ -f "$LOG" ] && [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt 1000000 ] && tail -n 200 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
    echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"
}

# --- USB discovery -----------------------------------------------------------

# Echo every partition (or whole-disk filesystem) on a USB-attached disk.
# Uses lsblk -P pair output: raw mode collapses empty columns and shifts fields.
usb_candidates() {
    local NAME TYPE TRAN FSTYPE line
    while read -r line; do
        NAME=""; TYPE=""; TRAN=""; FSTYPE=""
        eval "$line"
        [ "$TYPE" = disk ] && [ "$TRAN" = usb ] || continue
        # A whole-disk filesystem with no partition table is valid too.
        case "$FSTYPE" in
            vfat|exfat|ntfs|ext2|ext3|ext4|hfsplus|udf) echo "$NAME" ;;
        esac
        local disk="$NAME" pline PNAME PTYPE PFSTYPE
        while read -r pline; do
            PNAME=""; PTYPE=""; PFSTYPE=""
            eval "$(echo "$pline" | sed 's/^NAME=/PNAME=/;s/ TYPE=/ PTYPE=/;s/ FSTYPE=/ PFSTYPE=/')"
            [ "$PTYPE" = part ] || continue
            case "$PFSTYPE" in
                vfat|exfat|ntfs|ext2|ext3|ext4|hfsplus|udf) echo "$PNAME" ;;
            esac
        done < <(lsblk -Ppo NAME,TYPE,FSTYPE "$disk" 2>/dev/null)
    done < <(lsblk -Ppo NAME,TYPE,TRAN,FSTYPE 2>/dev/null)
}

unmount_usb() {
    mountpoint -q "$MOUNT_POINT" 2>/dev/null && sudo umount -l "$MOUNT_POINT" 2>/dev/null
}

# Mount read-only, so yanking the drive mid-playback can never corrupt it.
mount_usb() {
    local dev="$1" fs opts
    fs=$(lsblk -rnpo FSTYPE "$dev" 2>/dev/null | head -1)
    sudo modprobe exfat  2>/dev/null
    sudo modprobe ntfs3  2>/dev/null
    sudo mkdir -p "$MOUNT_POINT" 2>/dev/null
    unmount_usb
    opts="ro,noatime"
    case "$fs" in
        vfat|exfat) opts="$opts,uid=$(id -u),gid=$(id -g),iocharset=utf8" ;;
        ntfs)       opts="$opts,uid=$(id -u),gid=$(id -g)"
                    sudo mount -t ntfs3 -o "$opts" "$dev" "$MOUNT_POINT" 2>/dev/null && return 0
                    # Fall back to the FUSE driver if ntfs3 refuses (e.g. dirty volume).
                    sudo mount -t ntfs-3g -o ro "$dev" "$MOUNT_POINT" 2>/dev/null && return 0
                    return 1 ;;
    esac
    sudo mount -o "$opts" "$dev" "$MOUNT_POINT" 2>/dev/null
}

# Root folder only, as asked - no recursion into subdirectories.
list_videos() {
    find "$MOUNT_POINT" -maxdepth 1 -type f -regextype posix-extended -iregex "$VIDEO_RE" 2>/dev/null | sort
}

# Videos switched off from the web panel.
list_off_videos() {
    find "$MOUNT_POINT/off" -maxdepth 1 -type f -regextype posix-extended -iregex "$VIDEO_RE" 2>/dev/null
}

# Mount USB candidates in turn; keep the first one that holds videos, switched
# on or off. Echoes the drive's UUID on success.
find_usb_source() {
    local dev uuid cur
    # Fast path: already mounted and the drive is still attached, so leave the
    # mount alone. Remounting on every poll would yank the filesystem out from
    # under a playing VLC.
    if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
        cur=$(findmnt -nro SOURCE --target "$MOUNT_POINT" 2>/dev/null | head -1)
        if [ -n "$cur" ] && usb_candidates | grep -qxF "$cur"; then
            uuid=$(lsblk -rnpo UUID "$cur" 2>/dev/null | head -1)
            echo "${uuid:-$cur}"
            return 0
        fi
        # Drive was pulled, or the mount went stale.
        unmount_usb
    fi

    for dev in $(usb_candidates); do
        mount_usb "$dev" || continue
        if [ -n "$(list_videos | head -1)$(list_off_videos | head -1)" ]; then
            uuid=$(lsblk -rnpo UUID "$dev" 2>/dev/null | head -1)
            echo "${uuid:-$dev}"
            return 0
        fi
        unmount_usb
    done
    return 1
}

# Recovery for a Pi lost on the network (say, a static address that doesn't fit
# this venue): a file named network-reset or network-reset.txt in the top folder
# of the drive with UUID $1 puts the network back on DHCP. Once per plug-in; the
# root helper does nothing if DHCP is already on.
check_network_reset() {
    if [ -z "$1" ]; then
        NET_RESET_DRIVE=""
        return
    fi
    [ "$1" = "$NET_RESET_DRIVE" ] && return
    [ -e "$MOUNT_POINT/network-reset" ] || [ -e "$MOUNT_POINT/network-reset.txt" ] || return
    NET_RESET_DRIVE="$1"
    if printf '{"id": "usb-reset", "method": "dhcp", "trial": false}\n' > "$NET_REQUEST.tmp" &&
       mv "$NET_REQUEST.tmp" "$NET_REQUEST"; then
        log "network: reset to DHCP requested by the USB drive"
    else
        log "network: could not request a reset to DHCP"
    fi
}

# --- display -----------------------------------------------------------------

# Never blank or power down the output (the X config disables it too; this
# covers an X server that came up without it). Then paint the focus pattern on
# the root window: VLC's fullscreen window hides it while playing, so it shows
# exactly when nothing is on screen. Separate xset calls, so one unsupported
# option can't stop the others. Last, re-apply the picture-edge margins saved
# from the web panel: X forgets them whenever it restarts.
setup_display() {
    xset s off     >/dev/null 2>&1
    xset s noblank >/dev/null 2>&1
    xset -dpms     >/dev/null 2>&1
    [ -f "$IDLE_PATTERN" ] && xsetroot -bitmap "$IDLE_PATTERN" -fg white -bg black 2>/dev/null
    local err
    err=$(python3 "$MARGINS_TOOL" apply 2>&1) || log "display: ${err:-could not apply the output or picture margins}"
}

# The focus pattern shows the Pi's IPv4 address(es) under the target, so the
# panel can be found on any network. Rebuilds the pattern file when they
# change (DHCP, a static address from the panel, a cable pulled) and returns 0
# then; 1 when nothing changed. Painting it is the caller's job.
refresh_pattern() {
    local ips=()
    mapfile -t ips < <(ip -4 -o addr show scope global 2>/dev/null |
                       awk '{ split($4, a, "/"); print a[1] }' | head -n 2)
    [ ${#ips[@]} -gt 0 ] || ips=("NO NETWORK")
    [ "${ips[*]}" = "$PATTERN_TEXT" ] && return 1
    PATTERN_TEXT="${ips[*]}"  # set either way: a failure is logged once, not every poll
    python3 "$PATTERN_TOOL" "$IDLE_PATTERN" "${ips[@]}" 2>/dev/null || {
        log "could not rebuild the test pattern for ${PATTERN_TEXT}"
        return 1
    }
    log "pattern: showing ${PATTERN_TEXT}"
}

# Recover from an X server crash. lightdm only logs in automatically when it
# starts: after a crash it shows a login screen and waits, so the projector
# would sit on a password prompt. Restarting lightdm logs in again. Two misses
# in a row, so a blip doesn't trigger it; at most one restart per 30 s, so a
# broken display manager isn't hammered. Returns 0 when X is usable.
ensure_display() {
    if xset q >/dev/null 2>&1; then
        X_MISSES=0
        return 0
    fi
    X_MISSES=$((X_MISSES + 1))
    [ "$X_MISSES" -ge 2 ] || return 1
    local now
    now=$(date +%s)
    [ $((now - LAST_X_RESTART)) -ge 30 ] || return 1
    LAST_X_RESTART=$now
    log "display: X is gone, restarting the display manager"
    stop_vlc
    sudo systemctl restart lightdm
    for _ in $(seq 1 30); do
        xset q >/dev/null 2>&1 && break
        sleep 1
    done
    if ! xset q >/dev/null 2>&1; then
        log "display: still down after the restart"
        return 1
    fi
    X_MISSES=0
    CURRENT_KEY=""  # whatever was on screen has to be started again
    setup_display
    log "display: back"
}

# --- playback ----------------------------------------------------------------

stop_vlc() {
    if [ -n "$VLC_PID" ] && kill -0 "$VLC_PID" 2>/dev/null; then
        kill "$VLC_PID" 2>/dev/null
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            kill -0 "$VLC_PID" 2>/dev/null || break
            sleep 0.3
        done
        kill -9 "$VLC_PID" 2>/dev/null
    fi
    VLC_PID=""
}

# Echo the word saved in file $1 if it is one of the remaining arguments,
# else the first of them (the default).
read_choice() {
    local file="$1" value choice
    shift
    value=$(tr -d '[:space:]' 2>/dev/null < "$file")  # stderr first: a missing file is fine
    for choice in "$@"; do
        [ "$value" = "$choice" ] && { echo "$value"; return; }
    done
    echo "$1"
}

# VLC geometry flags for fit mode $1. The projector shows the 720x480 output
# as 4:3, so pixels aren't square: --monitor-par gives VLC their shape
# (reshaped by the picture margins). Then:
#   fit     - whole video, black bars where the shapes differ
#   stretch - force the video to the frame's shape (distorts)
#   fill    - crop the video to the frame's shape (cuts edges off)
video_args() {
    local par frame
    read -r par frame < <(python3 "$MARGINS_TOOL" aspect 2>/dev/null)
    [ -n "$frame" ] || { par=8:9; frame=4:3; }
    VIDEO_ARGS=(--monitor-par "$par")
    case "$1" in
        stretch) VIDEO_ARGS+=(--aspect-ratio "$frame") ;;
        fill)    VIDEO_ARGS+=(--crop "$frame") ;;
    esac
}

play_usb() {
    local files=()
    mapfile -t files < <(list_videos)
    [ ${#files[@]} -eq 0 ] && return 1
    log "USB: playing ${#files[@]} video(s) shuffled on endless loop"
    video_args "$1"
    # --loop repeats the playlist forever, --random shuffles it.
    vlc "${VLC_CONTROL[@]}" --no-video-title-show --fullscreen --video-on-top \
        --loop --random --no-osd --quiet "${VIDEO_ARGS[@]}" \
        "${files[@]}" >/dev/null 2>&1 </dev/null &
    VLC_PID=$!
}

play_rtsp() {
    local url="$1"
    log "RTSP: playing $url"
    video_args "$2"
    vlc "${VLC_CONTROL[@]}" --no-video-title-show --fullscreen --video-on-top "${VIDEO_ARGS[@]}" \
        "$url" >/dev/null 2>&1 </dev/null &
    VLC_PID=$!
}

# True once VLC has been alive but idle for $1 checks in a row (checks are at
# least 2 s apart). Playing video costs 15+ CPU ticks a second on this Pi; a
# hung VLC uses next to none. It hangs now and then when the next clip has a
# different resolution, and a dropped stream never reconnects by itself.
vlc_stalled() {
    [ $((SECONDS - LAST_TICK_CHECK)) -ge 2 ] || return 1
    LAST_TICK_CHECK=$SECONDS
    local ticks
    ticks=$(awk '{print $14 + $15}' "/proc/$VLC_PID/stat" 2>/dev/null)
    [ -n "$ticks" ] || return 1
    if [ -n "$LAST_TICKS" ] && [ $((ticks - LAST_TICKS)) -lt 3 ] && [ ! -e "$ARTNET_PAUSED" ]; then
        IDLE_CHECKS=$((IDLE_CHECKS + 1))
    else
        IDLE_CHECKS=0
    fi
    LAST_TICKS=$ticks
    [ "$IDLE_CHECKS" -ge "$1" ]
}

# Sleep, but return at once when artnet.py signals a change (SIGUSR1).
nap() {
    sleep "$1" &
    wait $! 2>/dev/null
    kill $! 2>/dev/null
}

cleanup() {
    stop_vlc
    unmount_usb
    exit 0
}

# --- main loop ---------------------------------------------------------------

main() {
    trap cleanup INT TERM
    trap : USR1   # only there to interrupt nap
    echo $$ > "$PID_FILE"

    # Wait for X, and don't fight an instance left over from a previous boot.
    for _ in $(seq 1 60); do
        xset q >/dev/null 2>&1 && break
        sleep 1
    done
    pkill -f 'vlc .*rtsp://' 2>/dev/null
    setup_display                     # sets the output mode, which the pattern is sized to
    refresh_pattern && setup_display
    rm -f "$FILES_REQUEST"  # queued before this start: stale
    log "supervisor started"

    while true; do
        local uuid="" url="" want_key="" src fit play usb_ok=""

        # Nothing can be shown without X; check again in a second.
        ensure_display || { sleep 1; continue; }

        # New address: repaint at once only while no VLC is up, so nothing is
        # drawn behind playing video. Otherwise the next setup_display paints it.
        if refresh_pattern && ! { [ -n "$VLC_PID" ] && kill -0 "$VLC_PID" 2>/dev/null; }; then
            xsetroot -bitmap "$IDLE_PATTERN" -fg white -bg black 2>/dev/null
        fi

        # File on/off changes queued by the web panel: apply them (the drive is
        # writable only while this runs). A playing USB playlist restarts.
        if [ -f "$FILES_REQUEST" ]; then
            case "$CURRENT_KEY" in usb\|*) stop_vlc; CURRENT_KEY="" ;; esac
            log "$(python3 "$FILES_TOOL" apply-request 2>&1 | tail -1)"
        fi

        # Source and fit mode are part of the key, so changing either restarts
        # playback. The drive stays mounted in every mode (even with all its
        # videos switched off), so the panel can always list it.
        src=$(read_choice "$ARTNET_SOURCE" panel auto usb stream pattern)
        [ "$src" = panel ] && src=$(read_choice "$SOURCE_FILE" auto usb stream pattern)
        fit=$(read_choice "$ARTNET_FIT" panel fit stretch fill)
        [ "$fit" = panel ] && fit=$(read_choice "$FIT_FILE" fit stretch fill)
        uuid=$(find_usb_source) || unmount_usb
        check_network_reset "$uuid"
        [ -n "$uuid" ] && [ -n "$(list_videos | head -1)" ] && usb_ok=1
        case "$src" in
            auto)    if [ -n "$usb_ok" ]; then play=usb; else play=rtsp; fi ;;
            usb)     if [ -n "$usb_ok" ]; then play=usb; else play=pattern; fi ;;
            stream)  play=rtsp ;;
            pattern) play=pattern ;;
        esac
        case "$play" in
            usb)     want_key="usb|$uuid|$fit" ;;
            rtsp)    url=$(cat "$RTSP_FILE" 2>/dev/null | tr -d '\r' | head -1)
                     url=$(echo "$url" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
                     want_key="rtsp|$url|$fit" ;;
            pattern) want_key="pattern" ;;
        esac

        # Restart when the source changes, or when VLC has died on us. The
        # test pattern needs no VLC at all: it is the root window behind it.
        local vlc_alive=0
        [ -n "$VLC_PID" ] && kill -0 "$VLC_PID" 2>/dev/null && vlc_alive=1

        if [ "$want_key" != "$CURRENT_KEY" ]; then
            stop_vlc
            CURRENT_KEY="$want_key"
            LAST_START=0
        elif [ "$want_key" = pattern ]; then
            nap "$POLL"
            continue
        elif [ "$vlc_alive" = 1 ]; then
            # USB video should never sit idle: 3 checks (about 9 s). The stream
            # gets a minute, then a fresh connection attempt.
            local patience=3
            case "$want_key" in rtsp\|*) patience=20 ;; esac
            if vlc_stalled "$patience"; then
                log "playback stalled, restarting it"
                stop_vlc
                LAST_START=0
            else
                nap "$POLL"
                continue
            fi
        fi

        # Back off so an unreachable stream doesn't get hammered.
        local now
        now=$(date +%s)
        if [ $((now - LAST_START)) -lt "$RETRY_WAIT" ]; then
            nap "$POLL"
            continue
        fi
        LAST_START=$now
        IDLE_CHECKS=0
        LAST_TICKS=""
        setup_display

        case "$want_key" in
            usb\|*)  play_usb "$fit" || CURRENT_KEY="" ;;
            rtsp\|*) if [ -n "$url" ]; then play_rtsp "$url" "$fit"; else log "no RTSP url set"; fi ;;
            pattern) log "PATTERN: showing the test pattern" ;;
        esac

        nap "$POLL"
    done
}

# Only run when executed, not when sourced (keeps the functions testable).
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    exec 9>"$LOCK"
    # Wait a little: a stopped supervisor's last sleep child holds the lock for up to $POLL s.
    flock -w 10 9 || { echo "another player supervisor is already running"; exit 1; }
    main
fi
