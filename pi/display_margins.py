#!/usr/bin/env python3
"""The video output (composite or HDMI, and its mode) and its edge margins.

Pulls each edge of the whole picture - video and test pattern alike - in by
N px, so everything fits inside the area the projector really shows. The Pi's
display hardware does the scaling as the picture goes out, so it costs no CPU
or GPU time and applies live.

The web panel saves the margins to margins.json and the output to
output.json (then reboots). X forgets both whenever it restarts, so player.sh
runs `display_margins.py apply` before every VLC start (including the first
one after boot), and `aspect` to tell VLC the shape of the visible picture.

Usage: python3 display_margins.py apply|aspect
"""
import json
import math
import os
import re
import subprocess
import sys

OUTPUTS = {"composite": "Composite-1", "hdmi": "HDMI-1"}  # kind -> xrandr name
DEFAULT_OUTPUT = ("composite", "720x480i")
HDMI_MAX = (1920, 1080)  # beyond 1080p is more than a Pi 2 can be expected to play
EDGES = ("left", "top", "right", "bottom")
MAX_MARGIN = 100  # the connector property's range
SETTINGS = "/home/projektor/margins.json"
OUTPUT_SETTINGS = "/home/projektor/output.json"
X_ENV = dict(os.environ, DISPLAY=":0")


def output():
    """The chosen output: kind, xrandr name, mode, size and display aspect."""
    try:
        with open(OUTPUT_SETTINGS) as f:
            saved = json.load(f)
        kind, mode = saved["output"], saved["mode"]
        if kind not in OUTPUTS or not re.fullmatch(r"\d+x\d+i?", mode):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        kind, mode = DEFAULT_OUTPUT
    w, h = map(int, re.match(r"(\d+)x(\d+)", mode).groups())
    # Composite is always shown 4:3, so its pixels aren't square; HDMI's are.
    dar = (4, 3) if kind == "composite" else (w, h)
    return {"output": kind, "name": OUTPUTS[kind], "mode": mode, "width": w, "height": h, "dar": dar}


def save_output(kind, mode):
    tmp = OUTPUT_SETTINGS + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"output": kind, "mode": mode}, f)
    os.replace(tmp, OUTPUT_SETTINGS)


def xrandr_outputs():
    """{xrandr name: [geometry, or None when off, [mode names]]} from `xrandr`."""
    r = subprocess.run(["xrandr"], env=X_ENV, capture_output=True, text=True, timeout=10)
    outs, cur = {}, None
    for line in r.stdout.splitlines():
        m = re.match(r"(\S+) (?:connected|disconnected|unknown connection)(?: primary)? ?(\d+x\d+\+\d+\+\d+)?", line)
        if m:
            cur = m.group(1)
            outs[cur] = [m.group(2), []]
        elif cur and re.match(r"\s+\S+\s+\d", line):
            outs[cur][1].append(line.split()[0])
    return outs


def modes(outs):
    """{kind: [mode names]} the panel may offer: what xrandr lists for each
    output, for HDMI progressive only and up to HDMI_MAX. HDMI lists nothing
    without a screen plugged in."""
    found = {}
    for kind, name in OUTPUTS.items():
        found[kind] = []
        for mode in outs.get(name, [None, []])[1]:
            m = re.fullmatch(r"(\d+)x(\d+)(i?)", mode)
            if not m or mode in found[kind]:
                continue
            if kind == "hdmi" and (m.group(3) or int(m.group(1)) > HDMI_MAX[0] or int(m.group(2)) > HDMI_MAX[1]):
                continue
            found[kind].append(mode)
    return found


def apply_output():
    """Turn the chosen output on at its mode and the others off, unless they
    already are. If the choice can't be shown (no HDMI screen at boot, say),
    go back to composite and save that, so everything else follows.

    Returns an error string, or None on success.
    """
    out = output()
    try:
        outs = xrandr_outputs()
        if out["mode"] not in modes(outs)[out["output"]]:
            if (out["output"], out["mode"]) == DEFAULT_OUTPUT:
                return "composite output not found"
            save_output(*DEFAULT_OUTPUT)
            return apply_output() or "%s %s isn't available: back on composite" % (out["output"], out["mode"])
        others_off = all(outs.get(n, [None])[0] is None for n in OUTPUTS.values() if n != out["name"])
        if outs[out["name"]][0] == "%dx%d+0+0" % (out["width"], out["height"]) and others_off:
            return None
        args = ["xrandr", "--output", out["name"], "--mode", out["mode"], "--pos", "0x0", "--primary"]
        for name in OUTPUTS.values():
            if name != out["name"]:
                args += ["--output", name, "--off"]
        r = subprocess.run(args, env=X_ENV, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "could not reach the display: %s" % e
    if r.returncode != 0:
        return "xrandr failed: %s" % (r.stderr.strip() or r.returncode)
    return None


def load():
    try:
        with open(SETTINGS) as f:
            saved = json.load(f)
        return {e: min(MAX_MARGIN, max(0, int(saved.get(e, 0)))) for e in EDGES}
    except (OSError, ValueError, TypeError, AttributeError):
        return dict.fromkeys(EDGES, 0)


def save(margins):
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(margins, f)
    os.replace(tmp, SETTINGS)


def parse_margins(xrandr_prop_output):
    """Margins of the chosen output from `xrandr --prop` text."""
    found, inside, name = {}, False, output()["name"]
    for line in xrandr_prop_output.splitlines():
        if not line[:1].isspace():
            inside = line.startswith(name + " ")
        elif inside:
            m = re.match(r"\s+(left|top|right|bottom) margin: (\d+)", line)
            if m:
                found[m.group(1)] = int(m.group(2))
    return found


def apply(margins):
    """Set the margins in X, touching only edges that differ.

    Returns an error string, or None on success.
    """
    try:
        prop = subprocess.run(["xrandr", "--prop"], env=X_ENV,
                              capture_output=True, text=True, timeout=10)
        have = parse_margins(prop.stdout)
        args = []
        for e in EDGES:
            if have.get(e) != margins[e]:
                args += ["--set", e + " margin", str(margins[e])]
        if not args:
            return None
        r = subprocess.run(["xrandr", "--output", output()["name"]] + args, env=X_ENV,
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "could not reach the display: %s" % e
    if r.returncode != 0:
        return "xrandr failed: %s" % (r.stderr.strip() or r.returncode)
    return None


def aspect(margins):
    """VLC geometry of the visible picture: (pixel aspect, frame aspect).

    A W x H mode shown at display aspect dx:dy has pixels dx*H:dy*W wide:tall
    (8:9 for composite 720x480 at 4:3, 1:1 on HDMI). The margins squeeze the
    whole picture into w x h output pixels, which reshapes both:
    pixel aspect = dx*w*H*H : dy*h*W*W, frame aspect = dx*w*H : dy*h*W.
    """
    out = output()
    W, H, (dx, dy) = out["width"], out["height"], out["dar"]
    w = W - margins["left"] - margins["right"]
    h = H - margins["top"] - margins["bottom"]

    def ratio(a, b):
        g = math.gcd(a, b)
        return "%d:%d" % (a // g, b // g)

    return ratio(dx * w * H * H, dy * h * W * W), ratio(dx * w * H, dy * h * W)


if __name__ == "__main__":
    command = sys.argv[1:]
    if command == ["apply"]:
        error = apply_output()                 # a fallback message still needs the margins after it
        error = apply(load()) or error
        if error:
            sys.exit(error)
    elif command == ["aspect"]:
        print(*aspect(load()))
    else:
        sys.exit(__doc__.strip().splitlines()[-1])
