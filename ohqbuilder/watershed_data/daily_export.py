"""Daily rain/discharge export for HydroPINN's daily-simulation mode (rain only in, discharge only as the target).

Aggregates hourly polygon-weighted rain and (optionally) hourly native discharge, plus optional USGS daily means for earlier years, to the CSV that HydroPINN's daily
mode reads:  day_start_utc,rain_mm,q_mm_h,q_source,q_flag.

Rules (so a daily value never hides missing data):
- A day is the local standard day starting `day_offset_hours` after UTC midnight (5 = UTC-5, 05:00Z..05:00Z, the convention closest to USGS daily values).
- Rain: the sum of exactly 24 consecutive valid hourly values; any missing or invalid hour drops the whole day.
- Discharge (mm/h of runoff depth over `area_m2`): hourly source = mean of exactly 24 valid hourly values; if a day has no complete hourly mean, a USGS daily mean
  (ft3/s, flag kept) is used when supplied; otherwise q_mm_h is left empty for that day. Hourly values take precedence over daily means on the same day.
- Numeric observation payloads at or after `end_epoch_exclusive` are never parsed (use it to respect a sealed evaluation period); a day must end at or before it.
Standard library only.
"""
from __future__ import annotations

import csv
import math
from decimal import Decimal, InvalidOperation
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
        if valid and (not math.isfinite(value) or value < 0):
            raise WatershedDataError(f"Valid hourly values must be finite and non-negative (timestamp {epoch}).")
        hours[epoch] = value if valid else float("nan")
    complete = {}
    for day, hours in seen.items():
        if len(hours) == 24 and all(math.isfinite(v) for v in hours.values()):
            total = sum(hours.values())
            if not math.isfinite(total):
                raise WatershedDataError("Daily aggregation overflowed.")
            complete[day] = total
    return complete


def _validate_options(area_m2, day_offset_hours, end_epoch_exclusive):
    if not math.isfinite(area_m2) or area_m2 <= 0:
        raise WatershedDataError("area_m2 must be finite and positive.")
    if not isinstance(day_offset_hours, int) or isinstance(day_offset_hours, bool) or not 0 <= day_offset_hours < 24:
        raise WatershedDataError("day_offset_hours must be an integer from 0 to 23.")
    if end_epoch_exclusive is not None and (not isinstance(end_epoch_exclusive, int) or isinstance(end_epoch_exclusive, bool)):
        raise WatershedDataError("end_epoch_exclusive must be an integer UTC timestamp.")


def build_daily_rows(rain_rows, *, area_m2: float, discharge_rows=None, usgs_daily_rows=None, day_offset_hours: int = 5, end_epoch_exclusive: int | None = None):
    """rain_rows: (epoch, rain_mm, valid); discharge_rows: (epoch, q_m3_s, valid); usgs_daily_rows: (date 'YYYY-MM-DD', cfs, flag)."""
    _validate_options(area_m2, day_offset_hours, end_epoch_exclusive)
    to_mm_h = 3600.0 / area_m2 * 1000.0
    if not math.isfinite(to_mm_h):
        raise WatershedDataError("area_m2 gives an unrepresentable runoff-depth conversion.")
    rain = _hourly_days(rain_rows, offset_hours=day_offset_hours, end_epoch_exclusive=end_epoch_exclusive)
    hourly_q = {d: s / 24.0 * to_mm_h for d, s in _hourly_days(discharge_rows or [], offset_hours=day_offset_hours, end_epoch_exclusive=end_epoch_exclusive).items()}
    daily_q = {}
    for date, cfs, flag in usgs_daily_rows or []:
        epoch = int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
        day_start = epoch + day_offset_hours * 3600
        if end_epoch_exclusive is not None and day_start + 86400 > end_epoch_exclusive:
            continue
        if math.isinf(cfs) or cfs < 0:
            raise WatershedDataError(f"Daily discharge must be finite and non-negative ({date}).")
        if math.isfinite(cfs):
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
        if q is not None and (not math.isfinite(q) or q < 0):
            raise WatershedDataError("Daily discharge conversion overflowed.")
        rows.append((_iso(day, day_offset_hours), rain[day], q, source, flag))
    if not rows:
        raise WatershedDataError("No complete 24-hour rain day was found.")
    return rows


def _read_csv_rows(path, time_column, value_column, valid_column, *, end_epoch_exclusive=None):
    # Read the time identity before touching any numeric observation payload.
    with open(path, newline="") as handle:
        for line_no, row in enumerate(csv.DictReader(handle), 2):
            try:
                stamp = Decimal(row[time_column])
                if not stamp.is_finite() or stamp != stamp.to_integral_value():
                    raise ValueError("timestamp is not an integer")
                epoch = int(stamp)
            except (KeyError, InvalidOperation, ValueError) as exc:
                raise WatershedDataError(f"Invalid hourly timestamp on line {line_no}.") from exc
            if end_epoch_exclusive is not None and epoch >= end_epoch_exclusive:
                continue
            valid_text = str(row.get(valid_column, "1")).strip().lower()
            if valid_text not in ("1", "true", "1.0", "0", "false", "0.0"):
                raise WatershedDataError(f"Invalid validity flag on line {line_no}.")
            valid = valid_text in ("1", "true", "1.0")
            if not valid:
                yield epoch, float("nan"), False
                continue
            try:
                value = float(row[value_column])
            except (KeyError, ValueError) as exc:
                raise WatershedDataError(f"Invalid hourly value on line {line_no}.") from exc
            if not math.isfinite(value) or value < 0:
                raise WatershedDataError(f"Hourly value on line {line_no} must be finite and non-negative.")
            yield epoch, value, True


def _read_usgs_rdb(path, *, day_offset_hours=5, end_epoch_exclusive=None):
    rows = []
    with open(path) as handle:
        for line in handle:
            if line.startswith("#") or not line.strip():
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) >= 5 and len(fields[2]) == 10 and fields[2][4] == "-":
                day_start = int(datetime.strptime(fields[2], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) + day_offset_hours * 3600
                # A daily mean is indivisible: skip its payload if any of the day is excluded.
                if end_epoch_exclusive is not None and day_start + 86400 > end_epoch_exclusive:
                    continue
                try:
                    value = float(fields[3])
                except ValueError:
                    value = float("nan")  # USGS missing-value codes remain missing, never zero.
                if math.isinf(value) or value < 0:
                    raise WatershedDataError(f"Daily discharge must be finite and non-negative ({fields[2]}).")
                rows.append((fields[2], value, fields[4]))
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
    _validate_options(area_m2, day_offset_hours, end_epoch_exclusive)
    rain = list(_read_csv_rows(rainfall_csv, "interval_start_epoch_seconds", "rain_mm", "valid", end_epoch_exclusive=end_epoch_exclusive))
    discharge = list(_read_csv_rows(discharge_intervals_csv, "epoch_seconds", "q_m3_s", "discharge_valid", end_epoch_exclusive=end_epoch_exclusive)) if discharge_intervals_csv else None
    usgs = _read_usgs_rdb(usgs_daily_rdb, day_offset_hours=day_offset_hours, end_epoch_exclusive=end_epoch_exclusive) if usgs_daily_rdb else None
    rows = build_daily_rows(rain, area_m2=area_m2, discharge_rows=discharge, usgs_daily_rows=usgs, day_offset_hours=day_offset_hours, end_epoch_exclusive=end_epoch_exclusive)
    return write_daily_csv(rows, output)
