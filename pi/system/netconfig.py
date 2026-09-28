#!/usr/bin/env python3
"""Wired network settings (eth0) for the Projektor Pi, applied as root.

The web panel runs without root, so it can't change the network itself. It
drops a request in /run/projektor-net/; projektor-net.path then starts
projektor-net.service, which runs `netconfig.py run` as root.

New settings go on trial first: applied with `nmcli --temporary` (so nothing
is written to disk) and switched back automatically unless the panel
confirms them in time - from the new address, which proves the Pi is
reachable there. Losing power mid-trial also brings the old settings back.
A reset to DHCP from a USB drive (see player.sh) skips the trial.

Installed root-owned as /usr/local/lib/projektor/netconfig.py. The panel
imports it for validate(), the file paths and the read-only helpers.
"""
import ipaddress
import json
import os
import subprocess
import sys
import tempfile
import time

DEVICE = "eth0"
STATE_DIR = "/run/projektor-net"  # owned by projektor (tmpfiles.d), emptied at boot
REQUEST = STATE_DIR + "/request.json"
KEEP = STATE_DIR + "/keep"
REVERT = STATE_DIR + "/revert"
STATUS = STATE_DIR + "/status.json"
TRIAL_SECONDS = 90
FIELDS = ("ipv4.method", "ipv4.addresses", "ipv4.gateway", "ipv4.dns")


def validate(req):
    """Checked settings from a request dict; raises ValueError with a readable reason."""
    method = req.get("method")
    if method == "dhcp":
        return {"method": "dhcp"}
    if method != "static":
        raise ValueError("choose DHCP or static")
    try:
        addr = ipaddress.IPv4Address(str(req.get("address", "")).strip())
    except ValueError:
        raise ValueError("the IP address isn't valid")
    prefix = req.get("prefix")
    if not isinstance(prefix, int) or isinstance(prefix, bool) or not 8 <= prefix <= 30:
        raise ValueError("the subnet must be between /8 and /30")
    net = ipaddress.IPv4Network("%s/%d" % (addr, prefix), strict=False)
    if (addr.is_loopback or addr.is_multicast or addr.is_unspecified or addr.is_reserved
            or addr in (net.network_address, net.broadcast_address)):
        raise ValueError("%s can't be used as the Pi's address" % addr)
    gateway = str(req.get("gateway") or "").strip()
    if gateway:
        try:
            gw = ipaddress.IPv4Address(gateway)
        except ValueError:
            raise ValueError("the gateway isn't a valid IP address")
        if gw not in net or gw == addr or gw in (net.network_address, net.broadcast_address):
            raise ValueError("the gateway must be another address inside %s" % net)
        gateway = str(gw)
    dns = req.get("dns") or []
    if not isinstance(dns, list) or len(dns) > 3:
        raise ValueError("give at most 3 DNS servers")
    servers = []
    for d in dns:
        try:
            servers.append(str(ipaddress.IPv4Address(str(d).strip())))
        except ValueError:
            raise ValueError("DNS server %r isn't a valid IP address" % (d,))
    return {"method": "static", "address": str(addr), "prefix": prefix,
            "gateway": gateway, "dns": servers}


def _nmcli(*args, timeout=120):
    return subprocess.run(["nmcli", *args], capture_output=True, text=True,
                          timeout=timeout, check=True).stdout


def connection():
    """Name of the NetworkManager profile for DEVICE."""
    name = _nmcli("-g", "GENERAL.CONNECTION", "device", "show", DEVICE).strip()
    if name:
        return name
    for line in _nmcli("-t", "-f", "NAME,TYPE", "connection", "show").splitlines():
        cname, _, ctype = line.rpartition(":")
        if ctype == "802-3-ethernet":
            return cname.replace("\\:", ":")
    raise RuntimeError("no wired connection profile found")


def profile(conn):
    """The profile's IPv4 settings as nmcli property values (in-memory, incl. a trial)."""
    values = _nmcli("-g", ",".join(FIELDS), "connection", "show", conn).split("\n")
    return dict(zip(FIELDS, values + [""] * len(FIELDS)))


def properties(settings):
    if settings["method"] == "dhcp":
        return {"ipv4.method": "auto", "ipv4.addresses": "", "ipv4.gateway": "", "ipv4.dns": ""}
    return {"ipv4.method": "manual",
            "ipv4.addresses": "%s/%d" % (settings["address"], settings["prefix"]),
            "ipv4.gateway": settings["gateway"],
            "ipv4.dns": ",".join(settings["dns"])}


def live():
    """What eth0 actually has right now."""
    out = {"address": "", "prefix": None, "gateway": "", "dns": []}
    try:
        info = json.loads(subprocess.run(["ip", "-j", "-4", "addr", "show", DEVICE],
                                         capture_output=True, text=True, timeout=10).stdout)
        addrs = info[0]["addr_info"] if info else []
        if addrs:
            out["address"], out["prefix"] = addrs[0]["local"], addrs[0]["prefixlen"]
        routes = json.loads(subprocess.run(["ip", "-j", "-4", "route", "show", "default", "dev", DEVICE],
                                           capture_output=True, text=True, timeout=10).stdout)
        if routes:
            out["gateway"] = routes[0].get("gateway", "")
        dns = _nmcli("-g", "IP4.DNS", "device", "show", DEVICE, timeout=10)
        out["dns"] = [d.strip() for d in dns.replace("|", " ").split() if d.strip()]
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        pass
    return out


def read_status():
    try:
        with open(STATUS) as f:
            status = json.load(f)
    except (OSError, ValueError):
        return None
    now = time.time()
    status["age"] = now - status.get("updated", now)
    if status.get("state") == "trial":
        status["remaining"] = max(0, status.get("deadline", now) - now)
    return status


# --- root side ---------------------------------------------------------------

def _write_status(**status):
    # The folder belongs to projektor: write a fresh temp file and rename it
    # over, so a planted symlink is replaced rather than followed.
    status["updated"] = time.time()
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".status-")
    with os.fdopen(fd, "w") as f:
        json.dump(status, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, STATUS)


def _take(path):
    """Read and delete a file the panel dropped; None if there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd) as f:
        data = f.read(4096)
    _remove(path)  # after closing it
    return data


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _modify(conn, props, temporary=False):
    args = ["connection", "modify"] + (["--temporary"] if temporary else []) + [conn]
    for key, value in props.items():
        args += [key, value]
    _nmcli(*args)


def _switch(conn, props, temporary):
    _modify(conn, props, temporary)
    _nmcli("connection", "up", conn)  # the link drops for a moment


def _error_text(e):
    if isinstance(e, subprocess.CalledProcessError):
        return (e.stderr or e.stdout or str(e)).strip().splitlines()[-1]
    return str(e)


def run():
    raw = _take(REQUEST)
    if raw is None:
        return
    req_id = ""
    try:
        req = json.loads(raw)
        req_id = str(req.get("id", ""))[:64]
        settings = validate(req)
        trial = min(600, max(30, int(req.get("trial_seconds", TRIAL_SECONDS))))
    except (ValueError, TypeError, AttributeError) as e:
        _write_status(state="error", id=req_id, message=str(e))
        return
    try:
        _run(req, req_id, settings, trial)
    except Exception as e:  # always leave the panel an answer
        _write_status(state="error", id=req_id, message=_error_text(e))
        raise


def _run(req, req_id, settings, trial):
    conn = connection()
    old = profile(conn)
    new = properties(settings)
    for flag in (KEEP, REVERT):
        _remove(flag)  # stale answers from an earlier trial

    if not req.get("trial", True):
        # Recovery reset from the USB drive: straight to disk, no trial.
        if old["ipv4.method"] == new["ipv4.method"] == "auto":
            _write_status(state="applied", id=req_id, settings=settings, message="already on DHCP")
            return
        _switch(conn, new, temporary=False)
        _write_status(state="applied", id=req_id, settings=settings)
        return

    try:
        _switch(conn, new, temporary=True)
    except (subprocess.SubprocessError, OSError) as e:
        _switch(conn, old, temporary=False)
        _write_status(state="reverted", id=req_id, settings=settings,
                      message="the new settings didn't come up (%s), so the old ones are back" % _error_text(e))
        return
    deadline = time.time() + trial
    _write_status(state="trial", id=req_id, settings=settings, deadline=deadline)
    reason = "they weren't confirmed in time"
    while time.time() < deadline:
        if _take(KEEP) is not None:
            _modify(conn, new)  # now write them to disk
            _write_status(state="kept", id=req_id, settings=settings)
            return
        if _take(REVERT) is not None:
            reason = "you chose to revert"
            break
        time.sleep(0.5)
    _switch(conn, old, temporary=False)
    _write_status(state="reverted", id=req_id, settings=settings,
                  message="back to the previous settings: " + reason)


if __name__ == "__main__":
    if sys.argv[1:] != ["run"]:
        sys.exit("usage: netconfig.py run   (as root, from projektor-net.service)")
    run()
