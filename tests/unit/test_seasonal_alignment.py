# =============================================================================
# test_seasonal_alignment.py — Checks that every output season holds the months and years its label states.
# -----------------------------------------------------------------------------
# Copyright (C) 2026 Alisios Corporation — https://alisioscorporation.com
# Author       : Alisios Corporation
# Project lead : Ángel G. Muñoz (Alisios) — angel.g.munoz@alisioscorporation.com
# SEI lead     : Simon J. Mason — simon.mason@sei.org
# UKMO lead    : Nicholas Savage — nicholas.savage@metoffice.gov.uk
# Funding      : WISER Programme, UK International Development, Met Office UK
# Repository   : https://github.com/alisioscorp/cptdm
# Contract     : SEI/25-173
#
# Licensed under the Alisios Open Non-Commercial License (AONCL) v1.0.
# Free for non-commercial research, education, and public-sector use.
# Commercial use requires prior written authorisation from Alisios Corporation
# and SEI per contract SEI/25-173. Unauthorised commercial use will be subject
# to legal action. See LICENSE for full terms.
# Attribution to Alisios Corporation must be preserved in all copies,
# modifications, forks, or derivative works (contract SEI/25-173).
# =============================================================================
"""
End-to-end alignment tests for seasonal runs, without network access.

CPT-DM runs through its real command line against synthetic sources in which
every monthly value encodes its own month (year * 12 + month - 1).  The value
written for a season must then equal the centre month of the season in its
cpt:T label, for every dataset, init month and lead.
"""
import calendar
import datetime as dt
import gc
import gzip
import re
import sys
import types
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import requests
import xarray as xr
from click.testing import CliRunner

import cptdm.cli as cli
import cptdm.providers.http as http
from cptdm.providers.cds import CDSProvider
from cptdm.request import SeasonalLead, seasonal_target_months

REGISTRY = str(Path(__file__).resolve().parents[2] / "config" / "datasets.yml")
LAT, LON = np.array([0.25, -0.25, -0.75]), np.array([-79.75, -79.25, -78.75])
SEASONS = ["DJF", "JFM", "FMA", "MAM", "AMJ", "MJJ", "JJA", "JAS", "ASO", "SON", "OND", "NDJ"]


def idx(year, month):
    return year * 12 + month - 1


def cube(vals, dim, coord, name, units, lat="latitude", lon="longitude"):
    a = np.broadcast_to(np.asarray(vals, float)[:, None, None], (len(vals), 3, 3)).copy()
    return xr.Dataset({name: ((dim, lat, lon), a, {"units": units})},
                      coords={dim: coord, lat: LAT, lon: LON})


class Sources:
    """Synthetic CDS client and HTTP server. `last` = last published (year, month)."""

    def __init__(self):
        self.last = (2027, 12)
        self.requests = []
        self.sst_offset = {"v5": 0, "v6": 0}
        self.fail_downloads = False

    # ── CDS ──────────────────────────────────────────────────────────
    def retrieve(self, dataset, req, target=None):
        self.requests.append((dataset, req))
        if dataset == "reanalysis-era5-land-monthly-means":
            t = [pd.Timestamp(int(y), int(m), 1) for y in req["year"] for m in req["month"]
                 if (int(y), int(m)) <= self.last]
            if not t:
                raise RuntimeError("no data available")
            ds = cube([idx(x.year, x.month) for x in t], "valid_time", t, "t2m", "degC")
            ds = ds.assign_coords(number=0, expver=("valid_time", ["0001"] * len(t)))
        elif dataset == "seasonal-monthly-single-levels":
            years = [int(y) for y in req["year"]]
            im = int(req["month"][0])
            leads = [int(x) for x in req["leadtime_month"]]
            name = {"2m_temperature": "t2m", "total_precipitation": "tprate",
                    "sea_surface_temperature": "sst"}[req["variable"][0]]
            a = np.array([[idx(y, im) + x - 1 for x in leads] for y in years], float)
            a = np.broadcast_to(a[None, :, :, None, None], (2, len(years), len(leads), 3, 3)).copy()
            ds = xr.Dataset(
                {name: (("number", "forecast_reference_time", "forecastMonth", "latitude",
                         "longitude"), a, {"units": "mm" if name == "tprate" else "degC"})},
                coords={"number": [0, 1], "forecastMonth": leads, "latitude": LAT, "longitude": LON,
                        "forecast_reference_time": [pd.Timestamp(y, im, 1) for y in years]})
        elif dataset == "seasonal-original-single-levels":
            # Daily rain: 5 mm on days 1..month of each month, so wet days = month number.
            # tp is accumulated from the forecast start, as in the CDS.
            start = dt.date(int(req["year"][0]), int(req["month"][0]), 1)
            hours = [int(h) for h in req["leadtime_hour"]]
            days = [start + dt.timedelta(days=d) for d in range(max(hours) // 24)]
            acc = np.cumsum([0.005 if d.day <= d.month else 0.0 for d in days])
            a = np.array([acc[h // 24 - 1] for h in hours])
            a = np.broadcast_to(a[None, None, :, None, None], (2, 1, len(hours), 3, 3)).copy()
            ds = xr.Dataset(
                {"tp": (("number", "forecast_reference_time", "forecast_period", "latitude",
                         "longitude"), a, {"units": "m"})},
                coords={"number": [0, 1], "forecast_reference_time": [pd.Timestamp(start)],
                        "forecast_period": ("forecast_period", hours, {"units": "hours"}),
                        "latitude": LAT, "longitude": LON})
        else:
            raise AssertionError(dataset)
        ds.to_netcdf(target)

    # ── HTTP ─────────────────────────────────────────────────────────
    def download(self, url, dest, timeout=0):
        self.requests.append(("http", url))
        if self.fail_downloads:
            raise requests.ConnectionError("offline")
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        name = url.split("/")[-1]
        if "RONI" in name:   # DJF is dated by its January, as in the CPC file
            dest.write_text(" SEAS  YR  ANOM\n" + "".join(
                f" {s} {y} {idx(y, i + 1)}\n" for y in range(1950, 2028)
                for i, s in enumerate(SEASONS)))
        elif "chirps" in name.lower() and "monthly" not in name:
            y, m = map(int, re.search(r"(\d{4})[._-](\d{2})", name).groups())
            self._published(y, m, url)
            n = calendar.monthrange(y, m)[1]
            cube([5.0 if d < m else 0.0 for d in range(n)], "time",
                 pd.date_range(f"{y}-{m}-01", periods=n), "precip", "mm").to_netcdf(dest)
        elif "chirps" in name.lower():
            y = int(re.findall(r"(?:19|20)\d{2}", name)[-1])
            self._published(y, 1, url)
            ms = [m for m in range(1, 13) if (y, m) <= self.last]
            cube([idx(y, m) for m in ms], "time", [pd.Timestamp(y, m, 1) for m in ms],
                 "precip", "mm").to_netcdf(dest)
        elif name.startswith("cru"):
            v = name.split(".")[4]
            t = pd.date_range("1985-01-01", "2024-12-01", freq="MS") + pd.Timedelta(days=15)
            tmp = Path(str(dest) + ".tmp")
            cube([x.month if v == "wet" else idx(x.year, x.month) for x in t], "time", t, v,
                 {"wet": "days", "pre": "mm"}.get(v, "degC"), "lat", "lon").to_netcdf(tmp)
            dest.write_bytes(gzip.compress(tmp.read_bytes(), 1))
        elif name == "sst.mnmean.nc":
            off = self.sst_offset["v6" if ".v6" in url else "v5"]
            t = pd.date_range("1985-01-01", "2026-10-01", freq="MS")
            tmp = Path(str(dest) + ".tmp")
            cube([idx(x.year, x.month) + off for x in t], "time", t, "sst", "degC",
                 "lat", "lon").to_netcdf(tmp)
            tmp.replace(dest)
        elif "ENSMEAN" in name:
            y, m = map(int, re.search(r"\.(\d{4})(\d{2})\.ENS", name).groups())
            target = np.array([idx(y, m) - 1960 * 12 + k for k in range(9)], float)
            cube(target + 1960 * 12, "target", target, "fcst",
                 "mm" if ".prate." in name else "degC", "lat", "lon").to_netcdf(dest)
        else:
            raise AssertionError(url)

    def _published(self, y, m, url):
        if (y, m) > self.last:
            raise requests.HTTPError(f"Download failed [404]: {url}")


@pytest.fixture
def src(monkeypatch):
    s = Sources()
    mod = types.ModuleType("cdsapi")
    mod.Client = lambda *a, **k: s
    monkeypatch.setitem(sys.modules, "cdsapi", mod)
    monkeypatch.setenv("CDSAPI_URL", "https://example.invalid")
    monkeypatch.setenv("CDSAPI_KEY", "test")
    monkeypatch.setattr(http, "_download_file", s.download)
    s.modified = None

    def head(url, **k):
        if s.modified is None:
            raise requests.ConnectionError("offline")
        r = requests.Response()
        r.status_code = 200
        r.headers["Last-Modified"] = s.modified
        return r
    monkeypatch.setattr(http.requests, "head", head)
    return s


def run(tmp_path, args, init, lead, clim="1991-1996", ok=True, cache=None):
    import tempfile
    d = Path(tempfile.mkdtemp(dir=tmp_path))
    res = CliRunner().invoke(cli.main, [
        "--timescale", "seasonal", *args, "--init", init, "--lead", lead, "--clim", clim,
        "--bbox", "-81.5,-5.5,-75,2", "--outdir", str(d / "out"),
        "--cache-dir", str(cache or d / "cache"), "--registry", REGISTRY, "--no-report"])
    files = {f.name.split("_")[0]: f.read_text() for f in (d / "out").glob("*.tsv")}
    if ok:
        assert files, (init, lead, res.output, res.exception)
    return files


def rows(text):
    """[(year, first month, last month, value), ...] of a CPT file."""
    lines, out = text.split("\n"), []
    if "cpt:row=T" in lines[2]:
        for ln in lines[4:]:
            if ln.strip():
                label, val = ln.split("\t")
                y, a, b = re.match(r"(\d+)-(\d+)/(\d+)", label).groups()
                out.append((int(y), int(a), int(b), float(val)))
        return out
    for i, ln in enumerate(lines):
        m = re.search(r"cpt:T=(\d+)-(\d+)/(\d+)", ln)
        if m:
            out.append((*map(int, m.groups()), float(lines[i + 2].split("\t")[1])))
    return out


def expected(kind, year, first, n):
    months = [(year * 12 + first - 1 + k) for k in range(n)]
    if kind == "wet":
        return sum(k % 12 + 1 for k in months)
    return sum(months) if kind == "sum" else sum(months) / n


CASES = {
    "era5land": (["-d", "cds_ecmwf_seasonal", "--obs", "era5land", "-v", "tmean"], "mean"),
    "cru-tmean": (["-d", "cds_ecmwf_seasonal", "--obs", "cru409", "-v", "tmean"], "mean"),
    "cru-prcp": (["-d", "cds_ncep_seasonal", "--obs", "cru409", "-v", "prcp"], "sum"),
    "chirps-prcp": (["-d", "nmme_cfsv2", "--obs", "chirps3", "-v", "prcp"], "sum"),
    "chirps-rfreq": (["-d", "cds_ecmwf_seasonal", "--obs", "chirps3", "-v", "rfreq"], "wet"),
    "cru-rfreq": (["-d", "cds_eccc_seasonal", "--obs", "cru409", "-v", "rfreq"], "wet"),
    "nmme-tmean": (["-d", "nmme_cansipsv2", "-v", "tmean"], "mean"),
    "nmme-sst": (["-d", "nmme_cfsv2", "-v", "sst"], "mean"),
    "cds-sst": (["-d", "cds_ncep_seasonal", "-v", "sst"], "mean"),
    "ersst5": (["-d", "ersst5", "-v", "sst"], "mean"),
    "ersst6": (["-d", "ersst6", "-v", "sst"], "mean"),
}


@pytest.mark.parametrize("lead", ["1-3", "2-4", "4-6", "1-1", "3-3"])
@pytest.mark.parametrize("case", CASES)
def test_label_matches_data(src, tmp_path, case, lead):
    args, kind = CASES[case]
    lo, hi = map(int, lead.split("-"))
    clim = (1991, 1993) if kind == "wet" else (1991, 1996)
    for im in range(1, 13):
        files = run(tmp_path, args, f"2026-{im:02d}", lead, f"{clim[0]}-{clim[1]}")
        off, first = seasonal_target_months(im, SeasonalLead(lo, hi))[0]
        for role, text in files.items():
            got = rows(text)
            years = [2026] if role == "fcast" else list(range(clim[0], clim[1] + 1))
            assert [(r[0], r[1]) for r in got] == [(y + off, first) for y in years], (role, im)
            for y, a, _, val in got:
                assert val == pytest.approx(expected(kind, y, a, hi - lo + 1), abs=0.02), (role, im, y)


@pytest.mark.parametrize("lead", ["1", "2", "4"])
def test_roni_label_matches_data(src, tmp_path, lead):
    for im in range(1, 13):
        got = rows(run(tmp_path, ["-d", "roni", "-v", "enso_index"], f"2026-{im:02d}", lead)["obs"])
        assert len(got) == 6, im
        for y, a, b, val in got:
            assert b == (a + 1) % 12 + 1
            assert val == idx(y, a) + 1, (im, y, a)   # centre month of the season


def test_last_season_not_published_yet(src, tmp_path):
    """NDJ of the last year needs January of a year that is not available."""
    src.last = (1996, 12)
    for args in (CASES["era5land"][0], CASES["chirps-prcp"][0], CASES["chirps-rfreq"][0]):
        got = rows(next(t for r, t in run(tmp_path, args, "2026-11", "1-3").items()
                        if r in ("obs", "rean")))
        assert [r[0] for r in got] == [1991, 1992, 1993, 1994, 1995]


def test_missing_year_inside_clim_still_fails(src, tmp_path):
    src.last = (1994, 12)
    files = run(tmp_path, ["-d", "chirps3", "-v", "prcp"], "2026-03", "1-3", ok=False)
    assert files == {}


@pytest.mark.parametrize("year", [2025, 2028])
def test_daily_steps_cover_the_target_month(year):
    for im in range(1, 13):
        for lead in range(1, 7):
            hours = [int(h) for h in CDSProvider._month_leadtime_hours(year, im, lead)]
            ends = [dt.date(year, im, 1) + dt.timedelta(days=h // 24 - 1) for h in hours]
            k = im - 1 + lead - 1
            y, m = year + k // 12, k % 12 + 1
            month = [dt.date(y, m, d + 1) for d in range(calendar.monthrange(y, m)[1])]
            assert ends == (month if lead == 1 else [month[0] - dt.timedelta(days=1)] + month)


def test_ersst_versions_do_not_share_the_cache(src, tmp_path):
    src.sst_offset["v6"] = 1000
    cache = tmp_path / "cache"
    v5 = rows(run(tmp_path, ["-d", "ersst5", "-v", "sst"], "2026-03", "1-3", cache=cache)["obs"])
    v6 = rows(run(tmp_path, ["-d", "ersst6", "-v", "sst"], "2026-03", "1-3", cache=cache)["obs"])
    assert v6[0][3] - v5[0][3] == pytest.approx(1000)


def test_cache_refreshed_only_when_source_is_newer(src, tmp_path):
    cache, args = tmp_path / "cache", ["-d", "ersst6", "-v", "sst"]
    first = rows(run(tmp_path, args, "2026-03", "1-3", cache=cache)["obs"])
    src.sst_offset["v6"] = 1000

    def value():
        # Real runs are separate processes: release the previous run's open file
        gc.collect()
        xr.backends.file_manager.FILE_CACHE.clear()
        return rows(run(tmp_path, args, "2026-03", "1-3", cache=cache)["obs"])[0][3]

    assert value() == first[0][3]                       # server unreachable: cached copy
    src.modified = "Thu, 01 Jan 2015 00:00:00 GMT"
    assert value() == first[0][3]                       # source older: cached copy
    src.modified = "Fri, 01 Jan 2100 00:00:00 GMT"
    src.fail_downloads = True
    assert value() == first[0][3]                       # refresh fails: cached copy kept
    src.fail_downloads = False
    assert value() == first[0][3] + 1000                # source newer: refreshed


def test_cds_credentials_only_needed_for_cds_datasets(src, tmp_path, monkeypatch):
    monkeypatch.delenv("CDSAPI_KEY")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert run(tmp_path, ["-d", "roni", "-v", "enso_index"], "2026-03", "1")
    assert run(tmp_path, CASES["chirps-prcp"][0], "2026-03", "1-3")
    for args in (CASES["cru-tmean"][0], ["-d", "nmme_cfsv2", "--obs", "era5land", "-v", "tmean"]):
        assert run(tmp_path, args, "2026-03", "1-3", ok=False) == {}


def test_bundled_registry_matches_config():
    root = Path(__file__).resolve().parents[2]
    assert (root / "config/datasets.yml").read_bytes() == \
        (root / "src/cptdm/data/datasets.yml").read_bytes()
