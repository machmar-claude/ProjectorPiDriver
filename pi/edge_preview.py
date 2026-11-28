#!/usr/bin/env python3
"""Live preview of the picture edges while they are being adjusted.

Changing the hardware margins makes the output flash, so the web panel zeroes
them once, runs this, and applies the real ones only when the adjusting stops.
Meanwhile this draws the test pattern's border where the edges would land, on
the X root window (where the pattern lives), on a black background.

Reads "left top right bottom" lines on stdin, one per change, and exits on EOF.
Drawing on the root is clipped by any window above it, so nothing is drawn
over VLC. A process of its own, so an X error can't take the web panel down.
"""
import ctypes
import ctypes.util
import sys

from make_idle_pattern import BORDER, HEIGHT, WIDTH

x = ctypes.CDLL(ctypes.util.find_library("X11"))
x.XOpenDisplay.restype = ctypes.c_void_p
x.XOpenDisplay.argtypes = [ctypes.c_char_p]
x.XDefaultRootWindow.restype = ctypes.c_ulong
x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
x.XDefaultScreen.argtypes = [ctypes.c_void_p]
x.XWhitePixel.restype = x.XBlackPixel.restype = ctypes.c_ulong
x.XWhitePixel.argtypes = x.XBlackPixel.argtypes = [ctypes.c_void_p, ctypes.c_int]
x.XCreateGC.restype = ctypes.c_void_p
x.XCreateGC.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p]
x.XSetForeground.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
x.XSetWindowBackground.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]
x.XClearWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
x.XFillRectangle.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p,
                             ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
x.XFlush.argtypes = [ctypes.c_void_p]


def border(l, t, r, b):
    """The four strips of the border inside the picture area."""
    w, h = WIDTH - l - r, HEIGHT - t - b
    return ((l, t, w, BORDER), (l, t + h - BORDER, w, BORDER),
            (l, t, BORDER, h), (l + w - BORDER, t, BORDER, h))


def main():
    dpy = x.XOpenDisplay(b":0")
    if not dpy:
        sys.exit("edge_preview: no X display")
    screen = x.XDefaultScreen(dpy)
    root = x.XDefaultRootWindow(dpy)
    white, black = x.XWhitePixel(dpy, screen), x.XBlackPixel(dpy, screen)
    gc = x.XCreateGC(dpy, root, 0, None)
    x.XSetWindowBackground(dpy, root, black)
    x.XClearWindow(dpy, root)
    x.XFlush(dpy)
    old = ()
    for line in iter(sys.stdin.readline, ""):
        try:
            edges = [int(v) for v in line.split()]
            new = border(*edges)
        except (TypeError, ValueError):
            continue
        # Black out the old border, then draw the new one: no full clear, no flicker.
        for colour, boxes in ((black, old), (white, new)):
            x.XSetForeground(dpy, gc, colour)
            for box in boxes:
                x.XFillRectangle(dpy, root, gc, *box)
        x.XFlush(dpy)
        old = new


if __name__ == "__main__":
    main()
