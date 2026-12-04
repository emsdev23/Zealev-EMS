import socket
import threading
import time
import logging
import json
import os
import sys
from datetime import datetime

import requests

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from config_loader import load_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("bmsController")

data = load_config()
_ioe = data.get("ioe", {})

BAT_SERVER_IP = _ioe.get("host")
BAT_SERVER_PORT = _ioe.get("port")
SEND_TIMEOUT = 10.0

REPLY_BASE = f"http://{_ioe.get('reply_host')}:{_ioe.get('reply_port')}"

MAX_RETRIES = 5
RETRY_DELAY = 2
VERIFY_WAIT_SEC = 3.0

REPLY_URL = {
    n: f"{REPLY_BASE}/ioest{n}reply"
    for n in ("1", "2", "3", "4", "5")
}

CONV_SERVER_IP = _ioe.get("afehost")
CONV_SERVER_PORT = _ioe.get("afeport")
CONV_RECV_TIMEOUT = 5.0
CONV_MAX_AMPS = 400

CONV_WORKING_MODE_CHG = bytes.fromhex("8802A400F820010000000000A1")
CONV_WORKING_MODE_DCHG = bytes.fromhex("8802A400F820010000000000A2")
CONV_MODULE_ON = bytes.fromhex("8802A400F811100000DBBA00A0")
CONV_MODULE_OFF = bytes.fromhex("8802A400F811100000000000A1")
CONV_FAN_SPEED = bytes.fromhex("8802A400F84002000000000064")
CONV_SET_VOLT_CHG = bytes.fromhex("8802A400F821010000000C3500")
CONV_SET_VOLT_DCHG = bytes.fromhex("8802A400F8210100000006B6C0")

COMMANDS = {
    "preON": {
        "1": bytes.fromhex("851821110C01FFFFFFFF000000"),
        "2": bytes.fromhex("851822120C0100FFFFFFFF0000"),
        "3": bytes.fromhex("851823130C01FFFFFFFF000000"),
        "4": bytes.fromhex("851824140C01FFFFFFFF000000"),
        "5": bytes.fromhex("851825150C01FFFFFFFF000000"),
    },
    "preOFF": {
        "1": bytes.fromhex("851821110C0200FFFFFFFF0000"),
        "2": bytes.fromhex("851822120C02FFFFFFFF000000"),
        "3": bytes.fromhex("851823130C0200FFFFFFFF0000"),
        "4": bytes.fromhex("851824140C0200FFFFFFFF0000"),
        "5": bytes.fromhex("851825150C0200FFFFFFFF0000"),
    },
    "mainON": {
        "1": bytes.fromhex("851821110C0001FFFFFFFF0000"),
        "2": bytes.fromhex("851822120C0001FFFFFFFF0000"),
        "3": bytes.fromhex("851823130C0001FFFFFFFF0000"),
        "4": bytes.fromhex("851824140C0001FFFFFFFF0000"),
        "5": bytes.fromhex("851825150C0001FFFFFFFF0000"),
    },
    "mainOFF": {
        "1": bytes.fromhex("851821110C0002FFFFFFFF0000"),
        "2": bytes.fromhex("851822120C0002FFFFFFFF0000"),
        "3": bytes.fromhex("851823130C0002FFFFFFFF0000"),
        "4": bytes.fromhex("851824140C0002FFFFFFFF0000"),
        "5": bytes.fromhex("851825150C0002FFFFFFFF0000"),
    },
}

ACTIONS = {
    "preON": "Pre ON",
    "preOFF": "Pre OFF",
    "mainON": "Main ON",
    "mainOFF": "Main OFF",
}

EXPECTED_STATUS = {
    "preON": ("preConSts", "1"),
    "preOFF": ("preConSts", "2"),
    "mainON": ("mainConsSts", "1"),
    "mainOFF": ("mainConsSts", "2"),
}

VALID_STRINGS = list("12345")
VALID_ACTIONS = list(ACTIONS.keys())


class BmsSocket:
    """Single persistent, thread-safe TCP connection to the BMS with
    auto-reconnect. The device tolerates only one client connection at a
    time, so a fresh socket per request is avoided."""

    def __init__(self, host: str, port: int, timeout: float = SEND_TIMEOUT):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock = None
        self._lock = threading.Lock()
        try:
            self._connect()
        except Exception as ex:
            logger.warning(
                f"Initial BMS connection to {host}:{port} failed: {ex}; "
                "will reconnect on demand"
            )

    def _connect(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect((self.host, self.port))
        self._sock = sock
        logger.info(f"Connected to BMS at {self.host}:{self.port}")

    def _reconnect(self):
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass
        self._sock = None

        backoff = 2
        while True:
            try:
                self._connect()
                return
            except Exception as ex:
                logger.error(f"BMS reconnect failed: {ex}; retrying in {backoff}s")
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)

    def is_connected(self) -> bool:
        return self._sock is not None

    def send(self, data: bytes):
        if self._sock is None:
            raise ConnectionError("BMS socket not connected")
        with self._lock:
            self._sock.sendall(data)
        logger.debug(f"Sent    : {data.hex().upper()}")

    def close(self):
        try:
            if self._sock:
                self._sock.close()
        except Exception:
            pass
        self._sock = None


def get_string_status(string_no: str):
    """Fetches the latest battery status for a string from the reply API.

    Returns (status_dict, error_reason). status_dict is None when the reply
    API could not return valid JSON data for the string."""
    url = REPLY_URL[string_no]
    try:
        resp = requests.get(url, timeout=8)
        if resp.status_code != 200:
            return None, f"HTTP {resp.status_code} from reply API"
        if not resp.headers.get("Content-Type", "").startswith("application/json"):
            return None, resp.text.strip()[:120]
        data = resp.json()
        if not isinstance(data, dict) or "preConSts" not in data:
            return None, str(data)[:120]
        return data, None
    except requests.RequestException as ex:
        return None, f"reply API unreachable: {ex}"
    except ValueError as ex:
        return None, f"invalid reply API response: {ex}"


def _send_battery(command: bytes, display: str):
    """Send command bytes over a brand-new TCP connection, then close it.

    The device commits to a single client and closes/kicks secondary or idle
    connections, so a reused stale socket can silently drop a frame. A fresh
    connection per send matches the proven field scripts.
    Returns (True, None) on success, (False, error) otherwise."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(SEND_TIMEOUT)
        try:
            sock.connect((BAT_SERVER_IP, BAT_SERVER_PORT))
            sock.sendall(command)
        finally:
            sock.close()
        logger.info(f"{display} sent | {command.hex().upper()}")
        return True, None
    except Exception as ex:
        logger.error(f"{display} send failed: {ex}")
        return False, str(ex)


def send_command_batch(action: str, strings: list, max_retries: int = MAX_RETRIES):
    """Send a battery command to all `strings`, wait VERIFY_WAIT_SEC (3s),
    then verify each string against the configured reply API.
    Strings that fail are re-sent and re-checked, up to `max_retries` total
    attempts, waiting RETRY_DELAY (2s) between cycles.

    Delta guard: a string is only CONFIRMED when the observed status equals
    the expected value AND (there was no baseline, or it was already the
    expected value, or it actually changed from the pre-read baseline) — a
    stale reply frame cannot fabricate a confirmation for a real change.
    """
    field, expected = EXPECTED_STATUS[action]
    display = ACTIONS[action]

    pre = {}
    for s in strings:
        data, err = get_string_status(s)
        pre[s] = str(data.get(field)) if data is not None else None

    pending = list(strings)
    results = {}
    reasons = {}

    for cycle in range(1, max_retries + 1):
        if not pending:
            break

        for s in pending:
            ok, err = _send_battery(
                COMMANDS[action][s], f"{display} | String {s} (cycle {cycle})"
            )
            if not ok:
                reasons[s] = f"command not delivered: {err}"

        time.sleep(VERIFY_WAIT_SEC)

        for s in list(pending):
            data, err = get_string_status(s)
            if data is None:
                reasons[s] = err
                continue
            obs = str(data.get(field))
            baseline = pre.get(s)
            delta_ok = baseline is None or baseline == expected or obs != baseline
            if obs == expected and delta_ok:
                results[s] = {
                    "string": s,
                    "success": True,
                    "confirmed": True,
                    "attempts": cycle,
                    "observed": data,
                    "message": f"{display} | String {s} CONFIRMED ({field}={obs})",
                    "sent_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
                pending.remove(s)
            else:
                reasons[s] = f"{field}={obs}"

        logger.info(
            f"{display} cycle {cycle}: confirmed {len(strings) - len(pending)}/{len(strings)}; pending {sorted(pending)}"
        )
        if pending:
            time.sleep(RETRY_DELAY)

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for s in pending:
        reason = reasons.get(s) or "no confirmation from reply API"
        results[s] = {
            "string": s,
            "success": False,
            "confirmed": False,
            "attempts": max_retries,
            "observed": None,
            "reason": reason,
            "message": f"{display} | String {s} FAILED after {max_retries} attempts — {reason}",
            "sent_at": now,
        }

    return [results[s] for s in strings]


def send_command(action: str, string_no: str, max_retries: int = MAX_RETRIES):
    """Single-string convenience wrapper around send_command_batch."""
    return send_command_batch(action, [string_no], max_retries)[0]


def get_all_statuses():
    """Live status for all strings via the reply API."""
    statuses = {}
    for n in VALID_STRINGS:
        data, err = get_string_status(n)
        fresh = data is not None
        statuses[n] = {
            "string": n,
            "fresh": fresh,
            "preConSts": data.get("preConSts") if fresh else None,
            "mainConsSts": data.get("mainConsSts") if fresh else None,
            "batterySts": data.get("batterySts") if fresh else None,
            "batteryVolt": data.get("batteryVolt") if fresh else None,
            "batteryCurent": data.get("batteryCurent") if fresh else None,
        }
    return statuses


def battery_verification_healthy() -> bool:
    """True when the reply API can return fresh battery telemetry for at
    least one string. Used as the FE's 'connected' signal — the FE never
    holds a battery socket, so the reply pipeline is the source of truth."""
    for n in VALID_STRINGS:
        data, _ = get_string_status(n)
        if data is not None:
            return True
    return False


# --------------------------------------------------------------------------
# Converter (AFE) control
# --------------------------------------------------------------------------
conv_socket = BmsSocket(CONV_SERVER_IP, CONV_SERVER_PORT, timeout=CONV_RECV_TIMEOUT)


def conv_set_current_hex(amps: float, discharge: bool) -> str:
    """Builds the 26-char setCurrent frame from amps and direction.

    value = amps * 2 * 1000  (e.g. 7.5 A -> 15000 -> 003A98)
    DCHG: flag byte 80, CHG: flag byte 00
    Max supported: 400 A -> 800000 -> 0C3500 (fits in 6 hex digits)
    """
    value = int(round(amps * 2 * 1000))
    flag = "80" if discharge else "00"
    return f"8802A400F821020000{flag}{value:06X}"


def conv_recv() -> str:
    """Reads one response frame from the converter socket and returns the
    raw hex string (no spaces). Returns 'NO_RESPONSE' on timeout/error."""
    if conv_socket._sock is None:
        return "NO_RESPONSE (socket not connected)"
    try:
        with conv_socket._lock:
            data = conv_socket._sock.recv(10240)
        if not data:
            return "NO_RESPONSE (socket closed)"
        return data.hex().upper()
    except socket.timeout:
        return "NO_RESPONSE (timeout)"
    except Exception as ex:
        logger.error(f"Converter recv error: {ex}")
        return f"NO_RESPONSE ({ex})"


def _conv_send(cmd: bytes, step_name: str) -> dict:
    """Sends one converter command and reads the response. Returns a step
    dict with the raw response hex (getData equivalent)."""
    try:
        if conv_socket._sock is None:
            raise ConnectionError("Converter socket not connected")
        conv_socket.send(cmd)
    except Exception as ex:
        logger.error(f"{step_name} send failed: {ex}")
        return {
            "step": step_name,
            "sent": cmd.hex().upper(),
            "response": f"SEND_ERROR ({ex})",
            "error": True,
        }
    response = conv_recv()
    logger.info(f"{step_name} -> {response}")
    return {
        "step": step_name,
        "sent": cmd.hex().upper(),
        "response": response,
        "error": False,
    }


def converter_on(mode: str, amps: float, discharge: bool) -> dict:
    """Runs the full converter start sequence in the exact order/timing of
    the legacy script. Returns per-step responses (getData log)."""
    # Reconnect fresh up front so a long-idle socket can't silently drop
    # the first step of the sequence.
    try:
        conv_socket._reconnect()
    except Exception as ex:
        logger.warning(f"Converter fresh reconnect failed: {ex}")

    steps = []

    if discharge:
        steps.append(_conv_send(CONV_WORKING_MODE_DCHG, "Working mode ON (DCHG)"))
        time.sleep(2)
        steps.append(_conv_send(CONV_MODULE_ON, "Module ON"))
        time.sleep(10)
        steps.append(_conv_send(CONV_FAN_SPEED, "Fan speed"))
        time.sleep(2)
        steps.append(_conv_send(CONV_SET_VOLT_DCHG, "Set voltage (DCHG)"))
        time.sleep(2)
        steps.append(_conv_send(bytes.fromhex(conv_set_current_hex(amps, True)), f"Set current ({amps}A DCHG)"))
        time.sleep(10)
        steps.append(_conv_send(CONV_MODULE_ON, "Module ON"))
    else:
        steps.append(_conv_send(CONV_WORKING_MODE_CHG, "Working mode ON (CHG)"))
        time.sleep(2)
        steps.append(_conv_send(CONV_MODULE_ON, "Module ON"))
        time.sleep(10)
        steps.append(_conv_send(CONV_FAN_SPEED, "Fan speed"))
        time.sleep(2)
        steps.append(_conv_send(CONV_SET_VOLT_CHG, "Set voltage (CHG)"))
        time.sleep(2)
        steps.append(_conv_send(bytes.fromhex(conv_set_current_hex(amps, False)), f"Set current ({amps}A CHG)"))
        time.sleep(10)
        steps.append(_conv_send(CONV_MODULE_ON, "Module ON"))

    module_on_errors = [
        s for s in steps if s["step"].startswith("Module ON") and s["response"][10:14] == "4002"
    ]
    success = not module_on_errors
    return {
        "success": success,
        "mode": mode,
        "amps": amps,
        "steps": steps,
        "message": "Converter ON complete" if success else "Module ON error (4002) during sequence",
    }


def converter_off() -> dict:
    """Sends only moduleOFF and returns the response hex."""
    try:
        conv_socket._reconnect()
    except Exception as ex:
        logger.warning(f"Converter fresh reconnect failed: {ex}")
    step = _conv_send(CONV_MODULE_OFF, "Module OFF")
    return {
        "success": not step["error"],
        "steps": [step],
        "message": "Converter OFF" if not step["error"] else "Module OFF send failed",
    }
