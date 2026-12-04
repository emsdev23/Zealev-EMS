"""Read-only helpers that feed the dashboard API endpoints.

All connection details come from ``config/settings.json`` via config_loader.
Every function returns plain JSON-serialisable Python structures.
"""

import os
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from config_loader import load_config

import mysql.connector

_LATEST_STRINGS = (1, 2, 3, 4, 5)
STALE_AFTER_SECONDS = 15 * 60


def _connect(section):
    cfg = load_config().get(section, {})
    return mysql.connector.connect(
        host=cfg.get("host"),
        user=cfg.get("user"),
        password=cfg.get("password"),
        database=cfg.get("database"),
        port=cfg.get("port"),
        connection_timeout=5,
    )


def _clean(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return str(value)
    return value


def _clean_row(row):
    return {key: _clean(value) for key, value in row.items()}


def _battery_aggregate(cursor):
    cursor.execute(
        """
        SELECT
            CASE
                WHEN SUM(batteryStatus = 'DCHG') > 0 THEN 'Inverter'
                WHEN SUM(batteryStatus = 'CHG')  > 0 THEN 'Rectifier'
                ELSE 'Idle'
            END AS systemMode,
            CASE
                WHEN SUM(mainContactorStatus = 'ON') > 0 THEN 'ON'
                ELSE 'OFF'
            END AS mainContactorStatus,
            SUM(batteryCurrent) AS totalBatteryCurrent,
            AVG(batteryVoltage) AS avgBatteryVoltage
        FROM (
            SELECT t.batteryCurrent,
                   t.batteryStatus,
                   t.mainContactorStatus,
                   t.batteryVoltage
            FROM ioeBatteryData t
            JOIN (
                SELECT strings, MAX(recordId) AS max_id
                FROM ioeBatteryData
                WHERE recordTimestamp >= CURDATE()
                  AND strings IN (1, 2, 3, 4, 5)
                GROUP BY strings
            ) latest
            ON t.recordId = latest.max_id
        ) latest_data
        """
    )
    row = cursor.fetchone() or {}
    if row.get("totalBatteryCurrent") is not None:
        row["totalBatteryCurrent"] = round(float(row["totalBatteryCurrent"]), 2)
    if row.get("avgBatteryVoltage") is not None:
        row["avgBatteryVoltage"] = round(float(row["avgBatteryVoltage"]), 2)
    return row


def _dc_voltage_column(cursor):
    """Return the DC-voltage column name actually present in the AFE table."""
    cursor.execute(
        """
        SELECT COLUMN_NAME
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = 'afeconvertor100kw'
          AND COLUMN_NAME IN ('afeconvertordcvoltage', 'ateconvertordcvoltage')
        """
    )
    found = []
    for row in cursor.fetchall():
        if isinstance(row, dict):
            found.append(row.get("COLUMN_NAME"))
        else:
            found.append(row[0])
    if "afeconvertordcvoltage" in found:
        return "afeconvertordcvoltage"
    if found:
        return found[0]
    return "afeconvertordcvoltage"


def battery_live():
    """Latest battery row per string from emsDB, with a 15-minute stale flag."""
    conn = _connect("emsDB")
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT recordId, recordTimestamp, strings, batteryVoltage, batteryCurrent,
                   batteryStatus, prechargeContactorStatus, mainContactorStatus, packSOC
            FROM ioeBatteryData
            WHERE strings IN (1, 2, 3, 4, 5)
            ORDER BY recordId DESC
            LIMIT 100
            """
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    # Get max recordId per string
    max_ids = {}
    for row in rows:
        string = str(row["strings"])
        if string not in max_ids or row["recordId"] > max_ids[string]["recordId"]:
            max_ids[string] = row

    strings = {}
    any_fresh = False
    for string, row in max_ids.items():
        age = (datetime.now() - row["recordTimestamp"]).total_seconds()
        fresh = age <= STALE_AFTER_SECONDS
        any_fresh = any_fresh or fresh
        strings[string] = {
            "string": string,
            "fresh": fresh,
            "stale": not fresh,
            "recordTimestamp": _clean(row["recordTimestamp"]),
            "ageSeconds": int(age),
            "preConSts": row["prechargeContactorStatus"],
            "mainConsSts": row["mainContactorStatus"],
            "batterySts": row["batteryStatus"],
            "batteryVolt": _clean(row["batteryVoltage"]),
            "batteryCurent": _clean(row["batteryCurrent"]),
            "packSOC": _clean(row["packSOC"]),
        }

    return {
        "connected": any_fresh,
        "source": "emsDB",
        "staleAfterSeconds": STALE_AFTER_SECONDS,
        "strings": strings,
    }


def battery_history(limit=50):
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 200))

    conn = _connect("emsDB")
    cursor = conn.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT recordTimestamp,
                   strings,
                   batteryVoltage,
                   batteryCurrent,
                   batteryStatus,
                   packSOC,
                   packUsableSOC,
                   chargingEnergy,
                   dischargingEnergy,
                   availableEnergy,
                   mainContactorStatus,
                   prechargeContactorStatus
            FROM ioeBatteryData
            ORDER BY recordId DESC
            LIMIT %s
            """,
            (limit,),
        )
        return [_clean_row(row) for row in cursor.fetchall()]
    finally:
        cursor.close()
        conn.close()


def convertor_status():
    ems_conn = _connect("emsDB")
    ems_cursor = ems_conn.cursor(dictionary=True)
    try:
        battery_row = _battery_aggregate(ems_cursor)
    finally:
        ems_cursor.close()
        ems_conn.close()

    zealev_conn = _connect("zealevDB")
    zealev_cursor = zealev_conn.cursor(dictionary=True)
    try:
        dc_col = _dc_voltage_column(zealev_cursor)
        zealev_cursor.execute(
            f"""
            SELECT `{dc_col}` / 1000 AS `afeconvertordcvoltage/1000`,
                   afeconvertordccurrent / 1000 AS `afeconvertordccurrent/1000`,
                   afeconvertorvabvoltage / 1000 AS `afeconvertorvabvoltage/1000`,
                   afeconvertorvcavoltage / 1000 AS `afeconvertorvcavoltage/1000`,
                   afeconvertorvbcvoltage / 1000 AS `afeconvertorvbcvoltage/1000`,
                   afeconvertoriacurrent / 1000 AS `afeconvertoriacurrent/1000`,
                   afeconvertoribcurrent / 1000 AS `afeconvertoribcurrent/1000`,
                   afeconvertoriccurrent / 1000 AS `afeconvertoriccurrent/1000`,
                   afeconvertorapparentpower / 1000 AS `afeconvertorapparentpower/1000`,
                   afeconvertoractivepower / 1000 AS `afeconvertoractivepower/1000`,
                   afeconvertorreactivepower / 1000 AS `afeconvertorreactivepower/1000`,
                   afeconvertorpolledtime AS lastUpdated,
                   TIMESTAMPDIFF(SECOND, afeconvertorpolledtime, NOW()) AS ageSeconds
            FROM afeconvertor100kw
            ORDER BY afeconvertorrecid DESC
            LIMIT 1
            """
        )
        raw_row = zealev_cursor.fetchone()

        if raw_row:
            polled_at = raw_row.get("lastUpdated")
            age_seconds = raw_row.get("ageSeconds")
            convertor_row = _clean_row(raw_row)
            convertor_row["stale"] = age_seconds is None or age_seconds > STALE_AFTER_SECONDS

            zealev_cursor.execute(
                f"""
                SELECT MAX((`{dc_col}` / 1000) * (afeconvertordccurrent / 1000)) AS maxdcpower
                FROM afeconvertor100kw
                WHERE DATE(afeconvertorpolledtime) = DATE(%s)
                """,
                (polled_at,),
            )
            max_row = _clean_row(zealev_cursor.fetchone() or {})
        else:
            convertor_row = {"stale": True, "lastUpdated": None, "ageSeconds": None}
            max_row = {"maxdcpower": None}
    finally:
        zealev_cursor.close()
        zealev_conn.close()

    merged = {**battery_row, **convertor_row, **max_row}
    return merged


def parse_day(day=None):
    """Return an ISO date string for the requested day (default: today)."""
    if day is None or str(day).strip() == "":
        return date.today().isoformat()
    return datetime.strptime(str(day).strip(), "%Y-%m-%d").date().isoformat()


def hourly_data(day=None):
    day_iso = parse_day(day)
    day_start = datetime.strptime(day_iso, "%Y-%m-%d").date()
    day_end = day_start + timedelta(days=1)

    conn = _connect("emsDB")
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT polledTime,
                   st1chargingEnergy, st2chargingEnergy, st3chargingEnergy,
                   st4chargingEnergy, st5chargingEnergy,
                   st1dischargingEnergy, st2dischargingEnergy, st3dischargingEnergy,
                   st4dischargingEnergy, st5dischargingEnergy,
                   st1packsoc, st2packsoc, st3packsoc, st4packsoc, st5packsoc,
                   st1Availableenergy, st2Availableenergy, st3Availableenergy,
                   st4Availableenergy, st5Availableenergy
            FROM IOEbatteryHourly
            WHERE polledTime >= %s AND polledTime < %s
            ORDER BY polledTime
            """,
            (day_start, day_end),
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
        conn.close()

    result = []
    for row in rows:
        chg = list(row[1:6])
        dchg = list(row[6:11])
        packs = list(row[11:16])
        avail = list(row[16:21])

        chg_vals = [float(v) for v in chg if v is not None]
        dchg_vals = [float(v) for v in dchg if v is not None]
        pack_vals = [float(v) for v in packs if v is not None]

        if not chg_vals and not dchg_vals:
            total_chg = 0
            total_dchg = 0
            idle = 0.1
        else:
            total_chg = round(sum(chg_vals), 2)
            total_dchg = round(sum(dchg_vals), 2)
            idle = 0

        total_pack = round(sum(pack_vals) / len(pack_vals)) if pack_vals else None
        polled = str(row[0])[11:16] if row[0] is not None else ""

        result.append(
            {
                "polledTime": polled,
                "chg1": _clean(chg[0]), "chg2": _clean(chg[1]), "chg3": _clean(chg[2]),
                "chg4": _clean(chg[3]), "chg5": _clean(chg[4]),
                "dchg1": _clean(dchg[0]), "dchg2": _clean(dchg[1]), "dchg3": _clean(dchg[2]),
                "dchg4": _clean(dchg[3]), "dchg5": _clean(dchg[4]),
                "idle": idle,
                "pack1": _clean(packs[0]), "pack2": _clean(packs[1]), "pack3": _clean(packs[2]),
                "pack4": _clean(packs[3]), "pack5": _clean(packs[4]),
                "availEn1": _clean(avail[0]), "availEn2": _clean(avail[1]),
                "availEn3": _clean(avail[2]), "availEn4": _clean(avail[3]),
                "availEn5": _clean(avail[4]),
                "totalChg": total_chg,
                "totalDchg": total_dchg,
                "totalIdle": 0.1,
                "totalPack": total_pack,
            }
        )
    return result
