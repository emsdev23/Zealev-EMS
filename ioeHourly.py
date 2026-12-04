import os
import sys

import mysql.connector

_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from config_loader import load_config

NUM_STRINGS = 5  # ioeBatteryData.strings ranges from 1 to 5


def _bucket_key(polled_time, size):
    """Return the floor of polled_time to the hour ('HH:00:00') or minute ('SS'->'00')."""
    s = str(polled_time)
    if size == "hour":
        return s[0:14] + "00:00"
    return s[0:17] + "00"  # minute


def _process_string(rows):
    chg_by_min = {}
    dchg_by_min = {}
    soc_by_hour = {}

    for status, charging, discharging, pack_soc, polled_time in rows:
        minute = _bucket_key(polled_time, "minute")
        if status == "CHG" and charging is not None:
            chg_by_min.setdefault(minute, []).append(charging)
        elif status == "DCHG" and discharging is not None:
            dchg_by_min.setdefault(minute, []).append(discharging)

        if pack_soc is not None and pack_soc <= 100:
            hour = _bucket_key(polled_time, "hour")
            soc_by_hour.setdefault(hour, []).append(pack_soc)

    # cumulative-counter -> per-minute delta series, sorted by time
    chg_series = sorted((m, max(v)) for m, v in chg_by_min.items())
    dchg_series = sorted((m, max(v)) for m, v in dchg_by_min.items())

    chg_by_hour = {}
    for i in range(1, len(chg_series)):
        delta = chg_series[i][1] - chg_series[i - 1][1]
        if delta > 0:
            hour = _bucket_key(chg_series[i][0], "hour")
            chg_by_hour[hour] = chg_by_hour.get(hour, 0) + delta / 1000

    dchg_by_hour = {}
    for i in range(1, len(dchg_series)):
        delta = dchg_series[i][1] - dchg_series[i - 1][1]
        if delta > 0:
            hour = _bucket_key(dchg_series[i][0], "hour")
            dchg_by_hour[hour] = dchg_by_hour.get(hour, 0) + delta / 1000

    hours = set(chg_by_hour) | set(dchg_by_hour) | set(soc_by_hour)
    result = {}
    for hour in hours:
        result[hour] = {
            "chg": round(abs(chg_by_hour[hour]), 2) if hour in chg_by_hour else None,
            "dchg": round(-abs(dchg_by_hour[hour]), 2) if hour in dchg_by_hour else None,
            "soc": max(soc_by_hour[hour]) if hour in soc_by_hour else None,
        }
    return result


def _upsert_hourly(awscur, string_num, hourly_data):
    chg_col = f"st{string_num}chargingEnergy"
    dchg_col = f"st{string_num}dischargingEnergy"
    soc_col = f"st{string_num}packsoc"

    sql = f"""
        INSERT INTO IOEbatteryHourly (polledTime, {chg_col}, {dchg_col}, {soc_col})
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            {chg_col} = IFNULL(VALUES({chg_col}), {chg_col}),
            {dchg_col} = IFNULL(VALUES({dchg_col}), {dchg_col}),
            {soc_col} = IFNULL(VALUES({soc_col}), {soc_col})
    """
    values = []
    for hour, vals in sorted(hourly_data.items()):
        values.append((hour, vals["chg"], vals["dchg"], vals["soc"]))
        print(f"[string {string_num}] {hour} -> "
              f"chg={vals['chg']} dchg={vals['dchg']} soc={vals['soc']}")

    if values:
        awscur.executemany(sql, values)


def _connect(section):
    cfg = load_config().get(section, {})
    return mysql.connector.connect(
        host=cfg.get("host"),
        user=cfg.get("user"),
        password=cfg.get("password"),
        database=cfg.get("database"),
        port=cfg.get("port"),
    )


def main():
    emsdb = awsdb = None
    try:
        emsdb = _connect("emsDB")
        awsdb = _connect("awsDB")
        emscur = emsdb.cursor()
        awscur = awsdb.cursor()

        query = """
            SELECT batteryStatus, chargingEnergy, dischargingEnergy,
                   packUsableSOC, recordTimestamp
            FROM ioeBatteryData
            WHERE strings = %s AND recordTimestamp >= curdate()
        """

        for string_num in range(1, NUM_STRINGS + 1):
            emscur.execute(query, (string_num,))
            rows = emscur.fetchall()
            hourly_data = _process_string(rows)
            _upsert_hourly(awscur, string_num, hourly_data)
            awsdb.commit()
            print(f"Battery hourly upserted for string {string_num}: "
                  f"{len(hourly_data)} hours")

        print("Ioe hourly updated")

    except mysql.connector.Error as e:
        print(f"MySQL error in ioeHourly: {e}")
        raise
    finally:
        for conn in (emsdb, awsdb):
            if conn is not None:
                try:
                    conn.close()
                except mysql.connector.Error:
                    pass


if __name__ == "__main__":
    main()
