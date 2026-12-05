"""Archive of Sentinel-2 snow cover over Les Sybelles, by elevation band, slope and aspect (calibration input).

For every mostly-clear Sentinel-2 pass since autumn 2022 (the start of the snow model's past forcing), counts open-ground
pixels and snow-covered pixels in each terrain cell: 100 m elevation band x slope class (15, 30, 45 deg) x aspect (8).
The cells are the snow model's own classes (assets/js/snowpack.js: BANDS, SLOPES, ASPECTS), so the model's depth on a
cell can be compared directly with the share of the cell that is white. Read by scripts/calibrate-snowpack.mjs.

Free data, no account: Sentinel-2 L2A COGs (Element 84 Earth Search STAC), Copernicus GLO-30 DEM, ESA WorldCover 2021.
Snow = NDSI > 0.40 with green reflectance > 0.05 (lower than the daily map's 0.10, so that snow in the deep winter
shadow of north faces still counts), or scene class 11. Clouds and cloud shadows (scene classes 3, 8, 9, 10) are
left out. Forest, built-up land and water are left out (snow under trees is not seen).

Usage: python scripts/s2_snow_archive.py [cache_dir]   -> data/snow/s2-archive.json
Each pass is cached in cache_dir (default: .s2cache), so an interrupted run resumes where it stopped.
"""
import json, math, os, sys, datetime as dt
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import requests
import rasterio
from rasterio.warp import reproject, Resampling

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from update_snowcover import AOI, RES, STAC, grid, read_to_grid, scale_offset  # same grid as the daily map

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'data', 'snow', 's2-archive.json')
CACHE = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, '.s2cache')
FIRST = dt.date(2022, 11, 1)
SLOPES = [15, 30, 45]; NASP = 8; NCLS = 1 + len(SLOPES) * NASP  # model classes: flat + slope x aspect
BAND0 = 400


def terrain(T, w, h):
    def warp(url, res=Resampling.bilinear):
        out = np.zeros((h, w), np.float32)
        with rasterio.open(url) as s:
            reproject(rasterio.band(s, 1), out, dst_transform=T, dst_crs='EPSG:3857', resampling=res)
        return out
    dem = warp('https://copernicus-dem-30m.s3.amazonaws.com/Copernicus_DSM_COG_10_N45_00_E006_00_DEM/Copernicus_DSM_COG_10_N45_00_E006_00_DEM.tif')
    lc = warp('https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/ESA_WorldCover_10m_2021_v200_N45E006_Map.tif', Resampling.mode)
    g = RES * math.cos(math.radians((AOI[1] + AOI[3]) / 2))  # ground spacing of the Mercator grid
    dzdx = (np.roll(dem, -1, 1) - np.roll(dem, 1, 1)) / (2 * g); dzdy = (np.roll(dem, 1, 0) - np.roll(dem, -1, 0)) / (2 * g)
    slope = np.degrees(np.arctan(np.hypot(dzdx, dzdy))); aspect = (np.degrees(np.arctan2(-dzdx, -dzdy)) + 360) % 360
    si = np.full(slope.shape, -1); si[(slope >= 10) & (slope < 22.5)] = 0; si[(slope >= 22.5) & (slope < 37.5)] = 1; si[(slope >= 37.5) & (slope < 50)] = 2
    ai = np.floor(((aspect + 22.5) % 360) / 45).astype(int)
    bi = np.round((dem - BAND0) / 100).astype(int)
    ok = np.isin(lc, [30, 60, 70, 40]) & (si >= 0) & (dem > 1000)  # grassland, bare, snow/ice, cropland
    ok[:2, :] = ok[-2:, :] = False; ok[:, :2] = ok[:, -2:] = False
    cell = np.where(ok, bi * NCLS + 1 + si * NASP + ai, -1)
    return cell


def passes():
    out = {}; start = FIRST
    while start < dt.date.today():
        end = min(dt.date(start.year + (start.month == 12), start.month % 12 + 1, 1), dt.date.today())
        if start.month in (7, 8, 9):  # summer: no snow below the summits, not needed
            start = end; continue
        body = {'collections': ['sentinel-2-l2a'], 'bbox': list(AOI), 'datetime': f'{start}T00:00:00Z/{end}T00:00:00Z', 'limit': 200,
                'query': {'eo:cloud_cover': {'lt': 70}}}
        for it in requests.post(STAC, json=body, timeout=120).json().get('features', []):
            out.setdefault(it['properties']['datetime'][:10], []).append(it)
        start = end
    return out


def one(day, tiles, T, w, h, cell, ncell):
    path = os.path.join(CACHE, f'{day}.json')
    if os.path.exists(path):
        return json.load(open(path))
    tiles = sorted(tiles, key=lambda it: it['properties'].get('eo:cloud_cover', 100))
    scl = np.zeros((h, w), np.float32); owner = np.full((h, w), -1, np.int16)
    for k, it in enumerate(tiles):
        sc = read_to_grid(it['assets']['scl']['href'], T, w, h, Resampling.nearest)[0]
        fill = (scl == 0) & (sc > 0); scl[fill] = sc[fill]; owner[fill] = k
    use = cell >= 0
    clear = use & (scl > 0) & ~np.isin(scl, [3, 8, 9, 10])
    res = {'date': day, 'time': tiles[0]['properties']['datetime'], 'clear': round(float(clear.sum() / use.sum()), 3)}
    if res['clear'] >= 0.4:
        G = np.zeros((h, w), np.float32); S = np.zeros((h, w), np.float32)
        for k, it in enumerate(tiles):
            m = (owner == k) & clear
            if not m.any():
                continue
            a = it['assets']
            gs, go = scale_offset(a['green'], it); ss, so = scale_offset(a['swir16'], it)
            G[m] = (read_to_grid(a['green']['href'], T, w, h)[0] * gs + go)[m]
            S[m] = (read_to_grid(a['swir16']['href'], T, w, h)[0] * ss + so)[m]
        ndsi = (G - S) / np.maximum(G + S, 1e-6)
        snow = clear & (((ndsi > 0.40) & (G > 0.05)) | (scl == 11))
        n = np.bincount(cell[clear], minlength=ncell); s = np.bincount(cell[snow], minlength=ncell)
        keep = np.nonzero(n >= 30)[0]
        res.update(cells=keep.tolist(), n=n[keep].tolist(), snow=s[keep].tolist())
    json.dump(res, open(path, 'w'))
    return res


def main():
    os.makedirs(CACHE, exist_ok=True)
    T, w, h = grid()
    cell = terrain(T, w, h); ncell = int(cell.max()) + 1
    P = passes(); print(len(P), 'passes')
    done = []
    with ThreadPoolExecutor(6) as ex:
        futs = {d: ex.submit(one, d, P[d], T, w, h, cell, ncell) for d in sorted(P)}
        for d, f in futs.items():
            try:
                r = f.result(); done.append(r); print(d, r['clear'], len(r.get('cells', [])), flush=True)
            except Exception as e:
                print(d, 'failed', e, flush=True)
    scenes = [r for r in sorted(done, key=lambda r: r['date']) if 'cells' in r]
    total = np.bincount(cell[cell >= 0], minlength=ncell)
    out = {'generated': dt.datetime.utcnow().isoformat() + 'Z', 'band0': BAND0, 'bandStep': 100, 'slopes': SLOPES, 'aspects': NASP, 'classes': NCLS,
           'note': 'cell = bandIndex * classes + class; class 0 = flat (unused), 1 + slopeIndex * 8 + aspectIndex (aspect sector k centred on 45k deg from north)',
           'cellPixels': {int(c): int(total[c]) for c in np.nonzero(total)[0]},
           'passesSearched': len(P), 'passesFailed': len(P) - len(done), 'scenes': scenes}
    json.dump(out, open(OUT, 'w'), separators=(',', ':'))
    print('wrote', OUT, len(scenes), 'scenes of', len(P), 'passes;', len(P) - len(done), 'failed')
    return 0 if len(done) == len(P) else 1


if __name__ == '__main__':
    sys.exit(main())
