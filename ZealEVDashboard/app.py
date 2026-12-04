import os
import sys
from datetime import datetime
from functools import wraps
from flask import Flask, jsonify, request, render_template, session, redirect, url_for, send_file, abort

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from config_loader import load_config

_cfg = load_config()
_auth = _cfg.get("auth", {})
_server = _cfg.get("servers", {}).get("zealEVDashboard") or _cfg.get("servers", {}).get("ioeTestUI", {})
from dashboard_data import battery_history, battery_live, convertor_status, hourly_data, parse_day
from bms_controller import (
    COMMANDS,
    ACTIONS,
    VALID_STRINGS,
    VALID_ACTIONS,
    BAT_SERVER_IP,
    BAT_SERVER_PORT,
    send_command_batch,
    get_all_statuses,
    battery_verification_healthy,
    conv_socket,
    conv_set_current_hex,
    converter_on,
    converter_off,
    CONV_SERVER_IP,
    CONV_SERVER_PORT,
    CONV_MAX_AMPS,
)

app = Flask(__name__)
app.secret_key = os.urandom(24)

AUTH_USER = _auth.get("username")
AUTH_PASS = _auth.get("password")

# Directory that holds AFE converter *.log files.
# Requested path was /home/tenet/ems/py_scripts/afeConvertor (does not exist
# on this host); actual logs live in /home/tenet/ems/py_script.
# Override with env var AFE_LOG_DIR if needed.
_LOG_DIR_CANDIDATES = [
    os.environ.get("AFE_LOG_DIR", "").strip(),
    "/home/tenet/ems/py_scripts/afeConvertor",
    "/home/tenet/ems/py_script",
]
LOG_DIR = next((d for d in _LOG_DIR_CANDIDATES if d and os.path.isdir(d)), "/home/tenet/ems/py_script")


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("logged_in"):
            if request.path.startswith("/api/"):
                return jsonify({"success": False, "message": "Unauthorized"}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)

    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("logged_in"):
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if username == AUTH_USER and password == AUTH_PASS:
            session["logged_in"] = True
            return redirect(url_for("index"))
        error = "Invalid username or password"
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    return render_template("dashboard.html")


@app.route("/dashboard")
@login_required
def dashboard():
    return redirect(url_for("index"))


@app.route("/control")
@login_required
def control():
    return render_template("index.html")


@app.route("/logs")
@login_required
def logs():
    return render_template("logs.html")


@app.route("/api/dashboard/battery/live", methods=["GET"])
@login_required
def api_dashboard_battery_live():
    try:
        return jsonify(battery_live())
    except Exception:
        app.logger.exception("battery live query failed")
        return jsonify({"success": False, "message": "Database error"}), 500


@app.route("/api/dashboard/battery/history", methods=["GET"])
@login_required
def api_dashboard_battery_history():
    try:
        rows = battery_history(request.args.get("limit", 50))
        return jsonify({"success": True, "rows": rows})
    except Exception:
        app.logger.exception("battery history query failed")
        return jsonify({"success": False, "message": "Database error"}), 500


@app.route("/api/dashboard/convertor", methods=["GET"])
@login_required
def api_dashboard_convertor():
    try:
        return jsonify({"success": True, "data": convertor_status()})
    except Exception:
        app.logger.exception("convertor query failed")
        return jsonify({"success": False, "message": "Database error"}), 500


@app.route("/api/dashboard/hourly", methods=["GET"])
@login_required
def api_dashboard_hourly():
    day = request.args.get("date")
    try:
        day_iso = parse_day(day)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid date (expected YYYY-MM-DD)"}), 400

    try:
        return jsonify({"success": True, "date": day_iso, "rows": hourly_data(day_iso)})
    except Exception:
        app.logger.exception("hourly query failed")
        return jsonify({"success": False, "message": "Database error"}), 500


@app.route("/api/status", methods=["GET"])
@login_required
def api_status():
    print("Battery Status")
    return jsonify(
        {
            "connected": battery_verification_healthy(),
            "host": BAT_SERVER_IP,
            "port": BAT_SERVER_PORT,
            "strings": get_all_statuses(),
        }
    )


@app.route("/api/send", methods=["POST"])
@login_required
def api_send():
    data = request.get_json(silent=True) or {}
    raw_strings = data.get("strings", [])
    action = str(data.get("action", ""))

    if action not in VALID_ACTIONS:
        return jsonify({"success": False, "message": f"Invalid action: {action}"}), 400

    if not isinstance(raw_strings, list) or not raw_strings:
        return jsonify({"success": False, "message": "No strings selected"}), 400

    strings = []
    for s in raw_strings:
        s = str(s).strip()
        if s not in VALID_STRINGS:
            return jsonify({"success": False, "message": f"Invalid string: {s}"}), 400
        if s not in strings:
            strings.append(s)

    results = send_command_batch(action, strings)
    all_ok = all(r["success"] for r in results)
    return jsonify(
        {
            "success": all_ok,
            "action": action,
            "results": results,
        }
    )


@app.route("/api/conv/status", methods=["GET"])
@login_required
def api_conv_status():
    return jsonify(
        {
            "connected": conv_socket.is_connected(),
            "host": CONV_SERVER_IP,
            "port": CONV_SERVER_PORT,
        }
    )


@app.route("/api/conv/on", methods=["POST"])
@login_required
def api_conv_on():
    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode", "")).upper()
    amps_raw = data.get("amps")

    if mode not in ("CHG", "DCHG"):
        return jsonify({"success": False, "message": f"Invalid mode: {mode}"}), 400
    try:
        amps = float(amps_raw)
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "Invalid amps value"}), 400
    if not (0 < amps <= CONV_MAX_AMPS):
        return jsonify({"success": False, "message": f"Amps must be between 0 and {CONV_MAX_AMPS}"}), 400

    discharge = mode == "DCHG"
    return jsonify(converter_on(mode, amps, discharge))


@app.route("/api/conv/off", methods=["POST"])
@login_required
def api_conv_off():
    return jsonify(converter_off())


@app.route("/api/conv/setcurrent", methods=["GET"])
@login_required
def api_conv_setcurrent():
    mode = str(request.args.get("mode", "CHG")).upper()
    amps_raw = request.args.get("amps", "")
    try:
        amps = float(amps_raw)
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "Invalid amps value"}), 400
    discharge = mode == "DCHG"
    return jsonify(
        {
            "mode": mode,
            "amps": amps,
            "hex": conv_set_current_hex(amps, discharge),
        }
    )


def _is_safe_log_name(name):
    """Only allow plain '*.log' filenames (no paths, no traversal)."""
    if not name or not name.endswith(".log"):
        return False
    if "/" in name or "\\" in name or "\x00" in name:
        return False
    if name in (".", "..") or ".." in name:
        return False
    if os.path.basename(name) != name:
        return False
    return True


@app.route("/api/logs", methods=["GET"])
@login_required
def api_logs():
    """List *.log files in LOG_DIR (newest first)."""
    try:
        files = []
        if os.path.isdir(LOG_DIR):
            for entry in os.listdir(LOG_DIR):
                if not entry.endswith(".log"):
                    continue
                full = os.path.join(LOG_DIR, entry)
                if not os.path.isfile(full):
                    continue
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                files.append(
                    {
                        "name": entry,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "mtime_str": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    }
                )
        files.sort(key=lambda x: x["mtime"], reverse=True)
        return jsonify({"success": True, "log_dir": LOG_DIR, "files": files})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/api/logs/download", methods=["GET"])
@login_required
def api_logs_download():
    """Download a single *.log file as attachment."""
    fname = request.args.get("file", "")
    if not _is_safe_log_name(fname):
        return jsonify({"success": False, "message": "Invalid file name (only *.log allowed)"}), 400
    base = os.path.realpath(LOG_DIR)
    full = os.path.realpath(os.path.join(base, fname))
    if not full.startswith(base + os.sep):
        return jsonify({"success": False, "message": "Invalid file path"}), 400
    if not os.path.isfile(full):
        return jsonify({"success": False, "message": "File not found"}), 404
    return send_file(full, as_attachment=True, download_name=fname)


if __name__ == "__main__":
    app.run(host=_server.get("host"), port=_server.get("port"), threaded=True)
