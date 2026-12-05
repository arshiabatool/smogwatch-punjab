"""ONE-TIME builder for the static map layers used by build_surface.py.

Creates
  docs/data/districts.geojson      Punjab district boundaries (simplified) with population
  data_static/static_grid.npz      0.025 degree grid: district id per cell + people per cell (WorldPop 2020)

Needs internet and:  pip install numpy requests shapely rasterio
Downloads: geoBoundaries (Pakistan ADM1 + ADM2) and the WorldPop 2020 1 km population raster for Pakistan.

If a download is blocked, download the files yourself and pass them:
  python scripts/build_static_layers.py --adm1 adm1.geojson --adm2 adm2.geojson --pop-tif pak_ppp_2020_1km_Aggregated.tif
"""
import argparse
import json
import sys
import tempfile
from pathlib import Path

import numpy as np
import requests

ROOT = Path(__file__).resolve().parent.parent
OUT_GEOJSON = ROOT / "docs" / "data" / "districts.geojson"
OUT_GRID = ROOT / "data_static" / "static_grid.npz"

# Fixed grid over Punjab (row 0 = north). 248 x 260 cells of 0.025 deg; build_surface.py shows it at 0.1 deg.
WEST, NORTH, STEP, NX, NY = 69.3, 34.1, 0.025, 248, 260
SIMPLIFY_DEG = 0.004

POP_URLS = [
    "https://data.worldpop.org/GIS/Population/Global_2000_2020_1km/2020/PAK/pak_ppp_2020_1km_Aggregated.tif",
    "https://data.worldpop.org/GIS/Population/Global_2000_2020_1km_UNadj/2020/PAK/pak_ppp_2020_1km_Aggregated_UNadj.tif",
]


def fetch_boundaries(level):
    """geoBoundaries API -> GeoJSON dict for Pakistan ADM1 / ADM2."""
    api = f"https://www.geoboundaries.org/api/current/gbOpen/PAK/{level}/"
    urls = []
    try:
        meta = requests.get(api, timeout=60).json()
        if isinstance(meta, list):
            meta = meta[0]
        urls += [meta.get("simplifiedGeometryGeoJSON"), meta.get("gjDownloadURL")]
    except Exception as e:
        print(f"  geoBoundaries API failed for {level}: {e}")
    urls.append(f"https://github.com/wmgeolab/geoBoundaries/raw/main/releaseData/gbOpen/PAK/{level}/"
                f"geoBoundaries-PAK-{level}_simplified.geojson")
    for url in [u for u in urls if u]:
        try:
            r = requests.get(url, timeout=180)
            r.raise_for_status()
            gj = r.json()
            if gj.get("features"):
                print(f"  {level}: {len(gj['features'])} features from {url}")
                return gj
        except Exception as e:
            print(f"  could not read {url}: {e}")
    raise SystemExit(f"Could not download {level} boundaries. Download them from geoboundaries.org and use --adm1/--adm2.")


def fetch_population_tif(dest_dir):
    for url in POP_URLS:
        try:
            print("  downloading", url)
            with requests.get(url, stream=True, timeout=300) as r:
                r.raise_for_status()
                path = Path(dest_dir) / "pop.tif"
                with open(path, "wb") as f:
                    for chunk in r.iter_content(1 << 20):
                        f.write(chunk)
            if path.stat().st_size > 1_000_000:
                print(f"  got {path.stat().st_size / 1e6:.1f} MB")
                return path
        except Exception as e:
            print("  failed:", e)
    raise SystemExit("Could not download the WorldPop raster. Download pak_ppp_2020_1km_Aggregated.tif from "
                     "worldpop.org and use --pop-tif.")


def round_coords(obj, nd=4):
    if isinstance(obj, (list, tuple)):
        return [round_coords(x, nd) for x in obj] if obj and isinstance(obj[0], (list, tuple)) else [round(float(x), nd) for x in obj]
    return obj


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--adm1")
    ap.add_argument("--adm2")
    ap.add_argument("--pop-tif")
    args = ap.parse_args()

    import rasterio
    from rasterio.enums import Resampling
    from rasterio.features import rasterize
    from rasterio.transform import from_origin
    from rasterio.warp import reproject
    from shapely.geometry import mapping, shape
    from shapely.ops import unary_union

    print("1/4 boundaries")
    adm1 = json.loads(Path(args.adm1).read_text(encoding="utf-8")) if args.adm1 else fetch_boundaries("ADM1")
    adm2 = json.loads(Path(args.adm2).read_text(encoding="utf-8")) if args.adm2 else fetch_boundaries("ADM2")

    names1 = [f["properties"].get("shapeName", "") for f in adm1["features"]]
    punjab_feats = [f for f in adm1["features"] if f["properties"].get("shapeName", "").strip().lower() == "punjab"]
    if not punjab_feats:
        raise SystemExit(f"No ADM1 feature called 'Punjab'. Found: {names1}")
    punjab = unary_union([shape(f["geometry"]) for f in punjab_feats]).buffer(0.01)

    districts = []
    for f in adm2["features"]:
        g = shape(f["geometry"])
        if g.is_valid is False:
            g = g.buffer(0)
        if punjab.contains(g.representative_point()):
            districts.append((f["properties"].get("shapeName", "").strip() or "Unnamed", g))
    districts.sort(key=lambda x: x[0])
    print(f"  {len(districts)} districts inside Punjab (Punjab has 36 districts; expect roughly 36 to 41)")
    if not 25 <= len(districts) <= 60:
        print("  WARNING: unexpected count. Check that ADM2 is districts and not tehsils.")
    dup = {n for n, _ in districts if [m for m, _ in districts].count(n) > 1}
    if dup:
        print("  WARNING: duplicate district names:", sorted(dup))

    print("2/4 grid cells per district")
    transform = from_origin(WEST, NORTH, STEP, STEP)
    dist_idx = rasterize([(g, i) for i, (_, g) in enumerate(districts)], out_shape=(NY, NX), transform=transform,
                         fill=-1, dtype="int16")
    print(f"  {(dist_idx >= 0).sum()} of {NX * NY} cells are inside Punjab")

    print("3/4 population")
    with tempfile.TemporaryDirectory() as tmp:
        tif = Path(args.pop_tif) if args.pop_tif else fetch_population_tif(tmp)
        with rasterio.open(tif) as src:
            nodata = src.nodata if src.nodata is not None else -99999.0
            pop = np.zeros((NY, NX), dtype="float32")
            reproject(source=rasterio.band(src, 1), destination=pop, dst_transform=transform, dst_crs="EPSG:4326",
                      src_nodata=nodata, dst_nodata=0, resampling=Resampling.sum)
    pop[pop < 0] = 0
    pop[dist_idx < 0] = 0
    total = float(pop.sum())
    print(f"  total population in Punjab cells: {total:,.0f} (official 2023 census is about 127.7 million)")
    if not 70e6 < total < 180e6:
        print("  WARNING: total looks off, check the population file and grid alignment.")

    print("4/4 writing files")
    feats = []
    for i, (name, g) in enumerate(districts):
        gs = g.simplify(SIMPLIFY_DEG, preserve_topology=True)
        geom = mapping(gs)
        geom = {"type": geom["type"], "coordinates": round_coords(geom["coordinates"])}
        feats.append({"type": "Feature", "properties": {"id": i, "name": name, "pop": int(round(float(pop[dist_idx == i].sum())))},
                      "geometry": geom})
    OUT_GEOJSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_GEOJSON.write_text(json.dumps({"type": "FeatureCollection", "features": feats}, separators=(",", ":")), encoding="utf-8")
    OUT_GRID.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(OUT_GRID, west=WEST, north=NORTH, step=STEP, nx=NX, ny=NY, dist_idx=dist_idx, pop=pop,
                        names_json=np.array(json.dumps([n for n, _ in districts])))
    print(f"  {OUT_GEOJSON} ({OUT_GEOJSON.stat().st_size / 1024:.0f} KB)")
    print(f"  {OUT_GRID} ({OUT_GRID.stat().st_size / 1024:.0f} KB)")
    print("\nDistrict population (WorldPop 2020):")
    for f in sorted(feats, key=lambda x: -x["properties"]["pop"])[:10]:
        print(f"  {f['properties']['name']:<25}{f['properties']['pop']:>12,}")
    print("\nDone. Commit docs/data/districts.geojson and data_static/static_grid.npz.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
