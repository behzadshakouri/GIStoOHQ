"""Daily rain/discharge export for HydroPINN's daily-simulation mode (rain only in, discharge only as the target).

Aggregates hourly polygon-weighted rain and (optionally) hourly native discharge, plus optional USGS daily means for earlier years, to the CSV that HydroPINN's daily
mode reads:  day_start_utc,rain_mm,q_mm_h,q_source,q_flag.

Rules (so a daily value never hides missing data):
- A day is the local standard day starting `day_offset_hours` after UTC midnight (5 = UTC-5, 05:00Z..05:00Z, the convention closest to USGS daily values).
- Rain: the sum of exactly 24 consecutive valid hourly values; any missing or invalid hour drops the whole day.
- Discharge (mm/h of runoff depth over `area_m2`): hourly source = mean of exactly 24 valid hourly values; if a day has no complete hourly mean, a USGS daily mean
  (ft3/s, flag kept) is used when supplied; otherwise q_mm_h is left empty for that day. Hourly values take precedence over daily means on the same day.
- Nothing at or after `end_epoch_exclusive` is read (use it to respect a sealed evaluation period); a day must end at or before it.
Standard library only.
"""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .schemas import WatershedDataError

FT3_TO_M3 = 0.028316846592


def _day(epoch: int, offset_hours: int) -> int:
    return (epoch - offset_hours * 3600) // 86400


def _iso(day: int, offset_hours: int) -> str:
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(days=day, hours=offset_hours)).strftime("%Y-%m-%d %H:%M:%S+00:00")


def _hourly_days(rows, *, offset_hours, end_epoch_exclusive):
    """rows: iterable of (epoch, value, valid). Returns {day: sum} for days with exactly 24 distinct valid hours."""
    seen: dict[int, dict[int, float]] = {}
    for epoch, value, valid in rows:
        if end_epoch_exclusive is not None and epoch >= end_epoch_exclusive:
            continue
        if epoch % 3600:
            raise WatershedDataError("Hourly timestamps must be on whole UTC hours.")
        hours = seen.setdefault(_day(epoch, offset_hours), {})
        if epoch in hours:
            raise WatershedDataError(f"Duplicate hourly timestamp {epoch}.")
        hours[epoch] = value if valid else float("nan")
    return {day: sum(hours.values()) for day, hours in seen.items() if len(hours) == 24 and all(v == v for v in hours.values())}


def build_daily_rows(rain_rows, *, area_m2: float, discharge_rows=None, usgs_daily_rows=None, day_offset_hours: int = 5, end_epoch_exclusive: int | None = None):
    """rain_rows: (epoch, rain_mm, valid); discharge_rows: (epoch, q_m3_s, valid); usgs_daily_rows: (date 'YYYY-MM-DD', cfs, flag)."""
    if not area_m2 > 0:
        raise WatershedDataError("area_m2 must be positive.")
    to_mm_h = 3600.0 / area_m2 * 1000.0
    rain = _hourly_days(rain_rows, offset_hours=day_offset_hours, end_epoch_exclusive=end_epoch_exclusive)
    hourly_q = {d: s / 24.0 * to_mm_h for d, s in _hourly_days(discharge_rows or [], offset_hours=day_offset_hours, end_epoch_exclusive=end_epoch_exclusive).items()}
    daily_q = {}
    for date, cfs, flag in usgs_daily_rows or []:
        epoch = int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
        if cfs == cfs:
            daily_q[_day(epoch + day_offset_hours * 3600, day_offset_hours)] = (cfs * FT3_TO_M3 * to_mm_h, flag)
    rows = []
    for day in sorted(rain):
        if end_epoch_exclusive is not None and day * 86400 + (day_offset_hours + 24) * 3600 > end_epoch_exclusive:
            raise WatershedDataError("A daily interval would end after end_epoch_exclusive.")
        if day in hourly_q:
            q, source, flag = hourly_q[day], "hourly_native", "A"
        elif day in daily_q:
            (q, flag), source = daily_q[day], "usgs_dv"
        else:
            q, source, flag = None, "", ""
        rows.append((_iso(day, day_offset_hours), rain[day], q, source, flag))
    if not rows:
        raise WatershedDataError("No complete 24-hour rain day was found.")
    return rows


def _read_csv_rows(path, time_column, value_column, valid_column):
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            yield int(float(row[time_column])), float(row[value_column]), str(row.get(valid_column, "1")).strip().lower() in ("1", "true", "1.0")


def _read_usgs_rdb(path):
    rows = []
    with open(path) as handle:
        for line in handle:
            if line.startswith("#") or not line.strip():
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 5 and len(fields[2]) == 10 and fields[2][4] == "-":
                try:
                    rows.append((fields[2], float(fields[3]), fields[4]))
                except ValueError:
                    rows.append((fields[2], float("nan"), fields[4]))
    return rows


def write_daily_csv(rows, output) -> int:
    output = Path(output)
    if output.exists():
        raise WatershedDataError(f"Refusing to overwrite {output}.")
    with output.open("w", newline="") as handle:
        handle.write("day_start_utc,rain_mm,q_mm_h,q_source,q_flag\n")
        for stamp, rain, q, source, flag in rows:
            handle.write(f"{stamp},{rain:.9g},{'' if q is None else format(q, '.9g')},{source},{flag}\n")
    return len(rows)


def export_daily(rainfall_csv, output, *, area_m2: float, discharge_intervals_csv=None, usgs_daily_rdb=None, day_offset_hours: int = 5, end_epoch_exclusive: int | None = None) -> int:
    """rainfall_csv: GaugeBasinForcing-v1 rainfall.csv (interval_start_epoch_seconds, rain_mm, valid). discharge_intervals_csv: native intervals.csv
    (epoch_seconds, q_m3_s, discharge_valid). usgs_daily_rdb: USGS daily-value RDB (agency, site, date, cfs, flag)."""
    rain = list(_read_csv_rows(rainfall_csv, "interval_start_epoch_seconds", "rain_mm", "valid"))
    discharge = list(_read_csv_rows(discharge_intervals_csv, "epoch_seconds", "q_m3_s", "discharge_valid")) if discharge_intervals_csv else None
    usgs = _read_usgs_rdb(usgs_daily_rdb) if usgs_daily_rdb else None
    rows = build_daily_rows(rain, area_m2=area_m2, discharge_rows=discharge, usgs_daily_rows=usgs, day_offset_hours=day_offset_hours, end_epoch_exclusive=end_epoch_exclusive)
    return write_daily_csv(rows, output)
