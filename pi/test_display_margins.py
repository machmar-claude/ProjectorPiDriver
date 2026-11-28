#!/usr/bin/env python3
"""Self-check for display_margins' output parsing and aspect maths, no X needed.

Usage: python3 test_display_margins.py   (silent on success)
"""
import json
import os
import tempfile

import display_margins as d

XRANDR = """Screen 0: minimum 320 x 200, current 720 x 480, maximum 2048 x 2048
HDMI-1 connected primary (normal left inverted right x axis y axis) 600mm x 340mm
   3840x2160     30.00 +
   1920x1080     60.00*+  50.00    59.94
   1920x1080i    60.00    50.00
   1280x720      60.00    50.00
   720x480       59.94
Composite-1 unknown connection 720x480+0+0 (normal left inverted right x axis y axis) 0mm x 0mm
   720x480i      59.94*+
   720x576i      50.00
"""


class Run:
    stdout = XRANDR


d.subprocess.run = lambda *a, **k: Run
outs = d.xrandr_outputs()
assert outs["HDMI-1"][0] is None and outs["Composite-1"][0] == "720x480+0+0", outs
assert d.modes(outs) == {"composite": ["720x480i", "720x576i"],
                         "hdmi": ["1920x1080", "1280x720", "720x480"]}, d.modes(outs)

d.OUTPUT_SETTINGS = os.path.join(tempfile.mkdtemp(), "output.json")
zero = dict.fromkeys(d.EDGES, 0)
assert d.output()["name"] == "Composite-1" and d.aspect(zero) == ("8:9", "4:3")
# Same as the composite-only formula it replaced: 16w:27h and 8w:9h for w x h = 698 x 467.
assert d.aspect({"left": 10, "top": 5, "right": 12, "bottom": 8}) == ("11168:12609", "5584:4203")
for kind, mode, name, expect in (("hdmi", "1920x1080", "HDMI-1", ("1:1", "16:9")),
                                 ("composite", "720x576i", "Composite-1", ("16:15", "4:3")),
                                 ("bogus", "x", "Composite-1", ("8:9", "4:3"))):
    with open(d.OUTPUT_SETTINGS, "w") as f:
        json.dump({"output": kind, "mode": mode}, f)
    assert d.output()["name"] == name and d.aspect(zero) == expect, (kind, mode, d.aspect(zero))
