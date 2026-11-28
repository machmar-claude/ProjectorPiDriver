#!/usr/bin/env python3
"""Generate idle_pattern.xbm, the focus pattern shown when nothing is playing.

Black frame with:
  - a 4 px white border all round, its outer edge exactly on the frame edge
  - a 24x24 target in the centre: concentric 2 px square rings alternating
    white / black, outermost white (so the centre 4x4 is black)
  - optionally, up to two lines of large text under the target (player.sh
    passes the Pi's IP address, so it can be found on a strange network)

The pattern always fills the full frame. Pulling the picture's edges in is
done in hardware for everything on screen (display_margins.py), so the
border lands wherever the edges are set.

player.sh paints it on the X root window with
    xsetroot -bitmap idle_pattern.xbm -fg white -bg black
VLC's fullscreen window covers it during playback.

Usage: python3 make_idle_pattern.py [output.xbm [text line ...]]

The text is drawn in a built-in blocky pixel font: thick strokes stay sharp
on interlaced composite, and nothing outside the standard library is needed.
It covers what player.sh shows: digits, '.', ':' and the letters of
"NO NETWORK". Other characters are skipped.
"""
import os
import sys

import display_margins

_out = display_margins.output()
WIDTH, HEIGHT = _out["width"], _out["height"]  # the chosen output mode
S = max(1, HEIGHT // 480)  # everything below doubles on 1080p, so it reads the same
TARGET = 24 * S           # centre target size in px (multiple of 4: centres exactly)
RING = 2 * S              # target ring width in px
BORDER = 4 * S            # border width in px (even: whole lines in both interlace fields)
TEXT_TOP = HEIGHT // 2 + 60 * S  # first text line starts this far down
TEXT_SCALE = 6 * S        # font pixel size in screen px
TEXT_MAX_LINES = 2
TEXT_LINE_GAP = 3         # in font pixels

# 7-row pixel font; '#' is lit. Glyphs may differ in width.
FONT = {
    "0": [".###.", "#...#", "#..##", "#.#.#", "##..#", "#...#", ".###."],
    "1": ["..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."],
    "2": [".###.", "#...#", "....#", "...#.", "..#..", ".#...", "#####"],
    "3": ["#####", "...#.", "..#..", "...#.", "....#", "#...#", ".###."],
    "4": ["...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."],
    "5": ["#####", "#....", "####.", "....#", "....#", "#...#", ".###."],
    "6": ["..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."],
    "7": ["#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."],
    "8": [".###.", "#...#", "#...#", ".###.", "#...#", "#...#", ".###."],
    "9": [".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."],
    ".": ["..", "..", "..", "..", "..", "##", "##"],
    ":": ["..", "##", "##", "..", "##", "##", ".."],
    " ": ["...", "...", "...", "...", "...", "...", "..."],
    "E": ["#####", "#....", "#....", "####.", "#....", "#....", "#####"],
    "K": ["#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"],
    "N": ["#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"],
    "O": [".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."],
    "R": ["####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"],
    "T": ["#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."],
    "W": ["#...#", "#...#", "#...#", "#.#.#", "#.#.#", "##.##", "#...#"],
}
FONT_ROWS = 7


def line_glyphs(text):
    return [FONT[c] for c in text.upper() if c in FONT]


def line_width(glyphs):
    """Width in font pixels, with one blank column between glyphs."""
    return sum(len(g[0]) for g in glyphs) + max(len(glyphs) - 1, 0)


def render_xbm(text_lines=()):
    stride = (WIDTH + 7) // 8  # XBM rows are padded to whole bytes (1366 px wide, say)
    bits = bytearray(stride * HEIGHT)

    def set_px(x, y):
        bits[y * stride + x // 8] |= 1 << (x % 8)  # XBM: LSB = leftmost pixel

    def frame(x, y, w, h, t):
        """Outline of a w x h box at x, y, t px thick, drawn inwards."""
        for bx, by, bw, bh in ((x, y, w, t), (x, y + h - t, w, t), (x, y, t, h), (x + w - t, y, t, h)):
            for yy in range(by, by + bh):
                for xx in range(bx, bx + bw):
                    set_px(xx, yy)

    frame(0, 0, WIDTH, HEIGHT, BORDER)

    # Centre target: every other ring is white, starting from the outside.
    tx, ty = (WIDTH - TARGET) // 2, (HEIGHT - TARGET) // 2
    for inset in range(0, TARGET // 2, 2 * RING):
        frame(tx + inset, ty + inset, TARGET - 2 * inset, TARGET - 2 * inset, RING)

    # Text, centred under the target. Shrink the font if a line is too wide.
    lines = [line_glyphs(t) for t in text_lines[:TEXT_MAX_LINES]]
    lines = [g for g in lines if g]
    if lines:
        widest = max(line_width(g) for g in lines)
        scale = max(1, min(TEXT_SCALE, (WIDTH - 4 * BORDER) // widest))
        y = TEXT_TOP
        for glyphs in lines:
            x = (WIDTH - line_width(glyphs) * scale) // 2
            for glyph in glyphs:
                for row, bits_row in enumerate(glyph):
                    for col, c in enumerate(bits_row):
                        if c != "#":
                            continue
                        for py in range(scale):
                            for px in range(scale):
                                set_px(x + col * scale + px, y + row * scale + py)
                x += (len(glyph[0]) + 1) * scale
            y += (FONT_ROWS + TEXT_LINE_GAP) * scale

    out = [
        "#define idle_pattern_width %d" % WIDTH,
        "#define idle_pattern_height %d" % HEIGHT,
        # Data must start on the next line: Xlib's reader drops the rest of this one.
        "static unsigned char idle_pattern_bits[] = {",
    ]
    hexes = ["0x%02x" % b for b in bits]
    for i in range(0, len(hexes), 16):
        out.append("  " + ", ".join(hexes[i:i + 16]) + ",")
    out.append("};")
    return "\n".join(out) + "\n"


def write_xbm(path, text_lines=()):
    # Write then rename, so player.sh never reads a half-written file.
    tmp = path + ".tmp"
    with open(tmp, "w", newline="\n") as f:  # LF even when run on Windows
        f.write(render_xbm(text_lines))
    os.replace(tmp, path)


if __name__ == "__main__":
    write_xbm(sys.argv[1] if len(sys.argv) > 1 else "idle_pattern.xbm", sys.argv[2:])
