# =============================================================================
# live_checks.py — Live checks of a CPT-DM version against the real CDS, CHC, CRU, NOAA servers.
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
Runs CPT-DM (source tree or compiled binary) with real downloads and checks the
output against the downloaded files, read independently with xarray.

Needs ~/.cdsapirc with the CDS licences accepted.

    python tests/live_checks.py --work DIR                    # source tree, all checks
    python tests/live_checks.py --work DIR --quick            # short set
    python tests/live_checks.py --work DIR --quick --cmd PATH # compiled binary

PASS/FAIL lines decide the result; INFO lines do not.
Exit code: 0 = all checks passed, 1 = at least one failure.
"""
import argparse
import calendar
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import xarray as xr

ROOT = Path(__file__).resolve().parents[1]
BOX = "-80,-2,-78,0"
failures = []


def report(ok, name, detail=""):
    tag = ok if isinstance(ok, str) else ("PASS" if ok else "FAIL")
    if tag == "FAIL":
        failures.append(name)
    print(f"{tag:4s}  {name}  {detail}", flush=True)


class Runner:
    def __init__(self, work, cmd):
        self.work, self.n = work, 0
        self.cmd = [cmd] if cmd else [sys.executable, "-m", "cptdm"]
        self.env = dict(os.environ)
        if not cmd:
            self.env["PYTHONPATH"] = str(ROOT / "src")

    def __call__(self, args, cache):
        self.n += 1
        out = self.work / f"out{self.n:02d}"
        full = self.cmd + ["--timescale", "seasonal", *args.split(), "--outdir", str(out),
                           "--cache-dir", str(self.work / cache), "--no-report"]
        print(f"\n[{time.strftime('%H:%M:%S')}] {args}", flush=True)
        t0 = time.time()
        p = subprocess.run(full, env=self.env, capture_output=True, text=True, timeout=7200,
                           encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
        log = p.stdout + p.stderr
        (self.work / f"run{self.n:02d}.log").write_text(" ".join(full) + "\n" + log, encoding="utf-8")
        files = {f.name.split("_")[0]: f for f in out.glob("*.tsv")} if out.exists() else {}
        print(f"      exit {p.returncode}, {time.time() - t0:.0f} s, "
              f"files: {[f.name for f in files.values()]}", flush=True)
        for ln in log.splitlines():
            if re.search(r"WARNING|ERROR", ln):
                print("      " + ln.strip()[:220], flush=True)
        return files, log


def read_cpt(path):
    """CPT gridded file → {(year, first, last): DataArray(lat, lon)}"""
    lines, out = path.read_text().split("\n"), {}
    for i, ln in enumerate(lines):
        m = re.search(r"cpt:T=(\d+)-(\d+)/(\d+).*?cpt:nrow=(\d+)", ln)
        if not m:
            continue
        lon = [float(x) for x in lines[i + 1].split("\t")[1:]]
        body = [[float(x) for x in r.split("\t")] for r in lines[i + 2:i + 2 + int(m[4])]]
        a = np.array(body)
        v = np.where(a[:, 1:] <= -998, np.nan, a[:, 1:])
        out[tuple(int(m[k]) for k in (1, 2, 3))] = xr.DataArray(
            v, dims=("lat", "lon"), coords={"lat": a[:, 0], "lon": lon})
    return out


def open_nc(*paths):
    parts = []
    for p in paths:
        ds = xr.open_dataset(p, decode_timedelta=False)
        ren = {o: n for o, n in (("latitude", "lat"), ("longitude", "lon"),
                                 ("valid_time", "time")) if o in ds.dims}
        ds = ds.rename(ren)
        parts.append(ds.drop_vars([c for c in ("expver", "number")
                                   if c in ds.coords and c not in ds.dims]))
    return parts[0] if len(parts) == 1 else xr.concat(parts, dim="time")


def same_field(cpt, da, months, how, tol):
    """Largest difference between a CPT field and the same season from the source file."""
    t = da["time"].dt
    sel = xr.concat([da.isel(time=np.flatnonzero((t.year == y) & (t.month == m))).isel(time=0, drop=True)
                     for y, m in months], dim="month")
    ref = sel.mean("month") if how == "mean" else sel.sum("month", min_count=1)
    ref = ref.sel(lat=cpt.lat, lon=cpt.lon, method="nearest")
    d = float(np.nanmax(np.abs(cpt.values - ref.values)))
    return d <= tol, f"max difference {d:.3g}, {int(np.isfinite(cpt.values).sum())} cells"


def labels(path):
    return list(read_cpt(path))


def check(name, fn):
    try:
        fn()
    except Exception as exc:                                # keep going, but record it
        report(False, name, f"{exc.__class__.__name__}: {exc}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", required=True, type=Path)
    ap.add_argument("--cmd", default=None, help="compiled CPT-DM binary (default: source tree)")
    ap.add_argument("--quick", action="store_true")
    a = ap.parse_args()
    a.work.mkdir(parents=True, exist_ok=True)
    run = Runner(a.work, a.cmd)

    def era5land_son():
        """ERA5-Land, SON from a September start, 1991-2020."""
        f, _ = run("--dataset cds_ecmwf_seasonal --obs-dataset era5land --variable tmean "
                   "--init 2026-09 --lead 1-3 --clim 1991-2020 --bbox -81.5,-5.5,-75,2", "cache_a")
        want = [(y, 9, 11) for y in range(1991, 2021)]
        report(labels(f["obs"]) == want == labels(f["hcast"]), "ERA5-Land SON 1991-2020, 30 seasons")
        report(labels(f["fcast"]) == [(2026, 9, 11)], "forecast date 2026-09/11")
        da = open_nc(*(a.work / "cache_a").glob("rean_era5land_*.nc"))["t2m"] - 273.15
        for y in (1991, 2020):
            ok, d = same_field(read_cpt(f["obs"])[(y, 9, 11)], da, [(y, m) for m in (9, 10, 11)], "mean", 0.02)
            report(ok, f"ERA5-Land SON {y} equals the CDS file", d)

    def era5land_ndj():
        """Season across New Year: the last one needs January 2021."""
        f, _ = run("--dataset cds_ecmwf_seasonal --obs-dataset era5land --variable tmean "
                   f"--init 2026-11 --lead 1-3 --clim 2018-2020 --bbox {BOX}", "cache_b")
        report(labels(f["obs"]) == [(y, 11, 1) for y in (2018, 2019, 2020)] == labels(f["hcast"]),
               "ERA5-Land NDJ, last season kept")
        report(labels(f["fcast"]) == [(2026, 11, 1)], "forecast date 2026-11/01")
        da = open_nc(*sorted((a.work / "cache_b").glob("rean_era5land_*202611*.nc")))["t2m"] - 273.15
        ok, d = same_field(read_cpt(f["obs"])[(2020, 11, 1)], da, [(2020, 11), (2020, 12), (2021, 1)], "mean", 0.02)
        report(ok, "ERA5-Land NDJ 2020 equals the CDS files", d)

    def chirps_jfm():
        """Season after New Year, December start: obs year must follow the hindcast."""
        f, _ = run("--dataset cds_ecmwf_seasonal --obs-dataset chirps3 --variable prcp "
                   f"--init 2026-12 --lead 2-4 --clim 2017-2018 --bbox {BOX}", "cache_b")
        report(labels(f["obs"]) == [(2018, 1, 3), (2019, 1, 3)] == labels(f["hcast"]), "CHIRPS JFM labels")
        report(labels(f["fcast"]) == [(2027, 1, 3)], "forecast date 2027-01/03")
        for y in (2018, 2019):
            nc = open_nc(*(a.work / "cache_b" / "chirps").glob(f"*{y}*.nc"))
            da = nc["precip"].sel(lat=slice(*sorted((0.1, -2.1), reverse=bool(nc.lat[0] > nc.lat[-1]))),
                                  lon=slice(-80.1, -77.9))
            ok, d = same_field(read_cpt(f["obs"])[(y, 1, 3)], da.where(da >= 0),
                               [(y, m) for m in (1, 2, 3)], "sum", 0.5)
            report(ok, f"CHIRPS JFM {y} equals the CHC file", d)

    def roni_djf():
        f, _ = run("--dataset roni --variable enso_index --init 2026-12 --lead 1-1 --clim 1991-2020", "cache_b")
        src = {}
        for ln in (a.work / "cache_b/roni/RONI.ascii.txt").read_text().splitlines():
            p = ln.split()
            if len(p) >= 3 and p[0] == "DJF":
                src[int(p[1])] = float(p[2])
        got = dict(ln.split("\t") for ln in f["obs"].read_text().splitlines()[4:] if ln.strip())
        want = {f"{y - 1}-12/02": src[y] for y in range(1992, 2022)}
        report(got.keys() == want.keys() and all(abs(float(got[k]) - want[k]) < 1e-3 for k in want),
               "RONI DJF dated by December", f"1997-12/02 = {got.get('1997-12/02')} (CPC DJF 1998 = {src.get(1998)})")

    def ersst():
        args = "--dataset ersst6 --variable sst --init 2026-08 --lead 1-3 --clim 2025-2026 --bbox -82,-4,-78,0"
        f, _ = run(args, "cache_b")
        report((2026, 8, 10) in labels(f["obs"]), "ERSSTv6 includes October 2026")
        local = next((a.work / "cache_b/ersst").glob("*v6*"))
        os.utime(local, (1577836800, 1577836800))           # pretend it was saved in Jan 2020
        _, log = run(args, "cache_b")
        report("source updated since last download, refreshing" in log, "old ERSST cache is refreshed")
        _, log = run(args, "cache_b")
        report("refreshing" not in log and "cached:" in log, "current ERSST cache is reused")
        f5, _ = run(args.replace("ersst6", "ersst5"), "cache_b")
        names = sorted(p.name for p in (a.work / "cache_b/ersst").glob("*.nc"))
        report(len(names) == 2, "ERSSTv5 and v6 cached separately", str(names))

    def cru_jfm():
        f, _ = run("--dataset cds_ecmwf_seasonal --obs-dataset cru409 --variable tmean "
                   f"--init 2026-12 --lead 2-4 --clim 2017-2018 --bbox {BOX}", "cache_b")
        nc = open_nc(next((a.work / "cache_b/cru").glob("*tmp.dat.nc")))["tmp"]
        for y in (2018, 2019):
            ok, d = same_field(read_cpt(f["obs"])[(y, 1, 3)], nc, [(y, m) for m in (1, 2, 3)], "mean", 0.02)
            report(ok, f"CRU JFM {y} equals the CRU file", d)

    def chirps_rfreq():
        f, _ = run(f"--dataset chirps3 --variable rfreq --init 2026-12 --lead 1-2 --clim 2019-2020 --bbox {BOX}", "cache_b")
        got = read_cpt(f["obs"])[(2019, 12, 1)]
        ref = 0
        daily = sorted((a.work / "cache_b/chirps_daily").glob("*.nc"))
        daily = [p for p in daily if re.search(r"2019[._-]12|2020[._-]01", p.name)]
        report(len(daily) == 2, "CHIRPS daily files for Dec 2019 and Jan 2020", str([p.name for p in daily]))
        for p in daily:
            nc = open_nc(p)["precip"].sel(lon=got.lon, method="nearest").sel(lat=got.lat, method="nearest")
            ref = ref + (nc > 1.0).sum("time").values
        d = float(np.nanmax(np.abs(got.values - ref)))
        report(d < 0.01, "CHIRPS wet days Dec 2019 + Jan 2020 equal the daily files", f"max difference {d}")

    def cds_rfreq():
        """Daily steps: rain summed over October (lead 2) must match the CDS monthly product."""
        f, _ = run("--dataset cds_ecmwf_seasonal --variable rfreq --init 2026-09 --lead 1-2 "
                   f"--clim 2015-2016 --bbox {BOX}", "cache_c")
        wet = read_cpt(f["hcast"])[(2016, 9, 10)]
        total = 0
        for lead, n in ((1, 30), (2, 31)):
            tp = open_nc(next((a.work / "cache_c/cds_rfreq").glob(f"*_2016_init09_lead{lead}.nc")))["tp"]
            dim = next(d for d in tp.dims if tp.sizes[d] in (30, 32))
            print(f"      lead {lead}: {dict(tp.sizes)}, {dim} {tp[dim].values[0]} to {tp[dim].values[-1]}")
            daily = tp.diff(dim)
            if lead == 1:
                daily = xr.concat([tp.isel({dim: [0]}), daily], dim=dim)
            report(daily.sizes[dim] == n, f"rfreq lead {lead}: {n} daily values")
            total = total + (daily > 0.001).sum(dim).mean("number").squeeze(drop=True)
            if lead == 2:
                october = float((tp.isel({dim: -1}) - tp.isel({dim: 0})).mean()) * 1000
        d = float(np.nanmax(np.abs(wet.values - total.sel(lat=wet.lat, lon=wet.lon, method="nearest").values)))
        report(d < 0.02, "SEAS5 wet days Sep-Oct 2016 equal the daily file",
               f"max difference {d:.3g}; range {float(wet.min()):.1f} to {float(wet.max()):.1f} days of 61")
        run(f"--dataset cds_ecmwf_seasonal --variable prcp --init 2026-09 --lead 2-2 --clim 2015-2016 --bbox {BOX}", "cache_c")
        mon = open_nc(next((a.work / "cache_c").glob("hcast_*prcp*lead2-2*.nc")))["tprate"]
        tdim = next(d for d in mon.dims if "time" in d)
        month = float(mon.isel({tdim: -1}).mean()) * 86400 * calendar.monthrange(2016, 10)[1] * 1000
        report(abs(october / month - 1) < 0.02, "October rain: daily steps match the monthly product",
               f"{october:.1f} mm against {month:.1f} mm")

    def other_centres():
        for ds in ("cds_ncep_seasonal", "cds_eccc_seasonal", "cds_ukmo_glosea605", "cds_meteo_france_system8",
                   "cds_cmcc_sps35", "cds_dwd_gcfs21", "cds_jma_cps3"):
            f, log = run(f"--dataset {ds} --variable rfreq --init 2026-09 --lead 1-1 --clim 2009-2010 --bbox {BOX}", "cache_c")
            v = f"{float(list(read_cpt(f['hcast']).values())[0].mean()):.1f} wet days of 30" if "hcast" in f else \
                "no output: " + (re.findall(r"Run failed: (.*)", log) or ["?"])[0][:160]
            report("INFO", f"rfreq {ds}", v)

    def nmme():
        f, _ = run("--dataset nmme_cfsv2 --variable tmean --init 2026-12 --lead 1-3 "
                   f"--clim 2018-2019 --bbox {BOX}", "cache_c")
        report("INFO", "NMME CFSv2 DJF", str({k: labels(p) for k, p in f.items()}))

    todo = [era5land_son, chirps_jfm, roni_djf, ersst] if a.quick else \
        [era5land_son, era5land_ndj, chirps_jfm, cru_jfm, roni_djf, ersst, chirps_rfreq, cds_rfreq,
         nmme, other_centres]
    for fn in todo:
        check(fn.__name__, fn)

    print("\nLIVE CHECKS: " + ("ALL PASSED" if not failures else f"{len(failures)} FAILED: {failures}"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
