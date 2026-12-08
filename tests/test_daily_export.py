import csv
import math
from pathlib import Path

import pytest

from ohqbuilder.watershed_data.daily_export import build_daily_rows, export_daily, write_daily_csv
from ohqbuilder.watershed_data.schemas import WatershedDataError

DAY0 = 1420070400 + 5 * 3600  # 2015-01-01 05:00Z, start of the first local-standard day


def hours(start, n, value, valid=True):
    return [(start + 3600 * i, value, valid) for i in range(n)]


def test_complete_day_sums_rain_and_averages_discharge_in_mm_per_hour():
    rain = hours(DAY0, 24, 0.5)
    q = hours(DAY0, 24, 2.0)                              # m3/s
    rows = build_daily_rows(rain, area_m2=3_600_000.0, discharge_rows=q)
    assert len(rows) == 1 and rows[0][0] == "2015-01-01 05:00:00+00:00"
    assert rows[0][1] == pytest.approx(12.0)
    assert rows[0][2] == pytest.approx(2.0 * 3600 / 3_600_000 * 1000)  # mm/h
    assert rows[0][3:] == ("hourly_native", "A")


def test_any_missing_or_invalid_rain_hour_drops_the_day():
    rain = hours(DAY0, 24, 1.0) + hours(DAY0 + 86400, 24, 1.0)
    rain[30] = (rain[30][0], 1.0, False)
    assert [r[0] for r in build_daily_rows(rain, area_m2=1e6)] == ["2015-01-01 05:00:00+00:00"]
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0, 23, 1.0), area_m2=1e6)  # an incomplete day is not a day


def test_incomplete_discharge_day_is_left_empty_and_usgs_daily_fills_earlier_days():
    rain = hours(DAY0 - 86400, 24, 1.0) + hours(DAY0, 24, 1.0)
    q = hours(DAY0, 23, 1.0)                              # one hour short
    rows = build_daily_rows(rain, area_m2=1e6, discharge_rows=q, usgs_daily_rows=[("2014-12-31", 100.0, "A:e")])
    assert rows[0][2] == pytest.approx(100.0 * 0.028316846592 * 3600 / 1e6 * 1000) and rows[0][3:] == ("usgs_dv", "A:e")
    assert rows[1][2] is None and rows[1][3:] == ("", "")


def test_hourly_discharge_takes_precedence_over_usgs_daily_on_the_same_day():
    rows = build_daily_rows(hours(DAY0, 24, 1.0), area_m2=1e6, discharge_rows=hours(DAY0, 24, 1.0), usgs_daily_rows=[("2015-01-01", 999.0, "A")])
    assert rows[0][3] == "hourly_native" and rows[0][2] == pytest.approx(3.6)


def test_sealed_period_is_never_read_and_overlong_days_are_refused():
    rain = hours(DAY0, 24, 1.0) + hours(DAY0 + 86400, 24, 1.0)
    rows = build_daily_rows(rain, area_m2=1e6, end_epoch_exclusive=DAY0 + 86400)
    assert len(rows) == 1                                  # the second day lies entirely in the sealed period
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0, 24, 1.0), area_m2=1e6, end_epoch_exclusive=DAY0 + 3600 * 23)  # would end after the seal


def test_duplicate_or_off_grid_hours_and_bad_area_rejected():
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0, 24, 1.0) + [(DAY0, 1.0, True)], area_m2=1e6)
    with pytest.raises(WatershedDataError):
        build_daily_rows([(DAY0 + 1, 1.0, True)], area_m2=1e6)
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0, 24, 1.0), area_m2=0)


def test_writer_refuses_overwrite_and_round_trips(tmp_path):
    rows = build_daily_rows(hours(DAY0, 24, 1.0), area_m2=1e6, discharge_rows=hours(DAY0, 24, 1.0))
    out = tmp_path / "daily.csv"
    assert write_daily_csv(rows, out) == 1
    with pytest.raises(WatershedDataError):
        write_daily_csv(rows, out)
    assert list(csv.DictReader(out.open()))[0]["rain_mm"] == "24"


SLIGO = Path("/home/arash/Dropbox/HydroPINN paper/data")


@pytest.mark.skipif(not (SLIGO / "hydropinn_daily_simulation_20261203/daily.csv").exists(), reason="Sligo development inputs not present")
def test_reproduces_the_sligo_development_daily_csv(tmp_path):
    rain_a = SLIGO / "hydrofusion_gauge_forcing_2008_2014_20261203/rainfall.csv"
    rain_b = SLIGO / "hydrofusion_gauge_forcing_2015_2023_20261201/gistohq_forcing/rainfall.csv"
    merged = tmp_path / "rain.csv"
    with merged.open("w") as handle:
        lines_a = rain_a.read_text().splitlines()
        handle.write("\n".join(lines_a) + "\n" + "\n".join(rain_b.read_text().splitlines()[1:]) + "\n")
    out = tmp_path / "daily.csv"
    export_daily(merged, out, area_m2=16737500.0, discharge_intervals_csv=SLIGO / "hydrofusion_native_v2_2015_2023_20261201/intervals.csv",
                 usgs_daily_rdb=SLIGO / "usgs_01650800_daily_2008_2014_20261203/dv_00060_2008-10-01_2014-12-31.rdb", end_epoch_exclusive=1420070400 + 3600 * 77016)
    new = list(csv.DictReader(out.open()))
    ref = list(csv.DictReader((SLIGO / "hydropinn_daily_simulation_20261203/daily.csv").open()))
    assert len(new) == len(ref) == 5491
    for a, b in zip(new, ref):
        assert a["day_start_utc"] == b["day_start_utc"]
        assert math.isclose(float(a["rain_mm"]), float(b["rain_mm"]), rel_tol=1e-8)
        assert (a["q_mm_h"] == "") == (b["q_mm_h"] == "")
        if a["q_mm_h"]:
            assert math.isclose(float(a["q_mm_h"]), float(b["q_mm_h"]), rel_tol=1e-8)
        assert a["q_flag"] == b["q_flag"]

@pytest.mark.parametrize('bad', [-1.0, float('nan'), float('inf'), -float('inf')])
def test_valid_hourly_values_must_be_finite_nonnegative(bad):
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0, 24, bad), area_m2=1e6)
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0, 24, 1), area_m2=1e6, discharge_rows=hours(DAY0, 24, bad))

@pytest.mark.parametrize('bad', [0, -1, float('nan'), float('inf')])
def test_area_must_be_finite_positive(bad):
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0, 24, 1), area_m2=bad)

@pytest.mark.parametrize('bad', [-1.0, float('inf'), -float('inf')])
def test_invalid_daily_discharge_is_rejected(bad):
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0, 24, 1), area_m2=1e6, usgs_daily_rows=[('2015-01-01', bad, 'A')])


def test_source_readers_skip_excluded_payload_before_numeric_parse(tmp_path, monkeypatch):
    from ohqbuilder.watershed_data import daily_export as module
    rain, q, rdb = [tmp_path / n for n in ('rain.csv', 'q.csv', 'q.rdb')]
    cutoff = DAY0 + 86400
    rain.write_text('interval_start_epoch_seconds,rain_mm,valid\n'+''.join(f'{DAY0+i*3600},1,1\n' for i in range(24))+f'{cutoff},EXCLUDED,1\n')
    q.write_text('epoch_seconds,q_m3_s,discharge_valid\n'+''.join(f'{DAY0+i*3600},1,1\n' for i in range(24))+f'{cutoff},EXCLUDED,1\n')
    # Includes a partial daily interval crossing the cutoff and a fully excluded day.
    rdb.write_text('USGS\t1\t2015-01-01\t1\tA\nUSGS\t1\t2015-01-02\tEXCLUDED\tA\n')
    original_float = float
    def guarded_float(value):
        assert value != 'EXCLUDED', 'Excluded observation payload was parsed'
        return original_float(value)
    monkeypatch.setattr(module, 'float', guarded_float, raising=False)
    out = tmp_path / 'out.csv'
    assert export_daily(rain, out, area_m2=1e6, discharge_intervals_csv=q, usgs_daily_rdb=rdb, end_epoch_exclusive=cutoff)==1
    assert len(module._read_usgs_rdb(rdb, end_epoch_exclusive=cutoff-1))==0


def test_included_junk_fails_and_invalid_flag_is_missing(tmp_path):
    from ohqbuilder.watershed_data.daily_export import _read_csv_rows
    p=tmp_path/'rain.csv'
    p.write_text(f't,r,v\n{DAY0},bad,1\n')
    with pytest.raises(WatershedDataError):
        list(_read_csv_rows(p,'t','r','v'))
    p.write_text(f't,r,v\n{DAY0},bad,0\n')
    row=list(_read_csv_rows(p,'t','r','v'))[0]
    assert row[2] is False and math.isnan(row[1])


def test_aggregate_overflow_and_invalid_cutoff_rejected_before_io(tmp_path):
    with pytest.raises(WatershedDataError):
        build_daily_rows(hours(DAY0,24,1e308),area_m2=1e6)
    with pytest.raises(WatershedDataError):
        export_daily(tmp_path/'must_not_be_opened.csv',tmp_path/'out.csv',area_m2=1e6,end_epoch_exclusive=float('nan'))
