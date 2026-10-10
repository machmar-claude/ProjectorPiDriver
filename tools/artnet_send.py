#!/usr/bin/env python3
"""Send Art-Net to the Projektor Pi from any computer: a stand-in for a desk.

    artnet_send.py 10.0.0.77 dimmer=255                 hold a look for 5 s
    artnet_send.py 10.0.0.77 dimmer=255 clip=3 -t 20    loop clip 3 for 20 s
    artnet_send.py 10.0.0.77 dimmer=0:255 -t 4          fade up over 4 s
    artnet_send.py 10.0.0.77 --poll                     ask the Pi to identify itself

Channels: dimmer strobe source clip transport speed fit (or 1..7). A value
a:b sweeps from a to b over the run. Unlisted channels are sent as 0.
"""
import argparse
import socket
import struct
import time

CHANNELS = ("dimmer", "strobe", "source", "clip", "transport", "speed", "fit")
PORT = 6454


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("host")
    ap.add_argument("values", nargs="*", metavar="channel=value")
    ap.add_argument("-u", "--universe", type=int, default=0)
    ap.add_argument("-a", "--address", type=int, default=1, help="the fixture's start address (1-512)")
    ap.add_argument("-t", "--seconds", type=float, default=5)
    ap.add_argument("--hz", type=float, default=40, help="packets per second")
    ap.add_argument("--poll", action="store_true")
    args = ap.parse_args()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if args.poll:
        sock.bind(("", PORT))
        sock.settimeout(3)
        sock.sendto(b"Art-Net\0" + b"\x00\x20" + b"\x00\x0e" + b"\x00\x00", (args.host, PORT))
        try:
            while True:
                data, (ip, _) = sock.recvfrom(1024)
                if data[8:10] == b"\x00\x21":
                    print("reply from %s: short name %r, long name %r, universe %d" % (
                        ip, data[26:44].rstrip(b"\0").decode(), data[44:108].rstrip(b"\0").decode(),
                        (data[18] << 8) | (data[19] << 4) | data[190]))
                    return
        except socket.timeout:
            print("no reply within 3 s (is Art-Net switched on in the panel?)")
        return

    sweeps = {}
    for item in args.values:
        name, _, value = item.partition("=")
        index = int(name) - 1 if name.isdigit() else CHANNELS.index(name)
        a, _, b = value.partition(":")
        sweeps[index] = (int(a), int(b or a))

    start, seq = time.time(), 0
    while True:
        frac = min(1.0, (time.time() - start) / args.seconds) if args.seconds else 1.0
        data = bytearray(512)
        for index, (a, b) in sweeps.items():
            data[args.address - 1 + index] = max(0, min(255, round(a + (b - a) * frac)))
        seq = seq % 255 + 1
        packet = (b"Art-Net\0" + b"\x00\x50" + b"\x00\x0e" + bytes([seq, 0])
                  + struct.pack("<H", args.universe) + struct.pack(">H", len(data)) + bytes(data))
        sock.sendto(packet, (args.host, PORT))
        if frac >= 1.0:
            break
        time.sleep(1.0 / args.hz)


if __name__ == "__main__":
    main()
