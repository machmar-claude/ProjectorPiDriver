from flask import Flask, jsonify, render_template, request, send_file
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time

import artnet
import display_margins
import usb_files

# Root-owned, shared with projektor-net.service (which applies the changes).
sys.path.insert(0, "/usr/local/lib/projektor")
import netconfig  # noqa: E402

app = Flask(__name__)

HOME = "/home/projektor"
RTSP_FILE = HOME + "/rtsp_url.txt"
PLAYER_LOG = HOME + "/player.log"
# Read by player.sh on every poll; a change restarts playback. First = default.
FIT_FILE = HOME + "/video_fit.txt"
FIT_MODES = ("fit", "stretch", "fill")
SOURCE_FILE = HOME + "/source_mode.txt"
SOURCE_MODES = ("auto", "usb", "stream", "pattern")
# Watched by projektor-reboot.path (root), since this service can't sudo.
REBOOT_REQUEST = "/run/projektor-reboot/request"
PERF_SECONDS = 10  # length of the playback test
PREVIEW_TOOL = HOME + "/edge_preview.py"
IDLE_PATTERN = HOME + "/idle_pattern.xbm"
PREVIEW_IDLE = 3.0  # s after the last change before the previewed edges are applied for real

# Ports 80 and 5000 are served by two threads of this one process.
margins_lock = threading.Lock()
# Live edge preview (edge_preview.py), guarded by margins_lock. The token goes
# up on every change, so an idle timer that lost a race knows not to commit.
preview = {"proc": None, "timer": None, "token": 0}
files_lock = threading.Lock()


def read_rtsp_url():
    try:
        with open(RTSP_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def read_choice(path, modes):
    try:
        with open(path) as f:
            mode = f.read().strip()
    except OSError:
        mode = ""
    return mode if mode in modes else modes[0]


def save_choice(path, modes):
    """Handle a POST {"mode": ...} for one of the player's settings files."""
    mode = (request.get_json(silent=True) or {}).get("mode")
    if mode not in modes:
        return jsonify(error="mode must be one of: " + ", ".join(modes)), 400
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(mode + "\n")
    os.replace(tmp, path)
    return jsonify(mode=mode)


def player_status():
    """What the player last switched to, from the tail of its log."""
    try:
        with open(PLAYER_LOG) as f:
            lines = f.readlines()[-50:]
    except OSError:
        lines = []
    for line in reversed(lines):
        if " USB: playing " in line:
            return {"source": "usb", "detail": line.split(" USB: playing ", 1)[1].strip()}
        if " RTSP: playing " in line:
            return {"source": "rtsp", "detail": line.split(" RTSP: playing ", 1)[1].strip()}
        if " PATTERN: " in line:
            return {"source": "pattern", "detail": ""}
    return {"source": "unknown", "detail": ""}


def state():
    return {
        "rtsp_url": read_rtsp_url(),
        "margins": display_margins.load(),
        "max_margin": display_margins.MAX_MARGIN,
        "frame": display_margins.output(),  # read per request: a failed HDMI boot falls back
        "fit": read_choice(FIT_FILE, FIT_MODES),
        "source": read_choice(SOURCE_FILE, SOURCE_MODES),
        "player": player_status(),
    }


@app.route("/")
def index():
    return render_template("index.html", state=state())


@app.route("/api/state")
def api_state():
    return jsonify(state())


def margins_from_request():
    """The posted margins, or None if any edge is missing or out of range."""
    data = request.get_json(silent=True) or {}
    margins = {}
    for edge in display_margins.EDGES:
        value = data.get(edge)
        if not isinstance(value, int) or isinstance(value, bool) \
                or not 0 <= value <= display_margins.MAX_MARGIN:
            return None
        margins[edge] = value
    return margins


def bad_margins():
    return jsonify(error="each edge must be a whole number 0-%d" % display_margins.MAX_MARGIN), 400


def end_preview():
    """Stop a live preview and paint the test pattern back. Hold margins_lock."""
    preview["token"] += 1
    if preview["timer"]:
        preview["timer"].cancel()
    proc, preview["proc"], preview["timer"] = preview["proc"], None, None
    if proc is None:
        return
    try:
        proc.stdin.close()
        proc.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        proc.kill()
    try:
        subprocess.run(["xsetroot", "-bitmap", IDLE_PATTERN, "-fg", "white", "-bg", "black"],
                       env=display_margins.X_ENV, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        print("could not repaint the test pattern: %s" % e, file=sys.stderr)


def commit_margins(margins):
    """Save and apply for real. Hold margins_lock. Returns an error or None."""
    end_preview()
    display_margins.save(margins)
    return display_margins.apply(margins)


def idle_commit(token, margins):
    with margins_lock:
        if preview["token"] == token:
            error = commit_margins(margins)
            if error:
                print("could not apply the edges: %s" % error, file=sys.stderr)


@app.route("/api/margins/preview", methods=["POST"])
def api_margins_preview():
    """Show edges live without touching the hardware margins (changing those
    flashes the output). Applied for real PREVIEW_IDLE s after the last change."""
    margins = margins_from_request()
    if margins is None:
        return bad_margins()
    with margins_lock:
        proc = preview["proc"]
        if proc is None or proc.poll() is not None:
            # Over video the preview would be hidden, and the zeroed margins would show.
            if player_status()["source"] != "pattern":
                return jsonify(error="Show the test pattern first: the live preview draws on it."), 409
            error = display_margins.apply(dict.fromkeys(display_margins.EDGES, 0))
            if error:
                return jsonify(error=error), 500
            proc = preview["proc"] = subprocess.Popen(
                [sys.executable, PREVIEW_TOOL], stdin=subprocess.PIPE, text=True,
                env=display_margins.X_ENV, cwd=HOME)
        try:
            proc.stdin.write("%(left)d %(top)d %(right)d %(bottom)d\n" % margins)
            proc.stdin.flush()
        except OSError:
            end_preview()
            return jsonify(error="The live preview stopped. Try again."), 500
        preview["token"] += 1
        if preview["timer"]:
            preview["timer"].cancel()
        preview["timer"] = threading.Timer(PREVIEW_IDLE, idle_commit, (preview["token"], margins))
        preview["timer"].start()
    return jsonify(margins=margins, applies_in=PREVIEW_IDLE)


@app.route("/api/margins", methods=["POST"])
def api_margins():
    margins = margins_from_request()
    if margins is None:
        return bad_margins()
    with margins_lock:
        error = commit_margins(margins)
    if error:
        # Saved either way, so player.sh applies it at the next VLC start.
        return jsonify(margins=margins, error=error), 500
    return jsonify(margins=margins)


def output_modes():
    try:
        return display_margins.modes(display_margins.xrandr_outputs())
    except (OSError, subprocess.TimeoutExpired):
        return {kind: [] for kind in display_margins.OUTPUTS}


@app.route("/api/output")
def api_output():
    return jsonify(current=display_margins.output(), modes=output_modes())


@app.route("/api/output", methods=["POST"])
def api_output_set():
    """Save the output and mode, then reboot: X picks them up when it starts."""
    data = request.get_json(silent=True) or {}
    kind, mode = data.get("output"), data.get("mode")
    if mode not in output_modes().get(kind, []):
        return jsonify(error="That output or resolution isn't available."), 400
    display_margins.save_output(kind, mode)
    try:
        open(REBOOT_REQUEST, "w").close()
    except OSError as e:
        return jsonify(error="Saved, but the reboot service isn't available: %s" % e.strerror), 500
    return jsonify(rebooting=True)


def vlc_frames(vlc):
    """(frames displayed, frames lost) so far, or None when nothing plays."""
    text = vlc.cmd("stats") or ""
    shown, lost = re.search(r"frames displayed\s*:\s*(\d+)", text), re.search(r"frames lost\s*:\s*(\d+)", text)
    return (int(shown.group(1)), int(lost.group(1))) if shown and lost else None


def cpu_ticks():
    """(busy, total) jiffies across all cores, from /proc/stat."""
    with open("/proc/stat") as f:
        ticks = [int(v) for v in f.readline().split()[1:]]
    return sum(ticks) - ticks[3] - ticks[4], sum(ticks)  # idle and iowait aren't busy


@app.route("/api/perftest", methods=["POST"])
def api_perftest():
    """Watch whatever VLC is playing for PERF_SECONDS: frames shown and lost, CPU."""
    vlc = artnet.Vlc()
    try:
        start, cpu0 = vlc_frames(vlc), cpu_ticks()
        if start is None:
            return jsonify(error="Nothing is playing. Start a video or the stream, then test."), 409
        time.sleep(PERF_SECONDS)
        end, cpu1 = vlc_frames(vlc), cpu_ticks()
    finally:
        vlc.close()
    if end is None or end[0] < start[0]:
        return jsonify(error="Playback stopped or restarted during the test. Try again."), 409
    busy, total = cpu1[0] - cpu0[0], cpu1[1] - cpu0[1]
    return jsonify(seconds=PERF_SECONDS, fps=round((end[0] - start[0]) / PERF_SECONDS, 1),
                   lost=end[1] - start[1], cpu=round(100 * busy / max(total, 1)),
                   mode=display_margins.output())


@app.route("/api/fit", methods=["POST"])
def api_fit():
    return save_choice(FIT_FILE, FIT_MODES)


@app.route("/api/source", methods=["POST"])
def api_source():
    reply = save_choice(SOURCE_FILE, SOURCE_MODES)
    try:  # wake the player so it switches now, not at its next 3 s poll
        with open(artnet.PLAYER_PID) as f:
            os.kill(int(f.read()), signal.SIGUSR1)
    except (OSError, ValueError):
        pass
    return reply


@app.route("/api/files")
def api_files():
    data = usb_files.listing()
    data["pending"] = usb_files.pending()
    data["result"] = usb_files.last_result()
    return jsonify(data)


@app.route("/api/files", methods=["POST"])
def api_files_apply():
    data = request.get_json(silent=True) or {}
    turn_on, turn_off = data.get("on", []), data.get("off", [])
    with files_lock:
        current = usb_files.listing()
        if not current["mounted"]:
            return jsonify(error="No USB drive is plugged in."), 409
        if data.get("drive") != current["drive"]:
            return jsonify(error="The USB drive changed. The list has been reloaded."), 409
        if usb_files.pending():
            return jsonify(error="Still applying the previous change."), 409
        on_now = {f["name"] for f in current["files"] if f["on"]}
        off_now = {f["name"] for f in current["files"] if not f["on"]}
        for names, where in ((turn_off, on_now), (turn_on, off_now)):
            if not isinstance(names, list) or not all(isinstance(n, str) and n in where for n in names):
                return jsonify(error="The file list is out of date. Reload and try again."), 409
        if not turn_on and not turn_off:
            return jsonify(error="Nothing to change."), 400
        req_id = usb_files.write_request(current["drive"], turn_on, turn_off)
    return jsonify(id=req_id), 202


@app.route("/api/artnet")
def api_artnet():
    return jsonify(config=artnet.load_config(), status=artnet.read_status(),
                   channels=artnet.CHANNELS)


@app.route("/api/artnet", methods=["POST"])
def api_artnet_save():
    try:
        cfg = artnet.clean_config(request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify(error="Not saved: %s." % e), 400
    artnet.save_config(cfg)  # artnet.py notices the file change within a second
    return jsonify(config=cfg)


def network_busy():
    status = netconfig.read_status() or {}
    return (os.path.exists(netconfig.REQUEST)
            or (status.get("state") == "trial" and status.get("remaining", 0) > 0))


@app.route("/api/network")
def api_network():
    info = {"live": netconfig.live(), "status": netconfig.read_status(),
            "pending": os.path.exists(netconfig.REQUEST),
            "trial_seconds": netconfig.TRIAL_SECONDS, "hostname": socket.gethostname()}
    try:
        with open("/sys/class/net/%s/address" % netconfig.DEVICE) as f:
            info["mac"] = f.read().strip()
    except OSError:
        info["mac"] = ""
    try:
        method = netconfig.profile(netconfig.connection())["ipv4.method"]
        info["method"] = "static" if method == "manual" else "dhcp"
    except Exception:
        info["method"] = "unknown"
    return jsonify(info)


@app.route("/api/network", methods=["POST"])
def api_network_apply():
    data = request.get_json(silent=True) or {}
    try:
        settings = netconfig.validate(data)
    except ValueError as e:
        return jsonify(error="Not applied: %s." % e), 400
    if network_busy():
        return jsonify(error="A network change is already being tried out."), 409
    req = dict(settings, id="%d" % (time.time() * 1000), trial=True)
    if isinstance(data.get("trial_seconds"), int):
        req["trial_seconds"] = data["trial_seconds"]  # netconfig clamps it to 30-600 s
    tmp = netconfig.REQUEST + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(req, f)
        os.replace(tmp, netconfig.REQUEST)
    except OSError:
        return jsonify(error="The network service isn't available on this Pi."), 500
    return jsonify(id=req["id"], settings=settings), 202


def network_answer(path):
    status = netconfig.read_status() or {}
    if status.get("state") != "trial" or status.get("remaining", 0) <= 0:
        return jsonify(error="No network change is being tried out."), 409
    open(path, "w").close()
    return jsonify(ok=True)


@app.route("/api/network/keep", methods=["POST"])
def api_network_keep():
    return network_answer(netconfig.KEEP)


@app.route("/api/network/revert", methods=["POST"])
def api_network_revert():
    return network_answer(netconfig.REVERT)


@app.route("/api/rtsp", methods=["POST"])
def api_rtsp():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    with open(RTSP_FILE, "w") as f:
        f.write(url)
    return jsonify(rtsp_url=url)


@app.route("/api/reboot", methods=["POST"])
def api_reboot():
    try:
        open(REBOOT_REQUEST, "w").close()
    except OSError as e:
        return jsonify(error="reboot service not available: %s" % e.strerror), 500
    return jsonify(rebooting=True)


@app.route("/download")
def download():
    return send_file(RTSP_FILE, as_attachment=True)


def serve(port):
    app.run(host="0.0.0.0", port=port, use_reloader=False, threaded=True)


def serve_port_80():
    # Port 80 lets the panel answer on a bare http://<pi-ip>/ with no port number.
    # Binding it needs CAP_NET_BIND_SERVICE, granted by rtsp-web.service. If that
    # is missing, log it and carry on - port 5000 must not go down with it.
    try:
        serve(80)
    except OSError as e:
        print("could not bind port 80 (%s); serving on 5000 only" % e, file=sys.stderr)


if __name__ == "__main__":
    threading.Thread(target=serve_port_80, daemon=True).start()
    # 5000 stays served by the main thread, so old bookmarks keep working.
    serve(5000)
