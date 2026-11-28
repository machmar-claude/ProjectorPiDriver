#!/usr/bin/env python3
"""Art-Net receiver: a lighting desk drives the projector as a 7-channel fixture.

    1 dimmer     0 black .. 255 full
    2 strobe     0-9 open, 10-255 slow .. fast
    3 source     0-9 panel decides, then auto / usb / stream / pattern
    4 clip       0 shuffle everything, N loop clip N (order of the Files list)
    5 transport  0-9 play, 10-79 play reversed, 80-149 pause, 150-255 restart
    6 speed      0-9 normal, 10-255 = 0.25x .. 2x (1x in the middle)
    7 fit        0-9 panel decides, then fit / stretch / fill

Runs as the projektor user (UDP 6454 needs no root), started by
projektor-artnet.service. Settings come from artnet.json, written by the web
panel; nothing is acted on unless "enabled" is true.

How each channel reaches the picture:
  dimmer, strobe  the display's gamma ramp (XRandR), set from here directly.
                  Never by putting a window over the video: that crashes X.
  source, fit     override files in /tmp that player.sh reads before the
                  panel's own settings, plus SIGUSR1 to wake it at once.
  clip, transport, speed
                  VLC's command interface on 127.0.0.1:4212 (player.sh starts
                  VLC with it). Reverse needs a reversed copy of the clip in
                  the drive's rev/ folder, under the same file name: VLC can't
                  play backwards.
"""
import ctypes
import ctypes.util
import json
import os
import re
import signal
import socket
import struct
import threading
import time
import urllib.parse

import display_margins

HOME = "/home/projektor"
CONFIG = HOME + "/artnet.json"
STATUS = "/tmp/projektor-artnet-status.json"
SOURCE_OVERRIDE = "/tmp/projektor-artnet-source"  # read by player.sh
FIT_OVERRIDE = "/tmp/projektor-artnet-fit"
PAUSED_FLAG = "/tmp/projektor-artnet-paused"       # tells player.sh's stall watchdog to wait
PLAYER_PID = "/tmp/projektor-player.pid"
REVERSED_DIR = "/media/usbvideo/rev"
VLC_ADDRESS = ("127.0.0.1", 4212)
PORT = 6454
CHANNELS = ("dimmer", "strobe", "source", "clip", "transport", "speed", "fit")
SOURCES = ("auto", "usb", "stream", "pattern")
FITS = ("fit", "stretch", "fill")
MAX_RATE = 2.0        # measured: 3x and up drop frames on the Pi 2
LOSS_SECONDS = 3      # no packets for this long = signal lost
DEFAULTS = {"enabled": False, "universe": 0, "address": 1, "on_loss": "hold", "strobe_max_hz": 12}


# --- settings (shared with the web panel) -------------------------------------

def clean_config(raw):
    """Validated settings; raises ValueError with a readable reason."""
    cfg = dict(DEFAULTS)
    cfg.update({k: raw[k] for k in DEFAULTS if k in raw})

    def whole(key, low, high, what):
        v = cfg[key]
        if not isinstance(v, int) or isinstance(v, bool) or not low <= v <= high:
            raise ValueError("%s must be a whole number from %d to %d" % (what, low, high))

    if not isinstance(cfg["enabled"], bool):
        raise ValueError("enabled must be on or off")
    whole("universe", 0, 32767, "the universe")
    whole("address", 1, 512 - len(CHANNELS) + 1, "the start address")
    whole("strobe_max_hz", 1, 20, "the fastest strobe")
    if cfg["on_loss"] not in ("hold", "release"):
        raise ValueError("on signal loss must be hold or release")
    return cfg


def load_config():
    try:
        with open(CONFIG) as f:
            return clean_config(json.load(f))
    except (OSError, ValueError, TypeError, AttributeError):
        return dict(DEFAULTS)


def save_config(cfg):
    tmp = CONFIG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f)
    os.replace(tmp, CONFIG)


def read_status():
    try:
        with open(STATUS) as f:
            status = json.load(f)
    except (OSError, ValueError):
        return None
    status["age"] = time.time() - status.get("time", 0)
    return status


# --- channel values -> meaning -------------------------------------------------

def band(value, names):
    """0-9 = None (leave it to the panel); the rest split evenly over names."""
    if value < 10:
        return None
    return names[min(len(names) - 1, (value - 10) * len(names) // 246)]


def decode(ch, strobe_max_hz):
    v = dict(zip(CHANNELS, ch))
    t = v["transport"]
    s = v["speed"]
    if s < 10:
        rate = 1.0
    elif s <= 132:
        rate = 0.25 * 4 ** ((s - 10) / 122.0)           # 0.25x .. 1x
    else:
        rate = MAX_RATE ** ((s - 132) / 123.0)          # 1x .. 2x
    return {
        "dimmer": v["dimmer"] / 255.0,
        "strobe_hz": 0.0 if v["strobe"] < 10 else round(1 + (v["strobe"] - 10) / 245.0 * (strobe_max_hz - 1), 1),
        "source": band(v["source"], SOURCES),
        "clip": v["clip"],
        "transport": "play" if t < 10 else "reverse" if t < 80 else "pause" if t < 150 else "restart",
        "speed": round(rate * 20) / 20.0,               # 0.05 steps: don't flood VLC
        "fit": band(v["fit"], FITS),
    }


def natural_key(name):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


# --- Art-Net packets ------------------------------------------------------------

def parse_dmx(packet):
    """(port address, data) of an ArtDmx packet, else None."""
    if len(packet) < 18 or packet[:8] != b"Art-Net\0" or packet[8:10] != b"\x00\x50":
        return None
    length = struct.unpack(">H", packet[16:18])[0]
    return packet[14] | (packet[15] << 8), packet[18:18 + length]


def is_poll(packet):
    return len(packet) >= 10 and packet[:8] == b"Art-Net\0" and packet[8:10] == b"\x00\x20"


def poll_reply(my_ip, universe):
    """ArtPollReply, so desks and tools list this Pi as a node."""
    p = bytearray(239)
    p[0:8] = b"Art-Net\0"
    p[8:10] = b"\x00\x21"
    p[10:14] = socket.inet_aton(my_ip)
    p[14:16] = struct.pack("<H", PORT)
    p[18] = (universe >> 8) & 0x7F           # NetSwitch
    p[19] = (universe >> 4) & 0x0F           # SubSwitch
    p[23] = 0xD0                             # indicators normal, address set from the panel
    p[26:26 + 9] = b"Projektor"
    p[44:44 + 21] = b"Projektor Pi (7 ch.)\0"
    p[108:108 + 16] = b"#0001 [0001] OK\0"
    p[173] = 1                               # one port
    p[174] = 0x80                            # it takes DMX from Art-Net
    p[182] = 0x80                            # data is being used
    p[190] = universe & 0x0F                 # SwOut
    return bytes(p)


# --- brightness -----------------------------------------------------------------

class _Resources(ctypes.Structure):
    _fields_ = [("timestamp", ctypes.c_ulong), ("config_timestamp", ctypes.c_ulong),
                ("ncrtc", ctypes.c_int), ("crtcs", ctypes.POINTER(ctypes.c_ulong)),
                ("noutput", ctypes.c_int), ("outputs", ctypes.POINTER(ctypes.c_ulong))]


class _OutputInfo(ctypes.Structure):
    _fields_ = [("timestamp", ctypes.c_ulong), ("crtc", ctypes.c_ulong), ("name", ctypes.c_char_p)]


class _CrtcGamma(ctypes.Structure):
    _fields_ = [("size", ctypes.c_int), ("red", ctypes.POINTER(ctypes.c_ushort)),
                ("green", ctypes.POINTER(ctypes.c_ushort)), ("blue", ctypes.POINTER(ctypes.c_ushort))]


class Brightness:
    """Scales the output's gamma ramp, like `xrandr --brightness`, but cheap
    enough to call 50 times a second. If X goes away, Xlib ends this process
    and systemd starts it again."""

    def __init__(self):
        x = ctypes.CDLL(ctypes.util.find_library("X11"))
        r = ctypes.CDLL(ctypes.util.find_library("Xrandr"))
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XDefaultRootWindow.restype = ctypes.c_ulong
        x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        x.XFlush.argtypes = [ctypes.c_void_p]
        r.XRRGetScreenResourcesCurrent.restype = ctypes.POINTER(_Resources)
        r.XRRGetScreenResourcesCurrent.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        r.XRRGetOutputInfo.restype = ctypes.POINTER(_OutputInfo)
        r.XRRGetOutputInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Resources), ctypes.c_ulong]
        r.XRRGetCrtcGammaSize.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        r.XRRAllocGamma.restype = ctypes.POINTER(_CrtcGamma)
        r.XRRAllocGamma.argtypes = [ctypes.c_int]
        r.XRRSetCrtcGamma.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_CrtcGamma)]
        self._x, self._r = x, r
        self._dpy = x.XOpenDisplay(os.environ.get("DISPLAY", ":0").encode())
        if not self._dpy:
            raise RuntimeError("X isn't up")
        res = r.XRRGetScreenResourcesCurrent(self._dpy, x.XDefaultRootWindow(self._dpy))
        output = display_margins.output()["name"]
        self._crtc = 0
        for i in range(res.contents.noutput):
            info = r.XRRGetOutputInfo(self._dpy, res, res.contents.outputs[i]).contents
            if info.name == output.encode() and info.crtc:
                self._crtc = info.crtc
        if not self._crtc:
            raise RuntimeError("output %s has no CRTC" % output)
        self._size = r.XRRGetCrtcGammaSize(self._dpy, self._crtc)
        self._ramps = {}   # level 0..255 -> gamma struct, built once each
        self._level = None

    def set(self, level):
        """level 0.0 (black) .. 1.0 (normal)."""
        step = max(0, min(255, int(round(level * 255))))
        if step == self._level:
            return
        ramp = self._ramps.get(step)
        if ramp is None:
            ramp = self._r.XRRAllocGamma(self._size)
            top = self._size - 1
            for i in range(self._size):
                value = 65535 * i * step // (top * 255)
                ramp.contents.red[i] = ramp.contents.green[i] = ramp.contents.blue[i] = value
            self._ramps[step] = ramp
        self._r.XRRSetCrtcGamma(self._dpy, self._crtc, ramp)
        self._x.XFlush(self._dpy)
        self._level = step


# --- VLC --------------------------------------------------------------------------

class Vlc:
    """Talks to VLC's Lua command interface. Any error drops the connection;
    the caller then treats everything it applied as unknown."""

    def __init__(self):
        self._sock = None

    def _read(self):
        data = b""
        try:
            while not data.endswith(b"> "):
                chunk = self._sock.recv(65536)
                if not chunk:
                    raise OSError("closed")
                data += chunk
        except socket.timeout:
            pass
        return data.decode(errors="replace").replace("\r", "")

    def cmd(self, text):
        try:
            if self._sock is None:
                self._sock = socket.create_connection(VLC_ADDRESS, timeout=1)
                self._sock.settimeout(1)
                self._read()                       # greeting
            self._sock.sendall(text.encode() + b"\n")
            return self._read().rsplit("> ", 1)[0].strip()
        except OSError:
            self.close()
            return None

    def close(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None

    @property
    def connected(self):
        return self._sock is not None

    def number(self, text):
        m = re.search(r"-?\d+", self.cmd(text) or "")
        return int(m.group()) if m else None

    def playlist(self):
        """[(id, name, is the current item)] in playlist order."""
        items = []
        for line in (self.cmd("playlist") or "").split("\n"):
            m = re.match(r"\|\s{2,}(\*?)(\d+) - (.*?)(?: \(\d+:\d\d:\d\d\))?(?: \[played \d+ times?\])?$", line)
            if m:
                items.append((int(m.group(2)), m.group(3), bool(m.group(1))))
        return items

    def wait_current(self, item_id, timeout=2.5):
        """Wait until item_id is the one playing. A seek sent before that goes
        to the old item, and deleting the item still playing stops VLC."""
        end = time.time() + timeout
        while time.time() < end:
            if any(i == item_id and current for i, _, current in self.playlist()):
                time.sleep(0.2)
                return True
            time.sleep(0.1)
        return False

    def state(self):
        """"playing", "paused", or None while VLC is stopped or loading an item."""
        m = re.search(r"state (playing|paused)", self.cmd("status") or "")
        return m.group(1) if m else None


class Playback:
    """Keeps VLC in line with the clip, transport and speed channels."""

    def __init__(self):
        self.vlc = Vlc()
        self.applied = {}        # what VLC was last told
        self.reverse = None      # {"id": twin's playlist id, "name": clip name} while reversed
        self.note = ""
        self.toggled = 0.0       # when "pause" was last sent

    def forget(self):
        self.applied = {}
        self.reverse = None
        self._flag_paused(False)

    @staticmethod
    def _flag_paused(paused):
        try:
            if paused:
                open(PAUSED_FLAG, "w").close()
            else:
                os.remove(PAUSED_FLAG)
        except OSError:
            pass

    def release(self):
        """Back to plain shuffle at normal speed, once."""
        if self.applied or self.reverse:
            self._leave_reverse()
            for c in ("rate 1", "repeat off", "random on"):
                self.vlc.cmd(c)
            if self.vlc.state() == "paused":
                self.vlc.cmd("pause")
        self.forget()

    def sync(self, want):
        v, a = self.vlc, self.applied
        if v.cmd("is_playing") is None:      # also (re)connects
            self.forget()
            self.note = "VLC isn't running"
            return
        if self.note == "VLC isn't running":
            self.note = ""
        reverse = want["transport"] == "reverse"

        if want["clip"] != a.get("clip"):
            self.note = ""
            self._leave_reverse()
            if want["clip"] == 0:
                v.cmd("repeat off")
                v.cmd("random on")
            else:
                # "goto" takes VLC's item id, not the position in the list.
                ids = {}
                for item_id, name, _ in v.playlist():
                    ids.setdefault(name, item_id)
                names = sorted(ids, key=natural_key)
                if want["clip"] <= len(names):
                    v.cmd("random off")
                    v.cmd("repeat on")
                    v.cmd("goto %d" % ids[names[want["clip"] - 1]])
                else:
                    self.note = "clip %d: the drive has %d" % (want["clip"], len(names))
            a["clip"] = want["clip"]

        if reverse and not self.reverse:
            self._enter_reverse()
        elif not reverse and self.reverse:
            self._leave_reverse()
            if want["clip"] == 0:
                v.cmd("repeat off")
                v.cmd("random on")

        if want["speed"] != a.get("speed"):
            v.cmd("rate %.2f" % want["speed"])
            a["speed"] = want["speed"]

        # "pause" is a toggle, and one sent while an item is still loading is
        # lost. So compare with what VLC reports on every pass, and only act
        # on a definite playing/paused state.
        paused = want["transport"] == "pause"
        if paused != a.get("paused"):
            self._flag_paused(paused)        # before pausing, so the watchdog never sees it idle
            a["paused"] = paused
        if v.state() == ("playing" if paused else "paused") and time.time() - self.toggled > 0.8:
            v.cmd("pause")
            self.toggled = time.time()

        restart = want["transport"] == "restart"
        if restart and not a.get("restart"):
            v.cmd("seek 0")
        a["restart"] = restart

    def _mirror(self):
        """Where the same picture sits in the reversed (or original) copy."""
        length, pos = self.vlc.number("get_length") or 0, self.vlc.number("get_time") or 0
        return max(0, min(length - 1, length - pos))

    def _enter_reverse(self):
        v = self.vlc
        items = v.playlist()
        name = next((n for _, n, current in items if current), "")
        twin = os.path.join(REVERSED_DIR, name)
        if not name or not os.path.isfile(twin):
            self.note = "no reversed copy of %s in the rev folder" % (name or "this clip")
            self.reverse = {"id": None, "name": name}      # don't retry every tick
            return
        at = self._mirror()
        v.cmd("repeat on")
        v.cmd("add file://" + urllib.parse.quote(twin))
        new = [i for i, _, _ in v.playlist() if i not in {i for i, _, _ in items}]
        if new and v.wait_current(new[0]):
            v.cmd("seek %d" % at)
        self.reverse = {"id": new[0] if new else None, "name": name}

    def _leave_reverse(self):
        rev, self.reverse = self.reverse, None
        if rev:
            self.note = ""
        if not rev or rev["id"] is None:
            return
        v = self.vlc
        at = self._mirror()
        original = next((i for i, n, _ in v.playlist() if n == rev["name"] and i != rev["id"]), None)
        if original is not None:
            v.cmd("goto %d" % original)
            if v.wait_current(original):
                v.cmd("seek %d" % at)
                v.cmd("delete %d" % rev["id"])
                return
        # The original wouldn't start: keep the reversed copy playing rather
        # than delete what's on screen.
        self.reverse = rev
        self.note = "couldn't switch back from the reversed copy"


# --- the service ------------------------------------------------------------------

class Receiver:
    def __init__(self):
        self.cfg = load_config()
        self.cfg_mtime = None
        self.channels = [0] * len(CHANNELS)
        self.last_packet = 0.0
        self.ever = False
        self.sender = ""
        self.packets = 0
        self.lock = threading.Lock()
        self.playback = Playback()
        self.brightness = None
        self.light_error = ""
        self.overrides = {}

    # network thread
    def listen(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", PORT))
        while True:
            packet, (ip, _) = sock.recvfrom(1024)
            cfg = self.cfg
            if not cfg["enabled"]:
                continue
            if is_poll(packet):
                try:
                    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    probe.connect((ip, PORT))
                    mine = probe.getsockname()[0]
                    probe.close()
                    sock.sendto(poll_reply(mine, cfg["universe"]), (ip, PORT))
                except OSError:
                    pass
                continue
            dmx = parse_dmx(packet)
            if not dmx or dmx[0] != cfg["universe"]:
                continue
            start = cfg["address"] - 1
            values = list(dmx[1][start:start + len(CHANNELS)])
            if len(values) < len(CHANNELS):
                continue                      # the universe is shorter than our footprint
            with self.lock:
                self.channels = values
                self.last_packet = time.time()
                self.ever = True
                self.sender = ip
                self.packets += 1

    def active(self):
        """Whether Art-Net is in charge right now."""
        if not self.cfg["enabled"] or not self.ever:
            return False
        return time.time() - self.last_packet < LOSS_SECONDS or self.cfg["on_loss"] == "hold"

    # brightness thread: 50 times a second, for smooth fades and the strobe
    def light(self):
        while True:
            try:
                if self.brightness is None:
                    self.brightness = Brightness()
                active = self.active()
                if active:
                    want = decode(self.channels, self.cfg["strobe_max_hz"])
                    level = want["dimmer"]
                    hz = want["strobe_hz"]
                    if hz and (time.time() * hz) % 1.0 >= 0.5:
                        level = 0.0
                else:
                    level = 1.0
                self.brightness.set(level)
                self.light_error = ""
                time.sleep(0.02 if active else 0.2)   # nothing to animate without a desk
            except Exception as e:            # X not up yet, or a library is missing
                self.brightness = None
                self.light_error = "brightness control unavailable: %s" % e
                time.sleep(2)

    def _override(self, path, value):
        """Write or remove an override file for player.sh; True if it changed."""
        if self.overrides.get(path) == value:
            return False
        self.overrides[path] = value
        try:
            if value is None:
                os.remove(path)
            else:
                tmp = path + ".tmp"
                with open(tmp, "w") as f:
                    f.write(value + "\n")
                os.replace(tmp, path)
        except OSError:
            pass
        return True

    def _wake_player(self):
        try:
            with open(PLAYER_PID) as f:
                os.kill(int(f.read()), signal.SIGUSR1)
        except (OSError, ValueError):
            pass                               # it polls every 3 s anyway

    # main thread: settings, player overrides, VLC, status for the panel
    def run(self):
        for path in (SOURCE_OVERRIDE, FIT_OVERRIDE):
            self.overrides[path] = "?"         # force a clean slate on start
            self._override(path, None)
        Playback._flag_paused(False)
        signal.signal(signal.SIGTERM, lambda *a: (self._stop(), os._exit(0)))
        threading.Thread(target=self.listen, daemon=True).start()
        threading.Thread(target=self.light, daemon=True).start()
        last_count, last_time, fps = 0, time.time(), 0.0
        while True:
            try:
                mtime = os.stat(CONFIG).st_mtime
            except OSError:
                mtime = 0
            if mtime != self.cfg_mtime:
                self.cfg_mtime, self.cfg = mtime, load_config()
            if not self.cfg["enabled"]:
                # Switching off forgets the desk's last look, so switching on
                # again with "hold" can't bring back a stale one (say, black).
                with self.lock:
                    self.ever = False
                    self.channels = [0] * len(CHANNELS)

            active = self.active()
            want = decode(self.channels, self.cfg["strobe_max_hz"])
            changed = self._override(SOURCE_OVERRIDE, want["source"] if active else None)
            changed |= self._override(FIT_OVERRIDE, want["fit"] if active else None)
            if changed:
                self._wake_player()
            if active:
                self.playback.sync(want)
            else:
                self.playback.release()

            now = time.time()
            if now - last_time >= 1:
                fps = (self.packets - last_count) / (now - last_time)
                last_count, last_time = self.packets, now
            self._write_status(active, want, fps)
            time.sleep(0.2)

    def _stop(self):
        self._override(SOURCE_OVERRIDE, None)
        self._override(FIT_OVERRIDE, None)
        Playback._flag_paused(False)
        self._wake_player()
        if self.brightness:
            self.brightness.set(1.0)

    def _write_status(self, active, want, fps):
        status = {
            "time": time.time(), "enabled": self.cfg["enabled"], "active": active,
            "receiving": self.ever and time.time() - self.last_packet < LOSS_SECONDS,
            "sender": self.sender, "fps": round(fps, 1), "channels": self.channels,
            "decoded": want, "vlc": self.playback.vlc.connected,
            "note": self.light_error or self.playback.note,
        }
        try:
            tmp = STATUS + ".tmp"
            with open(tmp, "w") as f:
                json.dump(status, f)
            os.replace(tmp, STATUS)
        except OSError:
            pass


if __name__ == "__main__":
    Receiver().run()
