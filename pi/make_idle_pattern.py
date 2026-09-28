#!/usr/bin/env python3
"""Generate idle_pattern.xbm, the focus pattern shown when nothing is playing.

Black frame with:
  - a 12x12 target in the centre: concentric 1 px square outlines alternating
    white / black, outermost white (so the centre 2x2 is black)
  - a small 1 px L-shaped mark in each corner, flush with the frame edge

The pattern always fills the full frame. Pulling the picture's edges in is
done in hardware for everything on screen (display_margins.py), so the
corner marks land wherever the edges are set.

player.sh paints it on the X root window with
    xsetroot -bitmap idle_pattern.xbm -fg white -bg black
VLC's fullscreen window covers it during playback.

Usage: python3 make_idle_pattern.py [output.xbm]
"""
import os
import sys

WIDTH, HEIGHT = 720, 480  # composite output mode (720x480i)
TARGET = 12               # centre target size in px (even: centres exactly)
CORNER_ARM = 12           # corner mark arm length in px


def render_xbm():
    stride = WIDTH // 8
    bits = bytearray(stride * HEIGHT)

    def set_px(x, y):
        bits[y * stride + x // 8] |= 1 << (x % 8)  # XBM: LSB = leftmost pixel

    def outline(x, y, size):
        for i in range(size):
            set_px(x + i, y)
            set_px(x + i, y + size - 1)
            set_px(x, y + i)
            set_px(x + size - 1, y + i)

    # Centre target: rings 0, 2, 4, ... are white; the odd ones stay black.
    tx, ty = (WIDTH - TARGET) // 2, (HEIGHT - TARGET) // 2
    for ring in range(0, TARGET // 2, 2):
        outline(tx + ring, ty + ring, TARGET - 2 * ring)

    # Corner marks.
    for cx, dx in ((0, 1), (WIDTH - 1, -1)):
        for cy, dy in ((0, 1), (HEIGHT - 1, -1)):
            for i in range(CORNER_ARM):
                set_px(cx + dx * i, cy)
                set_px(cx, cy + dy * i)

    lines = [
        "#define idle_pattern_width %d" % WIDTH,
        "#define idle_pattern_height %d" % HEIGHT,
        # Data must start on the next line: Xlib's reader drops the rest of this one.
        "static unsigned char idle_pattern_bits[] = {",
    ]
    hexes = ["0x%02x" % b for b in bits]
    for i in range(0, len(hexes), 16):
        lines.append("  " + ", ".join(hexes[i:i + 16]) + ",")
    lines.append("};")
    return "\n".join(lines) + "\n"


def write_xbm(path):
    # Write then rename, so player.sh never reads a half-written file.
    tmp = path + ".tmp"
    with open(tmp, "w", newline="\n") as f:  # LF even when run on Windows
        f.write(render_xbm())
    os.replace(tmp, path)


if __name__ == "__main__":
    write_xbm(sys.argv[1] if len(sys.argv) > 1 else "idle_pattern.xbm")
