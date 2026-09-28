#!/usr/bin/env python3
"""Hardware edge margins for the composite output.

Pulls each edge of the whole picture - video and test pattern alike - in by
N px, so everything fits inside the area the projector really shows. The Pi's
display hardware does the scaling as the picture goes out, so it costs no CPU
or GPU time and applies live.

The web panel saves the values to margins.json. X forgets them whenever it
restarts, so player.sh runs `display_margins.py apply` before every VLC start
(including the first one after boot), and `aspect` to tell VLC the shape of
the visible picture.

Usage: python3 display_margins.py apply|aspect
"""
import json
import math
import os
import re
import subprocess
import sys

OUTPUT = "Composite-1"
WIDTH, HEIGHT = 720, 480  # output mode; the projector shows it as 4:3
EDGES = ("left", "top", "right", "bottom")
MAX_MARGIN = 100  # the connector property's range
SETTINGS = "/home/projektor/margins.json"
X_ENV = dict(os.environ, DISPLAY=":0")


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
    """Margins of OUTPUT from `xrandr --prop` text."""
    found, inside = {}, False
    for line in xrandr_prop_output.splitlines():
        if not line[:1].isspace():
            inside = line.startswith(OUTPUT + " ")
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
        r = subprocess.run(["xrandr", "--output", OUTPUT] + args, env=X_ENV,
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "could not reach the display: %s" % e
    if r.returncode != 0:
        return "xrandr failed: %s" % (r.stderr.strip() or r.returncode)
    return None


def aspect(margins):
    """VLC geometry of the visible picture: (pixel aspect, frame aspect).

    720x480 shown as 4:3 makes each pixel 8:9 wide:tall. The margins squeeze
    the whole picture into w x h output pixels, which reshapes both:
    pixel aspect = 16w:27h, frame aspect = 8w:9h (8:9 and 4:3 at no margins).
    """
    w = WIDTH - margins["left"] - margins["right"]
    h = HEIGHT - margins["top"] - margins["bottom"]

    def ratio(a, b):
        g = math.gcd(a, b)
        return "%d:%d" % (a // g, b // g)

    return ratio(16 * w, 27 * h), ratio(8 * w, 9 * h)


if __name__ == "__main__":
    command = sys.argv[1:]
    if command == ["apply"]:
        error = apply(load())
        if error:
            sys.exit(error)
    elif command == ["aspect"]:
        print(*aspect(load()))
    else:
        sys.exit(__doc__.strip().splitlines()[-1])
