from flask import Flask, jsonify, render_template, request, send_file
import json
import os
import socket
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
FRAME = {"width": display_margins.WIDTH, "height": display_margins.HEIGHT}

# Ports 80 and 5000 are served by two threads of this one process.
margins_lock = threading.Lock()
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
        "frame": FRAME,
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


@app.route("/api/margins", methods=["POST"])
def api_margins():
    data = request.get_json(silent=True) or {}
    margins = {}
    for edge in display_margins.EDGES:
        value = data.get(edge)
        if not isinstance(value, int) or isinstance(value, bool) \
                or not 0 <= value <= display_margins.MAX_MARGIN:
            return jsonify(error="%s must be a whole number 0-%d"
                           % (edge, display_margins.MAX_MARGIN)), 400
        margins[edge] = value
    with margins_lock:
        display_margins.save(margins)
        error = display_margins.apply(margins)
    if error:
        # Saved either way, so player.sh applies it at the next VLC start.
        return jsonify(margins=margins, error=error), 500
    return jsonify(margins=margins)


@app.route("/api/fit", methods=["POST"])
def api_fit():
    return save_choice(FIT_FILE, FIT_MODES)


@app.route("/api/source", methods=["POST"])
def api_source():
    return save_choice(SOURCE_FILE, SOURCE_MODES)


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
