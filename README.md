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
  CPU and applies to everything on screen.
- **Test pattern**: whenever nothing is playing, a subtle focus pattern shows:
  a 12x12 px target of concentric 1 px squares in the centre and small marks in
  the corners. No mouse pointer, no desktop, and the output never blanks.
- **Reboot** from the panel.

## Hardware and OS

- Raspberry Pi 2 Model B, Raspbian 12 (bookworm), wired Ethernet.
- Composite output enabled in `/boot/firmware/config.txt`
  (`dtoverlay=vc4-kms-v3d,composite`, `enable_tvout=1`); mode 720x480i NTSC,
  shown by the projector as 4:3.
- Boots into i3 (no desktop), autologin user `projektor`.
- VLC decodes H.264 in hardware (`/dev/video10`). **Use H.264 in MP4/MKV,
  720p or lower** (1080p H.264 works too). Avoid H.265: the Pi 2 has no
  hardware decoder for it.

## How it fits together

```
boot -> lightdm (X -nocursor) -> i3
     -> crontab @reboot       -> player.sh        (the player)
     -> rtsp-web.service      -> reboot_web.py    (the web panel, ports 80 + 5000)
     -> projektor-reboot.path -> reboot on request from the panel
```

`player.sh` polls every 3 s, works out what should be on screen (source mode,
drive, stream URL, fit mode), and restarts VLC when that changes or VLC dies.
The test pattern is the X root window's background, so it shows through
whenever VLC has nothing on screen.

The web panel runs as `projektor` without root: its systemd unit bounds it to
`CAP_NET_BIND_SERVICE` (for port 80), which also blocks `sudo`. So it never
touches the system directly. It writes settings files that `player.sh` picks
up, queues file moves for `player.sh` to carry out (only `player.sh` remounts
the drive read-write, for the second the moves take), and asks for a reboot by
creating `/run/projektor-reboot/request`, which a root-owned path unit acts on.

## Repository layout

Everything under `pi/` mirrors where it lives on the Pi.

| In the repo | On the Pi | What |
|---|---|---|
| `pi/player.sh` | `/home/projektor/` | Player supervisor, started by cron `@reboot` |
| `pi/reboot_web.py`, `pi/templates/index.html` | `/home/projektor/` | Web panel (Flask) |
| `pi/display_margins.py` | `/home/projektor/` | Picture-edge margins (xrandr) and VLC geometry |
| `pi/usb_files.py` | `/home/projektor/` | Switching drive videos on/off |
| `pi/make_idle_pattern.py`, `pi/idle_pattern.xbm` | `/home/projektor/` | Test pattern generator and its output |
| `pi/blank_cursor.xbm` | `/home/projektor/` | Empty mouse pointer, set by i3 |
| `pi/system/i3-config` | `~/.config/i3/config` | No bar, no stray launcher, hides the pointer |
| `pi/system/rtsp-web.service` | `/etc/systemd/system/` | Web panel service |
| `pi/system/projektor-reboot.{path,service}` | `/etc/systemd/system/` | Reboot on request from the panel |
| `pi/system/projektor-reboot.conf` | `/etc/tmpfiles.d/` | Creates the reboot request folder |
| `pi/system/10-blanking.conf` | `/etc/X11/xorg.conf.d/` | Never blank or power down the output |
| `pi/system/50-projektor-nocursor.conf` | `/etc/lightdm/lightdm.conf.d/` | Start X without a pointer |
| `pi/system/config.txt` | `/boot/firmware/config.txt` | Boot config (composite TV-out), for reference |
| `pi/start_rtsp_stream.sh`, `pi/backup-pre-usb/` | `/home/projektor/` | The original 2025 stream-only setup, kept for reference |

Runtime state on the Pi, not in the repo: `rtsp_url.txt`, `source_mode.txt`,
`video_fit.txt`, `margins.json`, `player.log`, and the drive's `off/` folder.

## Deploying changes

Log in with an SSH key (`ssh projektor@<pi>`). Copy files over with tar, since
recent `scp` doesn't take several remote paths in one argument:

```bash
tar cf - -C pi player.sh reboot_web.py templates/index.html | ssh projektor@<pi> 'tar xf - -C /home/projektor'
```

- Web panel changes: `sudo systemctl restart rtsp-web.service`. Playback isn't
  touched. Port 80 can take a few seconds longer than 5000 to come up.
- `player.sh` changes: take effect when the supervisor restarts, so reboot, or
  kill the running `/bin/bash /home/projektor/player.sh` and start it again.
- Files in `pi/system/` need `sudo install` into place and, for systemd units,
  `sudo systemctl daemon-reload`.

Keep LF line endings (`.gitattributes` enforces this); a CRLF `player.sh`
won't run on the Pi.

## Gotchas

- Don't run `pkill -f vlc` as an inline ssh command: it matches the remote
  shell's own command line and kills your session. Put it in a script file.
- Don't start a second fullscreen VLC for testing: i3 hands fullscreen to it
  and the player's window is left tiled, with a title bar over the picture.
- Screen captures (`ffmpeg -f x11grab`) show the test pattern faithfully, but
  not VLC's hardware-decoded video, which comes out black or smeared. Look at
  the projector instead.
- The hardware margins don't show up in screen captures either: they are
  applied after the X framebuffer.
- There's no real-time clock. Early log lines after boot can carry a stale
  time until NTP syncs. The Pi's timezone is Europe/London.
