"""Interpolated PM2.5 surface + district population exposure.

Reads   docs/data/latest.json, docs/data/stations.json            (hourly, from the other scripts)
        data_static/static_grid.npz, docs/data/districts.geojson  (one-time, from build_static_layers.py)
Writes  docs/data/surface.json        smooth PM2.5 map (display grid, 0.1 degree) + confidence
        docs/data/districts_aqi.json  per-district AQI and people per AQI band, plus accuracy of the surface

Method: inverse-distance weighting (IDW) of real sensors and city values on a fine 0.025 degree grid,
then population (WorldPop) is summed per AQI band inside each district.
Needs only numpy and scipy. Exits 0 (keeping old files) when inputs are missing, so it never breaks the hourly job.
"""
import base64
import json
import math
import sys
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "docs" / "data"
STATIC = ROOT / "data_static" / "static_grid.npz"

K_NEIGHBOURS = 10
RADIUS_KM = 200.0       # no value is drawn farther than this from any input point
EPS_KM = 3.0            # softening so a cell on top of a sensor does not divide by zero
POWER = 2
MODELLED_WEIGHT = 0.4   # modelled (not measured) city values count less than sensors
OUTLIER_WEIGHT = 0.1
CONF_HIGH_KM = 30.0     # distance to nearest real measurement
CONF_MED_KM = 60.0
LAT0, LON0 = 31.0, 72.5
KM_PER_DEG = 111.0
KX = KM_PER_DEG * math.cos(math.radians(LAT0))

_BREAKS = [(0.0, 9.0, 0, 50), (9.1, 35.4, 51, 100), (35.5, 55.4, 101, 150),
           (55.5, 125.4, 151, 200), (125.5, 225.4, 201, 300), (225.5, 325.4, 301, 500)]
_AQI_EDGES = [50, 100, 150, 200, 300]


def aqi_from_pm25(pm):
    """US EPA AQI (2024 PM2.5 breakpoints), vectorised; NaN stays NaN."""
    pm = np.asarray(pm, dtype=float)
    c = np.floor(np.clip(pm, 0, None) * 10) / 10
    out = np.full(c.shape, np.nan)
    for lo, hi, ilo, ihi in _BREAKS:
        m = (c >= lo) & (c <= hi)
        out[m] = np.round((ihi - ilo) / (hi - lo) * (c[m] - lo) + ilo)
    out[c > 325.4] = 500
    out[np.isnan(pm)] = np.nan
    return out


def band_index(aqi):
    return np.searchsorted(_AQI_EDGES, aqi, side="left")


def project(lat, lon):
    return np.column_stack([(np.asarray(lon) - LON0) * KX, (np.asarray(lat) - LAT0) * KM_PER_DEG])


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def write_json_atomic(path, obj):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def collect_points(latest, stations):
    """-> arrays lat, lon, pm, weight, is_measurement, kind"""
    rows = []
    for s in (stations or {}).get("stations", []):
        if num(s.get("lat")) and num(s.get("lon")) and num(s.get("pm25")) and 0 <= s["pm25"] <= 1000:
            rows.append((s["lat"], s["lon"], float(s["pm25"]), 1.0, True, "sensor"))
    for c in (latest or {}).get("cities", []):
        if num(c.get("lat")) and num(c.get("lon")) and num(c.get("pm25")) and 0 <= c["pm25"] <= 1000:
            meas = c.get("source") == "Measured"
            rows.append((c["lat"], c["lon"], float(c["pm25"]), 1.0 if meas else MODELLED_WEIGHT, meas,
                         "city_measured" if meas else "city_modelled"))
    if not rows:
        return None
    lat, lon, pm, w, meas, kind = zip(*rows)
    return (np.array(lat), np.array(lon), np.array(pm), np.array(w), np.array(meas, dtype=bool), np.array(kind))


def downweight_outliers(xy, pm, w):
    """A point that disagrees by a factor of 3 with the median of its 6 nearest neighbours (within 80 km, at
    least 4 of them) gets a lower weight and its value is capped to 0.5x..2x that median, so one faulty sensor
    cannot distort the map. Returns (weights, flagged mask, adjusted values)."""
    n = len(pm)
    flagged = np.zeros(n, dtype=bool)
    w, pm = w.copy(), pm.copy()
    if n < 6:
        return w, flagged, pm
    tree = cKDTree(xy)
    d, idx = tree.query(xy, k=min(7, n), distance_upper_bound=80.0)
    for i in range(n):
        nb = [j for dist, j in zip(d[i], idx[i]) if j != i and j < n and np.isfinite(dist)]
        if len(nb) < 4:
            continue
        med = float(np.median(pm[nb]))
        if pm[i] > 3 * med + 30 or med > 3 * pm[i] + 30:
            w[i] *= OUTLIER_WEIGHT
            pm[i] = min(max(pm[i], med / 2), med * 2)
            flagged[i] = True
    return w, flagged, pm


def idw(tree, vals, wts, query_xy, k=K_NEIGHBOURS, exclude_self=False):
    n = len(vals)
    kk = min(k + (1 if exclude_self else 0), n)
    d, idx = tree.query(query_xy, k=kk, distance_upper_bound=RADIUS_KM)
    if kk == 1:
        d, idx = d[:, None], idx[:, None]
    vals_x, wts_x = np.append(vals, 0.0), np.append(wts, 0.0)
    ok = np.isfinite(d) & (idx < n)
    if exclude_self:
        ok &= idx != np.arange(len(query_xy))[:, None]
    w = np.where(ok, wts_x[np.minimum(idx, n)] / (np.where(ok, d, 0.0) ** POWER + EPS_KM ** POWER), 0.0)
    den = w.sum(axis=1)
    num_ = (w * vals_x[np.minimum(idx, n)]).sum(axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(den > 0, num_ / den, np.nan)


def leave_one_out(xy, pm, w, meas):
    """Predict each real measurement from all the other points; compare with a plain-mean baseline."""
    if meas.sum() < 5:
        return None
    tree = cKDTree(xy)
    pred_all = idw(tree, pm, w, xy, exclude_self=True)
    m = meas & np.isfinite(pred_all)
    if m.sum() < 5:
        return None
    err = pred_all[m] - pm[m]
    total, cnt = pm.sum(), len(pm)
    base = (total - pm[m]) / (cnt - 1) - pm[m]
    rmse, base_rmse = float(np.sqrt(np.mean(err ** 2))), float(np.sqrt(np.mean(base ** 2)))
    return {"n": int(m.sum()), "rmse": round(rmse, 1), "mae": round(float(np.mean(np.abs(err))), 1),
            "bias": round(float(np.mean(err)), 1), "baseline_rmse": round(base_rmse, 1),
            "skill": round(1 - rmse / base_rmse, 2) if base_rmse > 0 else None}


def block_reduce(a, b, fn):
    ny, nx = a.shape
    return fn(a.reshape(ny // b, b, nx // b, b).transpose(0, 2, 1, 3).reshape(ny // b, nx // b, b * b), axis=2)


def b64(arr, dtype):
    return base64.b64encode(np.ascontiguousarray(arr.astype(dtype)).tobytes()).decode("ascii")


def pk_stamp():
    return (datetime.now(timezone.utc) + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M")


def build(latest, stations, grid, names):
    west, north, step = float(grid["west"]), float(grid["north"]), float(grid["step"])
    nx, ny = int(grid["nx"]), int(grid["ny"])
    dist_idx, pop = grid["dist_idx"].astype(int), grid["pop"].astype(float)
    pts = collect_points(latest, stations)
    if pts is None or len(pts[2]) < 3:
        return None
    lat, lon, pm, w, meas, kind = pts
    xy = project(lat, lon)
    w, flagged_mask, pm_adj = downweight_outliers(xy, pm, w)
    flagged = int(flagged_mask.sum())
    tree = cKDTree(xy)

    cols = west + step * (np.arange(nx) + 0.5)
    rows = north - step * (np.arange(ny) + 0.5)
    glon, glat = np.meshgrid(cols, rows)
    qxy = project(glat.ravel(), glon.ravel())
    P = idw(tree, pm_adj, w, qxy).reshape(ny, nx)

    if meas.any():
        d_meas, _ = cKDTree(xy[meas]).query(qxy)
        dm = d_meas.reshape(ny, nx)
    else:
        dm = np.full((ny, nx), np.inf)
    conf = np.where(dm <= CONF_HIGH_KM, 2, np.where(dm <= CONF_MED_KM, 1, 0)).astype(np.uint8)
    conf[~np.isfinite(P)] = 0

    cv = leave_one_out(xy, pm_adj, w, meas & ~flagged_mask)

    # ---- district statistics (fine grid, inside Punjab only)
    A = aqi_from_pm25(P)
    B = band_index(A)
    districts = []
    punjab_bands = np.zeros(6)
    for i, name in enumerate(names):
        cell = dist_idx == i
        if not cell.any():
            continue
        ok = cell & np.isfinite(P)
        pop_total = float(pop[cell].sum())
        if not ok.any():
            districts.append({"id": i, "name": name, "pop": round(pop_total), "pm25": None, "aqi": None, "band": None,
                              "bands": [0] * 6, "exposed": 0, "covered": 0.0, "low_conf": 1.0})
            continue
        pm_area = float(P[ok].mean())
        pm_pw = float((P[ok] * pop[ok]).sum() / pop[ok].sum()) if pop[ok].sum() > 0 else pm_area
        bands = np.bincount(B[ok], weights=pop[ok], minlength=6)[:6]
        punjab_bands += bands
        aqi_area = float(aqi_from_pm25(pm_area))
        districts.append({
            "id": i, "name": name, "pop": round(pop_total),
            "pm25": round(pm_area, 1), "pm25_pw": round(pm_pw, 1),
            "aqi": int(aqi_area), "band": int(band_index(aqi_area)),
            "bands": [int(round(x)) for x in bands],
            "exposed": int(round(bands[3:].sum())),
            "covered": round(float(pop[ok].sum() / pop_total), 3) if pop_total > 0 else 1.0,
            "low_conf": round(float((conf[cell] == 0).mean()), 3)})
    inside = dist_idx >= 0
    total_pop = float(pop[inside].sum())

    # ---- display grid (0.1 degree) for the browser
    block = max(1, int(round(0.1 / step)))
    if nx % block or ny % block:
        raise SystemExit("static grid size is not a multiple of the display block size")
    with np.errstate(all="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        disp = block_reduce(np.where(np.isfinite(P), P, np.nan), block, np.nanmean)
    dconf = block_reduce(conf, block, np.min)
    pm_u16 = np.where(np.isfinite(disp), np.clip(np.round(disp * 10), 0, 9998), 65535)
    dstep = step * block
    stamp = pk_stamp()
    method = {"name": "IDW", "k": K_NEIGHBOURS, "power": POWER, "radius_km": RADIUS_KM}
    inputs = {"sensors": int((kind == "sensor").sum()), "cities_measured": int((kind == "city_measured").sum()),
              "cities_modelled": int((kind == "city_modelled").sum()), "outliers_downweighted": int(flagged)}
    surface = {"updated": stamp, "bbox": [west, north - ny * step, west + nx * step, north], "step": dstep,
               "nx": nx // block, "ny": ny // block, "scale": 10, "pm": b64(pm_u16, "<u2"),
               "conf": b64(dconf, "u1"), "method": method, "inputs": inputs, "cv": cv}
    stats = {"updated": stamp, "population_source": "WorldPop 2020 (modelled)", "method": method, "inputs": inputs,
             "cv": cv, "punjab": {"population": round(total_pop), "bands": [int(round(x)) for x in punjab_bands]},
             "districts": districts}
    return surface, stats


def main():
    latest = load_json(DATA / "latest.json")
    stations = load_json(DATA / "stations.json")
    if not latest:
        print("build_surface: latest.json missing, skipping.")
        return 0
    if not STATIC.exists():
        print("build_surface: data_static/static_grid.npz not found. Run scripts/build_static_layers.py once. Skipping.")
        return 0
    with np.load(STATIC, allow_pickle=False) as z:
        grid = {k: z[k] for k in z.files}
    gj = load_json(DATA / "districts.geojson")
    if gj and gj.get("features"):
        by_id = {f["properties"]["id"]: f["properties"]["name"] for f in gj["features"]}
        names = [by_id.get(i, f"District {i}") for i in range(int(grid["dist_idx"].max()) + 1)]
    else:
        names = json.loads(str(grid["names_json"])) if "names_json" in grid else []
    res = build(latest, stations, grid, names)
    if res is None:
        print("build_surface: fewer than 3 usable input points, keeping the old files.")
        return 0
    surface, stats = res
    write_json_atomic(DATA / "surface.json", surface)
    write_json_atomic(DATA / "districts_aqi.json", stats)
    cv = stats["cv"]
    print(f"build_surface: {surface['inputs']} | districts {len(stats['districts'])} | "
          f"people {stats['punjab']['population']:,} | CV {cv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
