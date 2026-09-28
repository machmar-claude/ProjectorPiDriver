#!/usr/bin/env python3
"""Switch videos on the USB drive on and off.

A video is "on" when it sits in the drive's top folder (player.sh plays those)
and "off" when it has been moved into the drive's off/ folder.

The drive is mounted read-only so pulling it mid-show can't corrupt it, and
the web panel runs without root, so it can't remount. The panel therefore only
queues a request file; player.sh, which owns the mount, runs
`usb_files.py apply-request`: remount read-write, move, remount read-only,
then it restarts the playlist.

Usage: python3 usb_files.py apply-request
"""
import json
import os
import re
import subprocess
import sys
import time

MOUNT_POINT = "/media/usbvideo"
OFF_DIR = "off"
REQUEST = "/tmp/projektor-files-request.json"  # /tmp is emptied at boot
RESULT = "/tmp/projektor-files-result.json"
# Same extensions as VIDEO_RE in player.sh - keep the two in sync.
VIDEO_EXTS = {
    "mp4", "mkv", "avi", "mov", "m4v", "mpg", "mpeg", "wmv", "flv", "webm",
    "ts", "m2ts", "mts", "vob", "3gp", "divx", "ogv", "asf",
}


def is_video(name):
    return os.path.splitext(name)[1][1:].lower() in VIDEO_EXTS


def natural_key(name):
    # "clip2" sorts before "clip10".
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def mounted_device():
    try:
        with open("/proc/mounts") as f:
            for line in f:
                dev, mnt = line.split()[:2]
                if mnt == MOUNT_POINT:
                    return dev
    except OSError:
        pass
    return None


def drive_id(dev):
    """Filesystem UUID of dev - the same value player.sh keys the drive on."""
    by_uuid = "/dev/disk/by-uuid"
    try:
        real = os.path.realpath(dev)
        for name in os.listdir(by_uuid):
            if os.path.realpath(os.path.join(by_uuid, name)) == real:
                return name
    except OSError:
        pass
    return dev


def _videos(folder):
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return []
    return [(e.name, e.stat().st_size) for e in entries if e.is_file() and is_video(e.name)]


def listing():
    dev = mounted_device()
    if not dev:
        return {"mounted": False, "drive": None, "files": []}
    files = [{"name": n, "on": True, "size": s} for n, s in _videos(MOUNT_POINT)]
    files += [{"name": n, "on": False, "size": s}
              for n, s in _videos(os.path.join(MOUNT_POINT, OFF_DIR))]
    files.sort(key=lambda f: (natural_key(f["name"]), not f["on"]))
    return {"mounted": True, "drive": drive_id(dev), "files": files}


def pending():
    return os.path.exists(REQUEST)


def last_result():
    try:
        with open(RESULT) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_request(drive, turn_on, turn_off):
    """Queue moves for player.sh; returns the request id."""
    req_id = "%d-%d" % (time.time() * 1000, os.getpid())
    tmp = REQUEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"id": req_id, "drive": drive, "on": turn_on, "off": turn_off}, f)
    os.replace(tmp, REQUEST)
    return req_id


def _safe_name(name):
    return (isinstance(name, str) and name not in ("", ".", "..")
            and "/" not in name and "\0" not in name and is_video(name))


def _remount(mode):
    r = subprocess.run(["sudo", "mount", "-o", "remount," + mode, MOUNT_POINT],
                       capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


def _apply(req, result):
    errors = result["errors"]
    dev = mounted_device()
    if not dev or drive_id(dev) != req.get("drive"):
        errors.append("the USB drive changed or was unplugged, so nothing was moved")
        return
    off_dir = os.path.join(MOUNT_POINT, OFF_DIR)
    moves = []
    for names, src_dir, dst_dir in ((req.get("off", []), MOUNT_POINT, off_dir),
                                    (req.get("on", []), off_dir, MOUNT_POINT)):
        for name in names:
            if _safe_name(name):
                moves.append((name, os.path.join(src_dir, name), os.path.join(dst_dir, name)))
            else:
                errors.append("skipped %r: not a video file name" % (name,))
    if not moves:
        return

    ok, err = _remount("rw")
    if not ok:
        errors.append("could not make the drive writable: %s" % err)
        return
    try:
        if req.get("off") and not os.path.isdir(off_dir):
            try:
                os.mkdir(off_dir)
            except OSError as e:
                errors.append("could not create the off folder: %s" % e.strerror)
        for name, src, dst in moves:
            # Never overwrite: the drive's filesystem may also ignore case.
            if os.path.lexists(dst):
                errors.append("%s: a file with that name is already there" % name)
                continue
            try:
                os.rename(src, dst)
                result["moved"] += 1
            except OSError as e:
                errors.append("%s: %s" % (name, e.strerror))
        os.sync()
    finally:
        ok, err = _remount("ro")
        if not ok:
            errors.append("could not switch the drive back to read-only: %s" % err)


def apply_request():
    """Carry out the queued request; returns a one-line summary for the log."""
    try:
        with open(REQUEST) as f:
            req = json.load(f)
    except (OSError, ValueError):
        req = {}
    try:
        os.remove(REQUEST)
    except OSError:
        pass
    result = {"id": req.get("id"), "moved": 0, "errors": []}
    try:
        _apply(req, result)
    finally:
        result["finished"] = time.time()
        tmp = RESULT + ".tmp"
        with open(tmp, "w") as f:
            json.dump(result, f)
        os.replace(tmp, RESULT)
    summary = "files: %d moved" % result["moved"]
    if result["errors"]:
        summary += "; " + "; ".join(result["errors"])
    return summary


if __name__ == "__main__":
    if sys.argv[1:] != ["apply-request"]:
        sys.exit(__doc__.strip().splitlines()[-1])
    print(apply_request())
