# Projektor Pi

A Raspberry Pi 2 that drives a 4:3 projector for live stage use. It plays the
videos on a USB drive, or an RTSP stream, fullscreen out of the composite
(TV-out) jack at 720x480i, and runs unattended. A phone-friendly web panel at
`http://<pi>/` sets everything up before the show.

## What it does

- **Source**: Auto (USB drive if one is plugged in, otherwise the stream), USB
  only, stream only, or the test pattern. Drives are hot-pluggable.
- **USB playback**: every video in the drive's top folder, shuffled, looping
  forever. The drive is mounted read-only, so pulling it mid-show can't
  corrupt it.
- **Files**: switch individual videos off and on from the panel. Switched-off
  videos are moved into an `off/` folder on the drive.
- **Video fit**: shrink to fit (black bars), stretch to fit (distorts), or
  scale to fill (crops edges).
- **Picture area**: pull each edge of the picture in, to fit the area the
  projector really shows. Done by the Pi's display hardware, so it costs no
  CPU and applies to everything on screen. In the panel, pick a corner and drag
  anywhere on the picture like a touchpad (Fine moves it a tenth as fast; arrow
  keys move it 1 px). Changing the hardware margins flashes the output, so while
  you drag, `edge_preview.py` draws the pattern's border where the edges will
  land, live on the projector, with the margins at zero. 3 s after the last
  change the real margins are applied, with one flash. The preview needs the
  test pattern on screen, so touching the pad switches to it (within a second:
  the panel wakes the player); the button next to the corners then reads
  Back to ... Undo returns to the edges the page opened with. The kernel allows
  at most 100 px per edge.
- **Test pattern**: whenever nothing is playing, a focus pattern shows: a
  4 px white border whose outer edge is exactly the picture edge, and a 24x24 px
  target of concentric 2 px squares in the centre. Under the target, in large digits, is the Pi's IP address (or
  NO NETWORK), so the panel can be found on any network. It updates within a
  few seconds of the address changing. No mouse pointer, no desktop, and the
  output never blanks.
- **Network**: DHCP or a static address (subnet, gateway, DNS). A change is
  tried out first: open the panel at the new address and press Keep within
  90 seconds, or the Pi switches back by itself. Trial settings aren't saved,
  so pulling the power mid-trial brings the old ones back too.
- **Network recovery**: a file named `network-reset` (or `network-reset.txt`)
  in the top folder of a USB drive puts the Pi back on DHCP when the drive is
  plugged in. For when a static address doesn't fit the venue's network.
- **Art-Net**: a lighting desk can drive the projector as a 7-channel fixture
  (dimmer, strobe, source, clip, transport, speed, fit). Off until switched on
  in the panel. See [Art-Net](#art-net) below.
- **Display crash recovery**: if the X server dies, the player restarts the
  display manager and playback by itself, within about 5-10 seconds. (Without
  this, lightdm shows a login screen and waits: it only logs in automatically
  when it starts.)
- **Stall recovery**: if VLC is running but has stopped doing anything, the
  player restarts it: after about 9 seconds for USB videos, and about once a
  minute for the stream, so a stream that dropped comes back by itself.
- **Output**: composite (AV) or HDMI, and the resolution, which the panel
  lists from what each output reports (HDMI up to 1080p, and only with a screen
  plugged in). Applying reboots the Pi. If the choice can't be shown at boot,
  the Pi goes back to composite by itself and saves that. **Test playback**
  watches whatever VLC is playing for 10 s and reports frames shown and
  dropped, and CPU use, so you can tell whether the Pi keeps up at that mode.
- **Reboot** from the panel.

## Hardware and OS

- Raspberry Pi 2 Model B, Raspbian 12 (bookworm), wired Ethernet.
- Composite output enabled in `/boot/firmware/config.txt`
  (`dtoverlay=vc4-kms-v3d,composite`, `enable_tvout=1`); default mode 720x480i
  NTSC, shown by the projector as 4:3. The HDMI port is enabled by the same
  overlay; `display_margins.py` turns on whichever one `output.json` picks.
- Boots into i3 (no desktop), autologin user `projektor`.
- VLC decodes H.264 in hardware (`/dev/video10`). **Use H.264 in MP4/MKV,
  720p or lower** (1080p H.264 works too). Avoid H.265: the Pi 2 has no
  hardware decoder for it.
- **Keep every clip on a drive at the same resolution.** VLC sometimes hangs
  when the next clip has a different frame size (2 of 3 one-minute test runs
  with mixed sizes). Stall recovery catches it, but that is a 9-second freeze
  and a restart.
- **Use a solid 5 V supply and a short, thick cable.** This Pi has logged
  repeated under-voltage (`vcgencmd get_throttled` showed `0x50000`), which
  makes it throttle and can cause exactly this kind of glitch.

## How it fits together

```
boot -> lightdm (X -nocursor) -> i3
     -> crontab @reboot       -> player.sh        (the player)
     -> rtsp-web.service      -> reboot_web.py    (the web panel, ports 80 + 5000)
     -> projektor-reboot.path -> reboot on request from the panel
     -> projektor-net.path    -> netconfig.py     (network changes, as root)
     -> projektor-artnet.service -> artnet.py     (Art-Net receiver, UDP 6454)
```

`player.sh` polls every 3 s, works out what should be on screen (source mode,
drive, stream URL, fit mode), and restarts VLC when that changes, VLC dies, or
VLC stalls (it watches VLC's CPU time in `/proc`: playing video costs 15+
ticks a second, a hung VLC next to none).
The test pattern is the X root window's background, so it shows through
whenever VLC has nothing on screen. On each poll the player also checks the
Pi's IPv4 addresses; when they change it rebuilds the pattern with
`make_idle_pattern.py`, and repaints it right away only if VLC isn't running
(nothing is drawn behind playing video).

The web panel runs as `projektor` without root: its systemd unit bounds it to
`CAP_NET_BIND_SERVICE` (for port 80), which also blocks `sudo`. So it never
touches the system directly. It writes settings files that `player.sh` picks
up, queues file moves for `player.sh` to carry out (only `player.sh` remounts
the drive read-write, for the second the moves take), and asks for a reboot by
creating `/run/projektor-reboot/request`, which a root-owned path unit acts on.
Network changes work the same way: the panel drops a request in
`/run/projektor-net/`, and `projektor-net.service` validates it and applies it
with NetworkManager (`nmcli --temporary` during the trial, saved on Keep). The
root-side code lives root-owned in `/usr/local/lib/projektor/`, never in the
`projektor` user's home.

## Art-Net

Switch it on in the panel's Art-Net card, which also sets the universe and
start address, shows who is sending and at what rate, and shows each channel's
value and meaning live. With it on, the Pi answers ArtPoll as "Projektor".
Art-Net has no password: anyone on the network can drive the projector while
it is on.

| Ch | Function | Values |
|---|---|---|
| 1 | Dimmer | 0 black ... 255 full |
| 2 | Strobe | 0-9 open, 10-255 slow ... fast (the top rate is a panel setting, 12/s by default) |
| 3 | Source | 0-9 the panel decides, 10-71 Auto, 72-132 USB, 133-194 Stream, 195-255 Test pattern |
| 4 | Clip | 0 shuffle everything, N loop clip N (the order of the panel's Files list) |
| 5 | Transport | 0-9 play, 10-79 play reversed, 80-149 pause, 150-255 restart the clip |
| 6 | Speed | 0-9 normal, 10 = 0.25x ... 132 = 1x ... 255 = 2x |
| 7 | Fit | 0-9 the panel decides, 10-91 Shrink, 92-173 Stretch, 174-255 Fill |

If the desk signal stops for 3 seconds, the Pi either holds the last look or
hands back to the panel at full brightness (a panel setting).

How each channel reaches the picture (`pi/artnet.py`, running as `projektor`):

- **Dimmer and strobe** scale the display's gamma ramp through XRandR, 50
  times a second. Not by covering the video with a black window: that
  crashes X on this Pi.
- **Source and fit** are written to override files in `/tmp` that `player.sh`
  reads ahead of the panel's settings. A signal wakes the player at once, so a
  source change takes about 1 second.
- **Clip, transport and speed** go to VLC's Lua command interface, which
  `player.sh` opens on `127.0.0.1:4212`. A jump to another clip takes about 1
  second. Speed is capped at 2x: at 3x and above the Pi 2 drops frames.
- **Play reversed** needs help, because VLC can't play backwards: put a
  reversed copy of the clip, with the same file name, in a `rev` folder on the
  drive. The Pi switches to it at the mirrored position. Clips without a copy
  ignore the command. Make the copies on a PC, for example
  `ffmpeg -i clip.mp4 -vf reverse -an rev/clip.mp4` (short clips only: the
  filter holds the whole clip in memory).

`tools/artnet_send.py` sends Art-Net from any computer, as a stand-in for a
desk:

```bash
python tools/artnet_send.py 10.0.0.77 --poll
python tools/artnet_send.py 10.0.0.77 dimmer=0:255 -t 4
python tools/artnet_send.py 10.0.0.77 dimmer=255 clip=3 speed=255 -t 20
```

## Repository layout

Everything under `pi/` mirrors where it lives on the Pi.

| In the repo | On the Pi | What |
|---|---|---|
| `pi/player.sh` | `/home/projektor/` | Player supervisor, started by cron `@reboot` |
| `pi/reboot_web.py`, `pi/templates/index.html` | `/home/projektor/` | Web panel (Flask) |
| `pi/display_margins.py` | `/home/projektor/` | Output and mode, picture-edge margins (xrandr), VLC geometry |
| `pi/test_display_margins.py` | `/home/projektor/` | Self-check for its parsing and aspect maths (`python3 test_display_margins.py`) |
| `pi/usb_files.py` | `/home/projektor/` | Switching drive videos on/off |
| `pi/artnet.py` | `/home/projektor/` | Art-Net receiver; the panel imports it for its settings |
| `pi/system/projektor-artnet.service` | `/etc/systemd/system/` | Runs the Art-Net receiver |
| `tools/artnet_send.py` | (your computer) | Test sender, a stand-in for a lighting desk |
| `pi/edge_preview.py` | `/home/projektor/` | Live edge preview on the X root window, run by the web panel while edges are dragged |
| `pi/make_idle_pattern.py`, `pi/idle_pattern.xbm` | `/home/projektor/` | Test pattern generator (the player reruns it with the IP address) and its plain output |
| `pi/blank_cursor.xbm` | `/home/projektor/` | Empty mouse pointer, set by i3 |
| `pi/system/i3-config` | `~/.config/i3/config` | No bar, no stray launcher, hides the pointer |
| `pi/system/rtsp-web.service` | `/etc/systemd/system/` | Web panel service |
| `pi/system/projektor-reboot.{path,service}` | `/etc/systemd/system/` | Reboot on request from the panel |
| `pi/system/projektor-reboot.conf` | `/etc/tmpfiles.d/` | Creates the reboot request folder |
| `pi/system/netconfig.py` | `/usr/local/lib/projektor/` (root-owned) | Validates and applies network settings; the panel imports it too |
| `pi/system/projektor-net.{path,service}` | `/etc/systemd/system/` | Apply network requests from the panel |
| `pi/system/projektor-net.conf` | `/etc/tmpfiles.d/` | Creates the network request folder |
| `pi/system/10-blanking.conf` | `/etc/X11/xorg.conf.d/` | Never blank or power down the output |
| `pi/system/50-projektor-nocursor.conf` | `/etc/lightdm/lightdm.conf.d/` | Start X without a pointer |
| `pi/system/config.txt` | `/boot/firmware/config.txt` | Boot config (composite TV-out), for reference |
| `pi/start_rtsp_stream.sh`, `pi/backup-pre-usb/` | `/home/projektor/` | The original 2025 stream-only setup, kept for reference |

Runtime state on the Pi, not in the repo: `rtsp_url.txt`, `source_mode.txt`,
`video_fit.txt`, `margins.json`, `output.json`, `artnet.json`, `player.log`, and the drive's
`off/` and `rev/` folders.

## Deploying changes

Log in with an SSH key (`ssh projektor@<pi>`). Copy files over with tar, since
recent `scp` doesn't take several remote paths in one argument:

```bash
tar cf - -C pi player.sh make_idle_pattern.py edge_preview.py reboot_web.py templates/index.html | ssh projektor@<pi> 'tar xf - -C /home/projektor'
```

- Web panel changes: `sudo systemctl restart rtsp-web.service`. Playback isn't
  touched. Port 80 can take a few seconds longer than 5000 to come up.
- `player.sh` changes: take effect when the supervisor restarts, so reboot, or
  kill the running `/bin/bash /home/projektor/player.sh` and start it again.
- `artnet.py` changes: `sudo systemctl restart projektor-artnet.service`.
- Files in `pi/system/` need `sudo install` into place and, for systemd units,
  `sudo systemctl daemon-reload`.

Keep LF line endings (`.gitattributes` enforces this); a CRLF `player.sh`
won't run on the Pi. The page is a Jinja template, so never write `{{` in its
JavaScript (e.g. `${{a: 1}[k]}`): the whole page fails with a 500. After
deploying it, check that `/` actually renders.

## Gotchas

- Don't run `pkill -f vlc` as an inline ssh command: it matches the remote
  shell's own command line and kills your session. Put it in a script file.
- Never put another X window over the playing video. A black override-redirect
  window on top of VLC's hardware-decoded picture segfaults Xorg on this Pi.
- Don't start a second fullscreen VLC for testing: i3 hands fullscreen to it
  and the player's window is left tiled, with a title bar over the picture.
- Screen captures (`ffmpeg -f x11grab`) show the test pattern faithfully, but
  not VLC's hardware-decoded video, which comes out black or smeared. Look at
  the projector instead.
- The hardware margins don't show up in screen captures either: they are
  applied after the X framebuffer.
- VLC's Lua command interface in this build can't listen on a unix socket
  (`unix://...` and plain paths both fail), hence the loopback TCP port. The
  older `oldrc` interface has no `rate` command, only `faster`/`slower`.
- When VLC is told to leave an item, wait until the playlist shows the new
  item as current before sending `seek` or `delete`. A `delete` of the item
  still playing stops VLC.
- There's no real-time clock. Early log lines after boot can carry a stale
  time until NTP syncs. The Pi's timezone is Europe/London.
