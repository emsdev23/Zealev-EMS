"""
IOE Battery — All Strings + Cell Voltage + Cell Temperature + Cell Min/Max
monitor.

Reads Modbus-TCP style packets for N battery strings, per-module cell
voltage / cell temperature frames, AND per-string cell min/max frames
from a single BMS device, over a SINGLE shared TCP connection, and
inserts records into MySQL every INSERT_INTERVAL_SEC seconds (cell
min/max is additionally throttled to once per string per
MINMAX_INSERT_INTERVAL_SEC, matching its original behaviour).

Why everything lives in one process/connection:
The device only tolerates a single client connection at a time. Running
separate processes (battery strings, cell voltage, cell temperature,
cell min/max), each opening its own socket to the same IP:port, causes
the device to accept a new connection and then immediately close
whichever client it was already committed to — showing up as "Socket
closed by peer" storms across all of them simultaneously. Consolidating
into one process with one connection removes that contention entirely.

Packet types seen on the shared stream, identified by header bytes:
    88 18 03 1N              -> function code 03 (telemetry) for string N
    88 18 13 1N              -> function code 13 (energy)     for string N
    88 18 07 0C SS MM        -> cell voltage frame for string SS, module MM (13 bytes)
    88 18 06 0C SS MM        -> cell temperature frame for string SS, module MM (13 bytes)
    88 18 09 1N ...          -> cell min/max frame for string N (13 bytes)
and each battery string has its own reset command:
    85 18 (0x20+N) (0x10+N) 0C 00 00 01 FF FF FF 00 00

*** UNVERIFIED HYPOTHESIS — READ BEFORE TRUSTING THIS DATA ***
The original version of this script only ever saw ONE voltage/temperature
sample frame and treated byte 4 of the header as a fixed "0x11". Every
other place in this protocol (telemetry prefix "1N", reset command byte
using 0x20+N/0x10+N) encodes the string number as 0x10+N, so it's very
likely that "fixed" 0x11 byte is actually "0x10 + stringNo" and would
read 0x12, 0x13, ... for strings 2, 3, .... This version decodes it that
way (see CellVoltageParser.decode / CellTempParser.decode and
STRING_BYTE_MIN/STRING_BYTE_MAX below), but this has NOT been confirmed
against a real capture from any string other than string 1.

Before relying on this in production:
  1. Capture a raw voltage or temperature frame from a string other than
     string 1 (e.g. enable DEBUG logging and look for "Unrecognized
     packet prefix" or dump `module_buffer` for a few seconds).
  2. Confirm byte index 4 of that frame reads 0x10+stringNo (e.g. 0x12
     for string 2).
  3. If it does NOT match, revert VOLTAGE_HEADER/TEMP_HEADER to a fixed
     5-byte header ("8818070C11"/"8818060C11") and drop the stringNo
     field — the original single-string assumption was correct.

Architecture:
  - BmsSocket        : thread-safe TCP socket with automatic reconnect/backoff.
  - BatteryParser     : parses battery-string fc-03/fc-13 packet pairs.
  - CellVoltageParser : parses a single 13-byte cell-voltage frame.
  - CellTempParser    : parses a single 13-byte cell-temperature frame.
  - MinMaxParser      : parses a single 13-byte cell min/max frame.
  - LatestReadings    : shared, lock-protected holder of {key: record},
                         reused for strings and min/max strings.
  - QueuedReadings    : like LatestReadings but accumulates every reading
                         per key (keyed by (stringNo, moduleNo)) between
                         drains, used for voltage/temperature modules.
  - reader_loop() runs in a background thread: recv -> extract known
                    fixed-length frames (voltage/temp/minmax) from an
                    accumulating buffer -> hand any leftover bytes to the
                    existing string-packet identification path -> update
                    the relevant readings holder. Never blocks inserts.
  - main()        runs a drift-corrected 15s loop that inserts whatever is
                    currently held for EACH string and EACH (string,
                    module) pair, using a single persistent DB connection
                    with reconnect-on-failure. Cell min/max inserts are
                    additionally gated per-string to at most once every
                    MINMAX_INSERT_INTERVAL_SEC (60s by default).

NOTE on framing:
Cell voltage / cell temperature / cell min-max frames are FIXED LENGTH
(13 bytes) with a known header, so they are reassembled correctly even
if a frame is split across two recv() calls (see `module_buffer` +
`extract_module_frames`). Battery-string packets (fc 03/13) are still
assumed to arrive whole within a single recv() call, matching the
original script's behaviour.

NOTE on the min/max throttle:
The original standalone script used a single GLOBAL `last_cell_insert`
timestamp shared across ALL strings — meaning only the first string's
min/max packet within each 60s window ever got inserted, and every other
string's packet in that same window was silently dropped. This version
throttles PER STRING instead (each string gets its own 60s window), so
all strings' min/max data actually reaches the database. If you actually
want the original shared/global throttle behaviour, let me know and I'll
revert that part.

NOTE on duplicate inserts after reconnect:
BmsSocket._reconnect() can, in principle, cause the device to resend a
frame that was already parsed and queued right before the disconnect.
The voltage/temperature inserts use `INSERT IGNORE` against a
`UNIQUE KEY (stringNo, moduleNo, recordTimestamp)` (see the accompanying
schema file) so a duplicate frame fails the insert silently instead of
raising or double-counting. If your table doesn't have that unique key
yet, add it before relying on this behaviour.

SINGLE-OWNER CONTRACT (read this before writing any new BMS code):
The BMS device accepts exactly ONE TCP client. This process owns that
connection. Any new code that calls
`socket.connect((SERVER_IP, SERVER_PORT))` — even briefly, even from
telnet — kicks THIS process off the device and the frames that arrive
during the re-connect window are gone from the wire forever (the device
does not buffer for us), so the database WILL have gaps.
  - DO NOT open a second TCP connection to SERVER_IP:SERVER_PORT.
  - To SEND a command (reset, contactor, any future frame): connect to
    the local broker socket (BROKER_SOCK_PATH, default
    /tmp/ioeBmsBroker.sock) and send JSON `{"cmd": "send",
    "hex": "<hex bytes>", "label": "..."}`. The broker transmits it on
    the single shared connection and replies `{"ok": true}`.
    CLI: `python3 ioeAllData.py --send <hex> [--label ...]`
  - To READ live data: use `{"cmd": "snapshot"}` /
    `python3 ioeAllData.py --snapshot`, or read MySQL. Do not sniff the
    BMS port.
  - Only one copy of this logger may run: a second copy exits via the
    SINGLE_INSTANCE_LOCK instead of stealing the connection.
Non-cooperative direct connections cannot be prevented in software;
when one happens this process reconnects fast (sub-second) and logs the
gap explicitly — but the frames lost during the kick are unrecoverable.
"""

import os
import sys
import json
import time
import socket
import queue
import logging
import logging.handlers
import threading
from datetime import datetime

import mysql.connector

# --------------------------------------------------------------------------
# Configuration (env-overridable; avoid hardcoding secrets in source control)
# --------------------------------------------------------------------------
CREDS_FILE = os.getenv("BMS_CREDS_FILE", "/home/tenet/ems/Creds/db_creds.json")

_creds = {}
if os.path.exists(CREDS_FILE):
    try:
        with open(CREDS_FILE, "r") as f:
            _creds = json.load(f)
    except Exception:
        _creds = {}

_ioe_creds = _creds.get("ioe", {})

SERVER_IP = os.getenv("BMS_SERVER_IP", _ioe_creds.get("host", "10.3.6.15"))
SERVER_PORT = int(os.getenv("BMS_SERVER_PORT", _ioe_creds.get("port", 502)))

DB_CONFIG = {
    "host": os.getenv("EMS_DB_HOST", "121.242.232.211"),
    "user": os.getenv("EMS_DB_USER", "emsroot"),
    "password": os.getenv("EMS_DB_PASSWORD", "22@teneT"),
    "database": os.getenv("EMS_DB_NAME", "EMS"),
    "port": int(os.getenv("EMS_DB_PORT", "3306")),
}

INSERT_INTERVAL_SEC = 15
MINMAX_INSERT_INTERVAL_SEC = 60  # matches the original script's throttle
NUM_STRINGS = int(os.getenv("BMS_NUM_STRINGS", "5"))
NUM_MODULES = int(os.getenv("BMS_NUM_MODULES", "17"))  # cell voltage/temp modules per string

# Cell voltage: 6 cells/module, 9 bits each, scale 0.01 V/bit (confirmed).
# Cell temperature: 7 thermistor slots/module, 1 byte each, scale TBD
# (see raw_to_temperature below) - only the first N are believed to carry
# real sensors per the datasheet description ("4 Thermistors/Module").
NUM_ACTIVE_THERMISTORS = 4

MODULE_FRAME_LENGTH = 13

# Fixed 4-byte prefix shared by every string's voltage/temperature frame.
# Byte 4 (immediately after this prefix) is the string-number byte,
# 0x10 + stringNo — see the "UNVERIFIED HYPOTHESIS" note above.
VOLTAGE_HEADER = bytes.fromhex("8818070C")
TEMP_HEADER = bytes.fromhex("8818060C")
MINMAX_HEADER = bytes.fromhex("881809")

STRING_BYTE_BASE = 0x10  # string N -> byte value 0x10 + N
STRING_BYTE_MIN = STRING_BYTE_BASE + 1
STRING_BYTE_MAX = STRING_BYTE_BASE + NUM_STRINGS

# Manual-debugging switch: prints every raw voltage/temperature frame (and
# every raw byte read off the socket) to stdout as it arrives, so you can
# eyeball byte 4 (the hypothesized string-number byte) and byte 5 (module
# number) yourself. OFF by default in production so the high-volume raw
# dump cannot starve the insert loop; enable for debugging with:
#   BMS_DEBUG_RAW_FRAMES=1 python3 ioeAllData.py
DEBUG_RAW_FRAMES = os.getenv("BMS_DEBUG_RAW_FRAMES", "0") == "1"

# Single-owner broker: local Unix socket that multiplexes ALL BMS access.
# New code must use this instead of opening its own TCP to SERVER_IP.
BROKER_SOCK_PATH = os.getenv("BMS_BROKER_SOCK", "/tmp/ioeBmsBroker.sock")
SINGLE_INSTANCE_LOCK = os.getenv("BMS_LOCK_FILE", "/tmp/ioeAllData.lock")
# Fast-reconnect bounds for hostile kicks (another client stole us).
# First retry is immediate; only device-down (refused/timeout) backs off.
RECONNECT_FIRST_DELAY = float(os.getenv("BMS_RECONNECT_FIRST_DELAY", "0.5"))
RECONNECT_MAX_DELAY = float(os.getenv("BMS_RECONNECT_MAX_DELAY", "5.0"))
SOCKET_TIMEOUT = float(os.getenv("BMS_SOCKET_TIMEOUT", "5.0"))

LOG_DIR = "/home/tenet/ems/logs/ioeBattery"
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "ioeBatteryAllStrings.log")
RAW_LOG_FILE = os.path.join(LOG_DIR, "ioeBatteryRawFrames.log")
LOG_RETENTION_DAYS = int(os.getenv("BMS_LOG_RETENTION_DAYS", "30"))

# Main application log: rotates to a new file at midnight, one file per
# calendar date. The active file is always LOG_FILE; each day's file that
# rolls over gets renamed with a date suffix, e.g.:
#   ioeBatteryAllStrings.log            <- today (currently being written)
#   ioeBatteryAllStrings.log.2026-08-24 <- yesterday
#   ioeBatteryAllStrings.log.2026-08-23 <- the day before
# Keeps LOG_RETENTION_DAYS days of history (override with
# BMS_LOG_RETENTION_DAYS), then deletes older files automatically.
_main_file_handler = logging.handlers.TimedRotatingFileHandler(
    LOG_FILE, when="midnight", backupCount=LOG_RETENTION_DAYS, encoding="utf-8"
)
_main_file_handler.suffix = "%Y-%m-%d"
_main_stream_handler = logging.StreamHandler()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[_main_file_handler, _main_stream_handler],
)
logger = logging.getLogger("ioeBatteryAllStrings")

# Raw-frame debug log (see DEBUG_RAW_FRAMES above): same daily-rotation
# scheme, but written to its own file (ioeBatteryRawFrames.log,
# ioeBatteryRawFrames.log.2026-08-24, ...) so the high-volume raw hex
# dumps don't drown out the normal application log, while still printing
# to the console too so `python3 ioeBatteryAllStrings.py` shows it live.
raw_logger = logging.getLogger("ioeBatteryRawFrames")
raw_logger.setLevel(logging.INFO)
raw_logger.propagate = False  # keep raw dumps out of the main log file

_raw_formatter = logging.Formatter("%(asctime)s - %(message)s")

_raw_file_handler = logging.handlers.TimedRotatingFileHandler(
    RAW_LOG_FILE, when="midnight", backupCount=LOG_RETENTION_DAYS, encoding="utf-8"
)
_raw_file_handler.suffix = "%Y-%m-%d"
_raw_file_handler.setFormatter(_raw_formatter)
raw_logger.addHandler(_raw_file_handler)

_raw_stream_handler = logging.StreamHandler()
_raw_stream_handler.setFormatter(_raw_formatter)
raw_logger.addHandler(_raw_stream_handler)


def build_string_configs(num_strings: int) -> dict:
    """Builds per-string prefix/reset-command config from the observed
    pattern: byte4 = 0x10+N in packet prefixes, and in the reset command
    byte3 = 0x20+N, byte4 = 0x10+N."""
    configs = {}
    for n in range(1, num_strings + 1):
        configs[n] = {
            "no": n,
            "prefix_03": f"88 18 03 1{n}",
            "prefix_13": f"88 18 13 1{n}",
            "reset_command": bytes.fromhex(
                f"8518{0x20 + n:02X}{0x10 + n:02X}0C000001FFFFFF0000"
            ),
        }
    return configs


STRINGS = build_string_configs(NUM_STRINGS)


# --------------------------------------------------------------------------
# Socket layer (single shared connection for ALL data: strings, voltage,
# temperature, min/max). This object is the ONLY place that may
# socket.connect() to SERVER_IP:SERVER_PORT. Everything else (resets,
# future commands) goes through .send() on this shared socket, including
# via the local broker.
# --------------------------------------------------------------------------
class BmsSocket:
    """Thread-safe TCP connection to the BMS with fast reconnect.

    Two failure modes get different treatment:
      - KICK (peer closed / reset because another client connected):
        reconnect immediately (RECONNECT_FIRST_DELAY) so the DB gap is
        ~1 frame, not tens of seconds.
      - DEVICE DOWN (refused / timeout / unreachable): exponential backoff
        up to RECONNECT_MAX_DELAY so we don't hot-spin.
    Gap accounting (disconnects / last_gap_sec / total_gap_sec) is exposed
    via .stats() and the broker snapshot.
    """

    def __init__(self, host: str, port: int, timeout: float = SOCKET_TIMEOUT):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock = None
        self._meta_lock = threading.Lock()  # guards _sock replacement only
        self._send_lock = threading.Lock()  # serializes sendall
        self._last_connect_time = 0.0
        self.disconnects = 0
        self.last_gap_sec = 0.0
        self.total_gap_sec = 0.0
        self._connect()
        self._last_connect_time = time.monotonic()

    def _make_sock(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except Exception:
            pass
        return sock

    def _connect(self):
        sock = self._make_sock()
        sock.connect((self.host, self.port))
        with self._meta_lock:
            self._sock = sock
        logger.info(f"Connected to BMS at {self.host}:{self.port}")

    def _current_sock(self):
        with self._meta_lock:
            return self._sock

    def _reconnect(self, reason: str = ""):
        gap_start = time.monotonic()
        with self._meta_lock:
            old, self._sock = self._sock, None
        try:
            if old:
                old.close()
        except Exception:
            pass

        delay = RECONNECT_FIRST_DELAY
        while True:
            try:
                self._connect()
                break
            except (ConnectionRefusedError, socket.timeout, TimeoutError, OSError) as ex:
                # Device down / unreachable: back off, don't hot-spin.
                logger.error(f"BMS reconnect failed ({reason or ex}); retrying in {delay:.1f}s")
                time.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_DELAY)
            except Exception as ex:
                logger.error(f"BMS reconnect failed ({reason or ex}); retrying in {delay:.1f}s")
                time.sleep(delay)
                delay = min(delay * 2, RECONNECT_MAX_DELAY)

        gap = time.monotonic() - gap_start
        self.disconnects += 1
        self.last_gap_sec = gap
        self.total_gap_sec += gap
        self._last_connect_time = time.monotonic()
        logger.warning(
            f"BMS reconnected after {gap:.2f}s gap "
            f"(reason: {reason or 'unknown'}; disconnects={self.disconnects}, "
            f"total_gap={self.total_gap_sec:.1f}s). "
            f"Frames sent by the device during the gap are lost."
        )

    def stats(self) -> dict:
        return {
            "host": self.host,
            "port": self.port,
            "connected": self._current_sock() is not None,
            "disconnects": self.disconnects,
            "last_gap_sec": round(self.last_gap_sec, 2),
            "total_gap_sec": round(self.total_gap_sec, 1),
        }

    def recv(self, bufsize: int = 10240) -> bytes:
        # Grab the ref without holding any lock across the blocking call,
        # so send() from the reader/broker threads never stalls behind recv.
        sock = self._current_sock()
        if sock is None:
            self._reconnect("socket missing on recv")
            return b""
        try:
            data = sock.recv(bufsize)
            if not data:
                raise ConnectionError("Socket closed by peer (another client likely connected)")
            return data
        except (ConnectionError, ConnectionResetError, BrokenPipeError) as ex:
            # Hostile kick: reconnect immediately, keep delay minimal.
            logger.error(f"recv kick: {ex}; reconnecting fast")
            self._reconnect(str(ex))
            return b""
        except socket.timeout:
            # No bytes within timeout: device may be quiet OR the peer went
            # away silently. Probe liveness without blocking the loop.
            return b""
        except Exception as ex:
            logger.error(f"recv error: {ex}; reconnecting")
            self._reconnect(str(ex))
            return b""

    def send(self, data: bytes):
        with self._send_lock:
            sock = self._current_sock()
            if sock is None:
                self._reconnect("socket missing on send")
                sock = self._current_sock()
                if sock is None:
                    raise ConnectionError("BMS socket not connected")
            try:
                sock.sendall(data)
            except Exception as ex:
                logger.error(f"send error: {ex}; reconnecting once and retrying")
                self._reconnect(str(ex))
                sock = self._current_sock()
                if sock is None:
                    raise ConnectionError(f"BMS resend unavailable: {ex}")
                sock.sendall(data)

    def close(self):
        with self._meta_lock:
            try:
                if self._sock:
                    self._sock.close()
            except Exception:
                pass
            self._sock = None


# --------------------------------------------------------------------------
# Parsing: battery strings (fc 03/13 pairs)
# --------------------------------------------------------------------------
class BatteryParser:
    """Parses a pair of raw packets (function codes 03 and 13) into a dict
    for one specific battery string."""

    @staticmethod
    def round_to_15s(rectime: str) -> str:
        try:
            sec = int(rectime[17:])
            bucket = (sec // 15) * 15
            return f"{rectime[0:17]}{bucket:02d}"
        except Exception as ex:
            logger.error(f"rectime rounding error: {ex}")
            return rectime

    @staticmethod
    def parse(packets, rectime: str, bms_socket: "BmsSocket", string_no: int, reset_command: bytes):
        """
        packets: list of two token lists (space-split hex bytes) - one for
        function code '03', one for '13' - both belonging to `string_no`.
        Returns a battery status dict, or None if parsing failed / a BMS
        reset was triggered instead.
        """
        clean_03, clean_13 = [], []
        for pkt in packets:
            if len(pkt) > 2 and pkt[2] == "03":
                clean_03 = pkt[5:]
            elif len(pkt) > 2 and pkt[2] == "13":
                clean_13 = pkt[5:]

        if not clean_03:
            logger.warning(f"[String {string_no}] No fc-03 packet in pair; skipping")
            return None

        def hexpair(hi_idx, lo_idx, divisor=1):
            try:
                val = int(clean_03[hi_idx] + clean_03[lo_idx], 16)
                return val / divisor if divisor != 1 else val
            except Exception as ex:
                logger.error(f"[String {string_no}] hexpair({hi_idx},{lo_idx}) error: {ex}")
                return None

        battery_volt = hexpair(1, 0, 10)
        battery_current = hexpair(3, 2, 100)

        try:
            main_cons_sts = clean_03[4][1]
            pre_con_sts = clean_03[4][0]
        except Exception as ex:
            main_cons_sts = pre_con_sts = None
            logger.error(f"[String {string_no}] Contactor status parse error: {ex}")

        try:
            raw_sts = clean_03[5][1]
            status_map = {"2": "IDLE", "5": "FAULT"}
            if raw_sts in status_map:
                battery_sts = status_map[raw_sts]
            elif raw_sts == "3":
                battery_sts = "CHG" if (battery_current or 0) > 3 else "IDLE"
            elif raw_sts == "4":
                battery_sts = "DCHG" if (battery_current or 0) > 3 else "IDLE"
            else:
                battery_sts = None
        except Exception as ex:
            battery_sts = None
            logger.error(f"[String {string_no}] batterySts parse error: {ex}")

        # Safety interlock: main contactor open while current is still
        # flowing -> force a BMS reset for THIS string instead of
        # recording a reading.
        if main_cons_sts == "2" and (
            battery_sts in ("CHG", "DCHG") or (battery_current or 0) >= 4
        ):
            logger.warning(
                f"[String {string_no}] Reset condition met. preConSts={pre_con_sts}, "
                f"mainConsSts={main_cons_sts}, status={battery_sts}, "
                f"current={battery_current}"
            )
            bms_socket.send(reset_command)
            logger.info(f"[String {string_no}] BMS reset command sent.")
            return None

        try:
            pack_soc = int(clean_03[6], 16)
        except Exception as ex:
            pack_soc = None
            logger.error(f"[String {string_no}] packSoc error: {ex}")

        try:
            usable_soc = int(clean_03[7], 16)
        except Exception as ex:
            usable_soc = None
            logger.error(f"[String {string_no}] usableSoc error: {ex}")

        def energy(hi_idx, lo_idx):
            if not clean_13:
                return None
            try:
                return int(clean_13[hi_idx] + clean_13[lo_idx], 16)
            except Exception as ex:
                logger.error(f"[String {string_no}] energy({hi_idx},{lo_idx}) error: {ex}")
                return None

        result = {
            "stringNo": string_no,
            "batteryVolt": battery_volt,
            "batteryCurent": battery_current,
            "mainConsSts": main_cons_sts,
            "preConSts": pre_con_sts,
            "batterySts": battery_sts,
            "packSoc": pack_soc,
            "usableSoc": usable_soc,
            "chargingEnergy": energy(1, 0),
            "dischargingEnergy": energy(3, 2),
            "availableEnergy": energy(5, 4),
            "rectime": BatteryParser.round_to_15s(rectime),
        }
        logger.info(f"[String {string_no}] Parsed battery data: {result}")
        return result


# --------------------------------------------------------------------------
# Parsing: cell voltage (single fixed-length 13-byte frame per
# string+module)
# --------------------------------------------------------------------------
class CellVoltageParser:
    """Parses one 13-byte cell-voltage frame:
        88 18 07 0C SS MM  +  7 bytes cell data
    SS = 0x10 + stringNo   (UNVERIFIED — see module docstring)
    7 bytes = 6 cells x 9 bits + 2 reserved bits, little-endian, 0.01 V/bit.
    """

    @staticmethod
    def raw_to_voltage(raw_value: int) -> float:
        return raw_value * 0.01

    @staticmethod
    def decode(frame: bytes):
        if len(frame) != MODULE_FRAME_LENGTH:
            return None

        string_no = frame[4] - STRING_BYTE_BASE
        module_no = frame[5]
        cell_data = frame[6:13]

        value = int.from_bytes(cell_data, byteorder="little")

        cells = []
        for i in range(6):
            shift = i * 9
            cells.append((value >> shift) & 0x1FF)
        reserved = (value >> 54) & 0x03

        voltages = [CellVoltageParser.raw_to_voltage(c) for c in cells]

        return {
            "stringNo": string_no,
            "moduleNo": module_no,
            "cellVoltages": voltages,
            "reserved": reserved,
            "rectime": BatteryParser.round_to_15s(str(datetime.now())[:-7]),
        }


# --------------------------------------------------------------------------
# Parsing: cell temperature (single fixed-length 13-byte frame per
# string+module)
# --------------------------------------------------------------------------
class CellTempParser:
    """Parses one 13-byte cell-temperature frame:
        88 18 06 0C SS MM  +  7 bytes temperature data
    SS = 0x10 + stringNo   (UNVERIFIED — see module docstring)
    7 bytes = 7 thermistor readings, 1 byte each, direct value.

    IMPORTANT: no scale/offset is documented for temperature (unlike the
    0.01 V/bit for voltage). This currently assumes 1 raw count = 1 degC
    with no offset - confirm against real captured frames and adjust
    raw_to_temperature if your hardware uses an offset (e.g. raw - 40).
    """

    @staticmethod
    def raw_to_temperature(raw_value: int) -> float:
        return float(raw_value)

    @staticmethod
    def decode(frame: bytes):
        if len(frame) != MODULE_FRAME_LENGTH:
            return None

        string_no = frame[4] - STRING_BYTE_BASE
        module_no = frame[5]
        temp_data = frame[6:13]

        raw_temps = list(temp_data)
        temps = [CellTempParser.raw_to_temperature(t) for t in raw_temps]

        return {
            "stringNo": string_no,
            "moduleNo": module_no,
            "temperatures": temps,
            "activeCount": NUM_ACTIVE_THERMISTORS,
            "rectime": BatteryParser.round_to_15s(str(datetime.now())[:-7]),
        }


# --------------------------------------------------------------------------
# Parsing: cell min/max (single fixed-length 13-byte frame per string)
# --------------------------------------------------------------------------
class MinMaxParser:
    """Parses one 13-byte cell min/max frame:
        88 18 09 1N ...
    Byte offsets (0-indexed), reverse-engineered from the original
    hex-string-slicing logic (each byte = 3 chars "XX " in that version):
        byte3  (low nibble) = string number N
        byte5, byte6        = maxVolt   (value = byte6*256 + byte5)
        byte7, byte8        = minVolt   (value = byte8*256 + byte7)
        byte9                = maxTemp
        byte10               = minTemp
        byte11               = maxCellNo
        byte12               = minCellNo
    """

    @staticmethod
    def decode(frame: bytes):
        if len(frame) != MODULE_FRAME_LENGTH:
            return None

        string_no = frame[3] & 0x0F

        max_volt = (frame[6] << 8) | frame[5]
        min_volt = (frame[8] << 8) | frame[7]
        max_temp = frame[9]
        min_temp = frame[10]
        max_cell_no = frame[11]
        min_cell_no = frame[12]

        return {
            "stringNo": string_no,
            "maxVolt": max_volt,
            "minVolt": min_volt,
            "maxTemp": max_temp,
            "minTemp": min_temp,
            "maxCellNo": max_cell_no,
            "minCellNo": min_cell_no,
            "rectime": str(datetime.now())[0:19],
        }


# --------------------------------------------------------------------------
# Shared "latest reading per key" slot between reader thread and main.
# Reused for battery strings and min/max strings.
# --------------------------------------------------------------------------
class LatestReadings:
    def __init__(self, keys):
        self._lock = threading.Lock()
        self._data = {k: None for k in keys}

    def set(self, key, data: dict):
        with self._lock:
            self._data[key] = data

    def peek_all(self) -> dict:
        with self._lock:
            return dict(self._data)

    def get_and_clear_all(self) -> dict:
        with self._lock:
            snapshot = self._data
            self._data = {k: None for k in snapshot}
            return snapshot


class QueuedReadings:
    """Like LatestReadings, but ACCUMULATES every reading per key instead
    of overwriting a single slot. Used here with keys = (stringNo,
    moduleNo) tuples, since module numbers restart at 1 for each string.

    LatestReadings is fine for data that arrives faster than the insert
    cadence (battery strings, min/max) - overwriting is a deliberate
    "only the newest matters" choice there. Cell voltage/temperature
    frames are sent much less frequently, so overwrite-and-clear can:
      - clear a reading on one tick before it's ever inserted, if the
        next frame for that (string, module) doesn't arrive before the
        following tick starts, or
      - silently drop an earlier reading if two frames for the same
        (string, module) land within one insert interval.
    QueuedReadings avoids both: every decoded frame is kept until the
    next drain, and the drain returns (and clears) the FULL list of
    whatever arrived since the last drain, however many that is
    (including zero).
    """

    def __init__(self, keys):
        self._lock = threading.Lock()
        self._data = {k: [] for k in keys}

    def add(self, key, data: dict):
        with self._lock:
            if key not in self._data:
                # Unexpected (string, module) combo - track it anyway
                # rather than silently dropping the reading.
                self._data[key] = []
            self._data[key].append(data)

    def peek_counts(self) -> dict:
        with self._lock:
            return {str(k): len(v) for k, v in self._data.items() if v}

    def get_and_clear_all(self) -> dict:
        with self._lock:
            snapshot = self._data
            self._data = {k: [] for k in snapshot}
            return snapshot


def identify_packet(hex_string: str):
    """Returns (string_no, function_code) for a recognized BATTERY STRING
    packet prefix, or (None, None) if it doesn't match any configured
    string. (Voltage/temperature/min-max frames are handled separately,
    before this function is ever called - see extract_module_frames.)"""
    for n, cfg in STRINGS.items():
        if hex_string.startswith(cfg["prefix_03"]):
            return n, "03"
        if hex_string.startswith(cfg["prefix_13"]):
            return n, "13"
    return None, None


def _hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def _debug_print_frame(kind: str, frame: bytes, accepted: bool):
    """Manual-debugging helper: prints a voltage/temperature frame's raw
    bytes plus a byte-by-byte breakdown of the fields that matter for
    verifying the string-number hypothesis. No-op unless
    BMS_DEBUG_RAW_FRAMES=1. Safe to call with a short/incomplete frame
    (e.g. still waiting on more bytes) - prints whatever is available.
    """
    if not DEBUG_RAW_FRAMES:
        return

    byte4 = frame[4] if len(frame) > 4 else None
    byte5 = frame[5] if len(frame) > 5 else None
    cell_data = frame[6:13] if len(frame) >= 13 else frame[6:]

    inferred_string = (byte4 - STRING_BYTE_BASE) if byte4 is not None else None
    tag = "ACCEPTED" if accepted else "REJECTED (byte4 outside configured string range)"

    byte4_str = f"0x{byte4:02X}" if byte4 is not None else "??"
    byte5_str = f"0x{byte5:02X} -> module {byte5}" if byte5 is not None else "??"

    raw_logger.info(
        f"[RAW {kind} {tag}] full={_hex(frame)} | "
        f"byte4={byte4_str} -> inferred stringNo={inferred_string} | "
        f"byte5={byte5_str} | cellData={_hex(cell_data)}"
    )


def extract_module_frames(buffer: bytes):
    """
    Pulls out complete, fixed-length 13-byte cell-voltage,
    cell-temperature, and cell-min/max frames from `buffer`, in order.
    Returns (voltage_frames, temp_frames, minmax_frames, remainder) where
    remainder is the unprocessed tail: an incomplete trailing frame (<13
    bytes) or bytes that are not module frames (e.g. string fc-03/fc-13
    traffic for extract_all_frames to handle). Complete non-module bytes
    before a valid frame are skipped (1-byte resync) and counted, never
    silently dropping a partial trailing frame.

    NOTE: field captures show EVERY frame on this wire is 13 bytes, so an
    incomplete tail must be kept for the next recv(), not discarded — this
    is what used to lose data across a kick/reconnect boundary.
    """
    voltage_frames = []
    temp_frames = []
    minmax_frames = []

    i = 0
    n = len(buffer)
    skipped = 0

    while i < n:
        if buffer[i:i + 4] == VOLTAGE_HEADER:
            if i + 5 > n:
                break  # need the string-no byte to validate
            if STRING_BYTE_MIN <= buffer[i + 4] <= STRING_BYTE_MAX:
                if i + MODULE_FRAME_LENGTH > n:
                    break  # incomplete tail; wait for more data
                frame = buffer[i:i + MODULE_FRAME_LENGTH]
                _debug_print_frame("voltage", frame, accepted=True)
                voltage_frames.append(frame)
                i += MODULE_FRAME_LENGTH
                continue
            elif DEBUG_RAW_FRAMES:
                _debug_print_frame("voltage", buffer[i:min(i + MODULE_FRAME_LENGTH, n)], accepted=False)
                i += 1
                skipped += 1
                continue
            i += 1
            skipped += 1
            continue

        if buffer[i:i + 4] == TEMP_HEADER:
            if i + 5 > n:
                break
            if STRING_BYTE_MIN <= buffer[i + 4] <= STRING_BYTE_MAX:
                if i + MODULE_FRAME_LENGTH > n:
                    break
                frame = buffer[i:i + MODULE_FRAME_LENGTH]
                _debug_print_frame("temperature", frame, accepted=True)
                temp_frames.append(frame)
                i += MODULE_FRAME_LENGTH
                continue
            elif DEBUG_RAW_FRAMES:
                _debug_print_frame("temperature", buffer[i:min(i + MODULE_FRAME_LENGTH, n)], accepted=False)
                i += 1
                skipped += 1
                continue
            i += 1
            skipped += 1
            continue

        if buffer[i:i + 3] == MINMAX_HEADER:
            if i + 4 > n:
                break  # need one more byte to check the string-no nibble
            if (buffer[i + 3] & 0xF0) == 0x10:
                if i + MODULE_FRAME_LENGTH > n:
                    break
                minmax_frames.append(buffer[i:i + MODULE_FRAME_LENGTH])
                i += MODULE_FRAME_LENGTH
                continue
            i += 1
            skipped += 1
            continue

        # Not a module header here: could be string traffic or a resync
        # byte. If the tail starting here looks like a string frame header
        # but is incomplete, stop and keep it for the next recv().
        if (buffer[i:i + 2] == bytes.fromhex("8818") and i + 3 <= n
                and buffer[i + 2] in (0x03, 0x13, 0x09, 0x07, 0x06)):
            if i + MODULE_FRAME_LENGTH > n:
                break
            # Complete non-module frame: leave it for the string path by
            # advancing past nothing here — hand the whole remainder over.
            # To avoid an infinite loop, stop scanning and return; the
            # caller frames string packets out of the remainder.
            break
        i += 1
        skipped += 1

    remainder = buffer[i:]
    if skipped:
        logger.debug(f"extract_module_frames resync-skipped {skipped} byte(s)")
    return voltage_frames, temp_frames, minmax_frames, remainder


def extract_all_frames(buffer: bytes):
    """Frame the raw stream into individual 13-byte BMS frames.

    Field captures prove every packet (fc-03, fc-13, voltage, temp,
    min/max) is exactly 13 bytes and several routinely arrive coalesced
    in one recv(). The old code treated the whole recv leftover as ONE
    string packet, so coalesced string frames were mis-parsed and the
    trailing partial frame was discarded — data loss even with no other
    client. This scans header-first and returns (frames, remainder) where
    remainder is only an incomplete tail (<13 bytes) kept for next recv.
    """
    frames = []
    i = 0
    n = len(buffer)
    while i + MODULE_FRAME_LENGTH <= n:
        chunk = buffer[i:i + MODULE_FRAME_LENGTH]
        if len(chunk) < 4 or chunk[0:2] != bytes.fromhex("8818"):
            i += 1  # resync one byte; stray bytes are not frames
            continue
        fc = chunk[2]
        if fc == 0x03 and (chunk[3] & 0xF0) == 0x10:
            frames.append(("str03", chunk))
            i += MODULE_FRAME_LENGTH
        elif fc == 0x13 and (chunk[3] & 0xF0) == 0x10:
            frames.append(("str13", chunk))
            i += MODULE_FRAME_LENGTH
        elif fc == 0x07 and chunk[0:4] == VOLTAGE_HEADER \
                and STRING_BYTE_MIN <= chunk[4] <= STRING_BYTE_MAX:
            frames.append(("volt", chunk))
            i += MODULE_FRAME_LENGTH
        elif fc == 0x06 and chunk[0:4] == TEMP_HEADER \
                and STRING_BYTE_MIN <= chunk[4] <= STRING_BYTE_MAX:
            frames.append(("temp", chunk))
            i += MODULE_FRAME_LENGTH
        elif fc == 0x09 and (chunk[3] & 0xF0) == 0x10:
            frames.append(("minmax", chunk))
            i += MODULE_FRAME_LENGTH
        else:
            i += 1  # unknown 13-byte window; resync
    return frames, buffer[i:]


def reader_loop(
    bms_socket: BmsSocket,
    latest_strings: LatestReadings,
    latest_voltages: QueuedReadings,
    latest_temps: QueuedReadings,
    latest_minmax: LatestReadings,
    stop_event: threading.Event,
):
    """Continuously reads packets for ALL strings + ALL modules on the
    shared connection and keeps the readings holders up to date. Runs
    independently of the insert cadence. Owns the persistent byte buffer
    across recv() calls AND across reconnects, so a kick never discards a
    partial trailing frame."""
    # Each string accumulates its own pending fc-03 / fc-13 pair.
    pending = {n: [] for n in STRINGS}

    # Persistent byte buffer for the 13-byte framed stream. NEVER cleared
    # on unrecognized bytes or on reconnect — only consumed 13 bytes at a
    # time by extract_all_frames; the incomplete tail is kept.
    stream_buffer = b""

    while not stop_event.is_set():
        raw = bms_socket.recv()
        if not raw:
            continue

        if DEBUG_RAW_FRAMES:
            # Unconditional dump of EVERY byte that comes off the wire,
            # before any header matching. This does not depend on the
            # 8818070C/8818060C header guess being right - if that guess
            # is wrong, the per-frame prints below never fire, but this
            # will still show you the real bytes so you can find the
            # actual header/pattern yourself.
            raw_logger.info(f"[RAW SOCKET RECV {len(raw)} bytes] {_hex(raw)}")

        stream_buffer += raw

        # Hard cap: a corrupt stream must not grow the buffer unbounded
        # across a long kick. 256KB keeps days of tail; beyond that resync.
        if len(stream_buffer) > 256 * 1024:
            logger.error(
                f"stream_buffer {len(stream_buffer)} bytes without a valid "
                f"frame; resyncing (dropping oldest)"
            )
            stream_buffer = stream_buffer[-1024:]

        frames, stream_buffer = extract_all_frames(stream_buffer)

        for kind, frame in frames:
            if kind == "volt":
                parsed = CellVoltageParser.decode(frame)
                if parsed:
                    logger.info(
                        f"[String {parsed['stringNo']}][Module {parsed['moduleNo']}] "
                        f"Parsed cell voltage: {parsed}"
                    )
                    latest_voltages.add((parsed["stringNo"], parsed["moduleNo"]), parsed)
            elif kind == "temp":
                parsed = CellTempParser.decode(frame)
                if parsed:
                    logger.info(
                        f"[String {parsed['stringNo']}][Module {parsed['moduleNo']}] "
                        f"Parsed cell temperature: {parsed}"
                    )
                    latest_temps.add((parsed["stringNo"], parsed["moduleNo"]), parsed)
            elif kind == "minmax":
                parsed = MinMaxParser.decode(frame)
                if parsed:
                    logger.info(f"[String {parsed['stringNo']}] Parsed cell min/max: {parsed}")
                    latest_minmax.set(parsed["stringNo"], parsed)
            elif kind in ("str03", "str13"):
                hex_string = _hex(frame)
                string_no = frame[3] & 0x0F
                if string_no not in STRINGS:
                    logger.debug(f"Ignoring out-of-range string frame: {hex_string}")
                    continue
                fc = "03" if kind == "str03" else "13"
                buf = pending[string_no]
                prefix = STRINGS[string_no]["prefix_03"] if fc == "03" else STRINGS[string_no]["prefix_13"]
                if not any(p.startswith(prefix) for p in buf):
                    buf.append(hex_string)

                if len(buf) == 2:
                    packets = [p.split() for p in buf]
                    rectime = str(datetime.now())[:-7]
                    parsed = BatteryParser.parse(
                        packets, rectime, bms_socket, string_no, STRINGS[string_no]["reset_command"]
                    )
                    buf.clear()
                    if parsed:
                        latest_strings.set(string_no, parsed)


# --------------------------------------------------------------------------
# Database layer
# --------------------------------------------------------------------------
class Database:
    INSERT_SQL_STRING = """INSERT INTO ioeBatteryData
        (strings, batteryVoltage, batteryCurrent, mainContactorStatus,
         prechargeContactorStatus, batteryStatus, packSOC, packUsableSOC,
         chargingEnergy, dischargingEnergy, availableEnergy, recordTimestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""

    # NOTE: these two tables/columns are assumed based on the pattern of
    # ioeBatteryData above, extended with a stringNo column now that
    # voltage/temperature frames are believed to carry a string number.
    # Confirm the actual table/column names in your schema (create them
    # first, or ALTER TABLE to add stringNo, if they don't match yet) —
    # see the accompanying schema file. INSERT IGNORE is used so a
    # reconnect-driven duplicate frame doesn't crash the insert loop
    # (requires the UNIQUE KEY from that schema).
    INSERT_SQL_VOLTAGE = """INSERT IGNORE INTO ioeCellVoltageData
        (stringNo, moduleNo, cell1, cell2, cell3, cell4, cell5, cell6,
         recordTimestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"""

    INSERT_SQL_TEMP = """INSERT IGNORE INTO ioeCellTemperatureData
        (stringNo, moduleNo, temp1, temp2, temp3, temp4, temp5, temp6, temp7,
         recordTimestamp)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""

    # Matches the original standalone script's table/columns exactly.
    INSERT_SQL_MINMAX = """INSERT INTO EMS.ioecellMinMax
        (maxVolatge,minVoltage,maxTemperature,minTemperature,maxCellNo,
         minCellNo,stringNo,polledTime)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s)"""

    def __init__(self, config: dict):
        self.config = config
        self.conn = None
        self._connect()

    def _connect(self):
        self.conn = mysql.connector.connect(**self.config)
        logger.info("Connected to EMS database")

    def _ensure_connected(self):
        if not self.conn.is_connected():
            self._connect()

    def _execute(self, sql: str, values: tuple, label: str):
        try:
            self._ensure_connected()
            cur = self.conn.cursor()
            cur.execute(sql, values)
            self.conn.commit()
            cur.close()
            logger.info(f"{label} inserted into database")
        except mysql.connector.Error as ex:
            logger.error(f"{label} Database insert error: {ex}; reconnecting")
            try:
                self.conn.close()
            except Exception:
                pass
            try:
                self._connect()
            except Exception as ex2:
                logger.error(f"Database reconnect failed: {ex2}")

    def insert_string(self, d: dict):
        values = (
            d["stringNo"], d["batteryVolt"], d["batteryCurent"], d["mainConsSts"],
            d["preConSts"], d["batterySts"], d["packSoc"], d["usableSoc"],
            d["chargingEnergy"], d["dischargingEnergy"], d["availableEnergy"],
            d["rectime"],
        )
        self._execute(self.INSERT_SQL_STRING, values, f"[String {d['stringNo']}]")

    def insert_voltage(self, d: dict):
        cells = d["cellVoltages"]
        values = (d["stringNo"], d["moduleNo"], *cells, d["rectime"])
        self._execute(
            self.INSERT_SQL_VOLTAGE, values,
            f"[String {d['stringNo']}][Module {d['moduleNo']}] Voltage",
        )

    def insert_temperature(self, d: dict):
        temps = d["temperatures"]
        values = (d["stringNo"], d["moduleNo"], *temps, d["rectime"])
        self._execute(
            self.INSERT_SQL_TEMP, values,
            f"[String {d['stringNo']}][Module {d['moduleNo']}] Temperature",
        )

    def insert_min_max(self, d: dict):
        values = (
            float(d["maxVolt"]), float(d["minVolt"]),
            float(d["maxTemp"]), float(d["minTemp"]),
            int(d["maxCellNo"]), int(d["minCellNo"]),
            int(d["stringNo"]), d["rectime"],
        )
        self._execute(self.INSERT_SQL_MINMAX, values, f"[String {d['stringNo']}] Cell min/max")

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Single-owner broker: the ONLY sanctioned way for any other local code to
# touch the BMS. Unix-socket JSON-lines API:
#   {"cmd": "ping"}                        -> {"ok": true, ...}
#   {"cmd": "snapshot"}                    -> latest readings + sock stats
#   {"cmd": "send", "hex": "<hex>", ...}   -> transmit on shared socket
# New scripts must NEVER socket.connect((SERVER_IP, SERVER_PORT)).
# --------------------------------------------------------------------------
def acquire_single_instance() -> object:
    """Exit unless we are the only logger. Prevents a second copy from
    stealing the BMS connection off the first (which is exactly the
    'other connection causes DB gaps' failure)."""
    try:
        import fcntl
    except ImportError:
        logger.warning("fcntl unavailable; single-instance guard disabled")
        return None
    fd = os.open(SINGLE_INSTANCE_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        print(
            f"Another ioeAllData.py already holds {SINGLE_INSTANCE_LOCK}; "
            f"exiting so it keeps the single BMS connection.",
            file=sys.stderr,
        )
        sys.exit(1)
    return fd


def _broker_handle_conn(conn: socket.socket, bms_socket: BmsSocket,
                         holders: dict):
    try:
        buf = b""
        while True:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line.decode("utf-8"))
                except Exception as ex:
                    conn.sendall(json.dumps({"ok": False, "error": f"bad JSON: {ex}"}).encode() + b"\n")
                    continue
                cmd = str(req.get("cmd", "")).lower()
                if cmd == "ping":
                    conn.sendall(json.dumps({"ok": True, "stats": bms_socket.stats()}).encode() + b"\n")
                elif cmd == "snapshot":
                    latest_strings, latest_voltages, latest_temps, latest_minmax = (
                        holders["strings"], holders["voltages"], holders["temps"], holders["minmax"])
                    conn.sendall(json.dumps({
                        "ok": True,
                        "stats": bms_socket.stats(),
                        "strings": {str(k): v for k, v in latest_strings.peek_all().items()},
                        "voltage_pending": latest_voltages.peek_counts(),
                        "temp_pending": latest_temps.peek_counts(),
                        "minmax": {str(k): v for k, v in latest_minmax.peek_all().items()},
                    }, default=str).encode() + b"\n")
                elif cmd == "send":
                    hexs = str(req.get("hex", "")).replace(" ", "")
                    label = str(req.get("label", "broker"))
                    try:
                        payload = bytes.fromhex(hexs)
                    except Exception as ex:
                        conn.sendall(json.dumps({"ok": False, "error": f"bad hex: {ex}"}).encode() + b"\n")
                        continue
                    try:
                        bms_socket.send(payload)
                        logger.info(f"[broker:{label}] sent {payload.hex().upper()}")
                        conn.sendall(json.dumps({"ok": True, "sent": payload.hex().upper()}).encode() + b"\n")
                    except Exception as ex:
                        logger.error(f"[broker:{label}] send failed: {ex}")
                        conn.sendall(json.dumps({"ok": False, "error": str(ex)}).encode() + b"\n")
                else:
                    conn.sendall(json.dumps({"ok": False, "error": f"unknown cmd: {cmd}"}).encode() + b"\n")
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def start_broker(bms_socket: BmsSocket, holders: dict, stop_event: threading.Event):
    """Serve the local broker socket in a daemon thread. Removing a stale
    socket file from a previous crash is normal."""
    try:
        if os.path.exists(BROKER_SOCK_PATH):
            os.unlink(BROKER_SOCK_PATH)
    except Exception:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(BROKER_SOCK_PATH)
    except Exception as ex:
        logger.error(f"broker bind {BROKER_SOCK_PATH} failed: {ex}; broker disabled")
        return None
    try:
        os.chmod(BROKER_SOCK_PATH, 0o777)
    except Exception:
        pass
    srv.listen(8)
    srv.settimeout(1.0)

    def _loop():
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(
                target=_broker_handle_conn, args=(conn, bms_socket, holders), daemon=True)
            t.start()
        try:
            srv.close()
        except Exception:
            pass

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    logger.info(f"BMS broker listening on {BROKER_SOCK_PATH} (use --send/--snapshot, never dial BMS directly)")
    return srv


def broker_request(payload: dict, timeout: float = 10.0) -> dict:
    """Client helper for any future local script: talks to the broker, NOT
    to the BMS. Example:
        broker_request({"cmd": "send", "hex": "851821110C0001FFFFFFFF0000", "label": "mainON s1"})
    """
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(BROKER_SOCK_PATH)
    try:
        s.sendall((json.dumps(payload) + "\n").encode())
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        line = buf.split(b"\n", 1)[0].decode("utf-8", "replace")
        return json.loads(line) if line.strip() else {"ok": False, "error": "empty reply"}
    finally:
        try:
            s.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Main: drift-corrected 15-second insert cadence, one insert per string
# and one insert per (string, module) pair (voltage + temperature). Cell
# min/max is additionally gated per-string to at most once every
# MINMAX_INSERT_INTERVAL_SEC seconds.
# --------------------------------------------------------------------------
def main():
    acquire_single_instance()
    bms_socket = BmsSocket(SERVER_IP, SERVER_PORT)
    db = Database(DB_CONFIG)

    latest_strings = LatestReadings(STRINGS.keys())
    module_keys = [(s, m) for s in STRINGS for m in range(1, NUM_MODULES + 1)]
    latest_voltages = QueuedReadings(module_keys)
    latest_temps = QueuedReadings(module_keys)
    latest_minmax = LatestReadings(STRINGS.keys())

    last_minmax_insert = {n: 0.0 for n in STRINGS}

    stop_event = threading.Event()
    holders = {"strings": latest_strings, "voltages": latest_voltages,
               "temps": latest_temps, "minmax": latest_minmax}
    _broker_srv = start_broker(bms_socket, holders, stop_event)

    reader_thread = threading.Thread(
        target=reader_loop,
        args=(bms_socket, latest_strings, latest_voltages, latest_temps, latest_minmax, stop_event),
        daemon=True,
    )
    reader_thread.start()

    logger.info(
        f"Starting insert loop every {INSERT_INTERVAL_SEC}s for "
        f"strings {sorted(STRINGS)} and modules 1..{NUM_MODULES} per string "
        f"(cell min/max throttled to {MINMAX_INSERT_INTERVAL_SEC}s per string)"
    )
    next_tick = time.monotonic()

    try:
        while True:
            next_tick += INSERT_INTERVAL_SEC

            string_snapshot = latest_strings.get_and_clear_all()
            for string_no in sorted(string_snapshot):
                data = string_snapshot[string_no]
                if data:
                    db.insert_string(data)
                else:
                    # Explicit gap marker: either the device sent nothing this
                    # tick or a kick/reconnect stole the stream. Check
                    # bms_socket.stats() disconnects/total_gap_sec to tell
                    # which — do NOT backfill, the wire frames are gone.
                    logger.warning(
                        f"[String {string_no}] No new battery data this interval; skipping insert "
                        f"(bms_disconnects={bms_socket.disconnects}, total_gap={bms_socket.total_gap_sec:.1f}s)"
                    )

            # Voltage/temp use QueuedReadings: drain and insert EVERY
            # reading that arrived since the last tick (could be zero,
            # one, or several per string+module), so nothing is lost
            # regardless of how infrequently or irregularly these frames
            # show up.
            voltage_snapshot = latest_voltages.get_and_clear_all()
            for key in sorted(voltage_snapshot):
                readings = voltage_snapshot[key]
                if readings:
                    for data in readings:
                        db.insert_voltage(data)
                else:
                    logger.debug(f"[String {key[0]}][Module {key[1]}] No new cell voltage data this interval")

            temp_snapshot = latest_temps.get_and_clear_all()
            for key in sorted(temp_snapshot):
                readings = temp_snapshot[key]
                if readings:
                    for data in readings:
                        db.insert_temperature(data)
                else:
                    logger.debug(f"[String {key[0]}][Module {key[1]}] No new cell temperature data this interval")

            minmax_snapshot = latest_minmax.get_and_clear_all()
            now = time.time()
            for string_no in sorted(minmax_snapshot):
                data = minmax_snapshot[string_no]
                if data and now - last_minmax_insert[string_no] >= MINMAX_INSERT_INTERVAL_SEC:
                    db.insert_min_max(data)
                    last_minmax_insert[string_no] = now

            sleep_time = next_tick - time.monotonic()
            if sleep_time > 0:
                time.sleep(sleep_time)
            else:
                logger.warning(f"Insert loop running {-sleep_time:.2f}s behind; resyncing")
                next_tick = time.monotonic()
    except KeyboardInterrupt:
        logger.info("Shutdown requested")
    finally:
        stop_event.set()
        try:
            if _broker_srv is not None:
                _broker_srv.close()
        except Exception:
            pass
        try:
            if os.path.exists(BROKER_SOCK_PATH):
                os.unlink(BROKER_SOCK_PATH)
        except Exception:
            pass
        db.close()
        bms_socket.close()


def _cli():
    import argparse
    ap = argparse.ArgumentParser(description="IOE BMS single-owner logger + broker client")
    ap.add_argument("--send", metavar="HEX", help="send hex frame via broker (never dials BMS directly)")
    ap.add_argument("--label", default="cli", help="label for --send")
    ap.add_argument("--snapshot", action="store_true", help="dump broker snapshot (live readings + gap stats)")
    ap.add_argument("--ping", action="store_true", help="broker ping")
    args = ap.parse_args()
    if args.send:
        print(json.dumps(broker_request({"cmd": "send", "hex": args.send, "label": args.label}), indent=2))
        return
    if args.snapshot:
        print(json.dumps(broker_request({"cmd": "snapshot"}), indent=2, default=str))
        return
    if args.ping:
        print(json.dumps(broker_request({"cmd": "ping"}), indent=2))
        return
    main()


if __name__ == "__main__":
    _cli()