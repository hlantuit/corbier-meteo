// Validation of the snowpack model (assets/js/snowpack.js, constants from data/snowcal.json) against Sentinel-2 snow cover.
//
// Observations: data/snow/s2-archive.json (scripts/s2_snow_archive.py): on every mostly-clear Sentinel-2 pass since
//   November 2022, the snow-covered share of open ground in each 100 m band x slope (15/30/45°) x aspect (8) cell.
// Model: the same past forcing as the page (Open-Meteo historical forecasts at Le Corbier), run from 1 October of
//   each winter, free (no re-anchoring on stations), for each cell's band, slope and aspect. The modelled depth h (cm)
//   is turned into a snow-covered share with tanh(h / 10 cm) (snow patchiness within a cell).
// Output: data/snow/s2-validation.json: per winter and in all, the RMSE of the share, the bias, and the mean share of
//   sunny (SE-S-SW) and shady (NW-N-NE) cells in bands near the snow line (observed band mean 10-90 %), observed vs model.
import fs from 'node:fs';
import * as D from '../assets/js/data.js';
import * as SP from '../assets/js/snowpack.js';

const log = (...a) => console.log('[s2val]', ...a);
const HOUR = 3600e3, DAY = 24 * HOUR, H0 = 10, MIN_PIXELS = 50;
const S2 = JSON.parse(fs.readFileSync('data/snow/s2-archive.json', 'utf8'));
const cal = JSON.parse(fs.readFileSync('data/snowcal.json', 'utf8'));
if (cal.used && cal.params) SP.setParams(cal.params);
const par = SP.P;

const winters = [...new Set(S2.scenes.map(s => { const d = new Date(s.time); return d.getUTCMonth() >= 9 ? d.getUTCFullYear() : d.getUTCFullYear() - 1; }))];
const all = []; const perWinter = [];
for (const y of winters) {
  const start = Date.UTC(y, 9, 1), end = Math.min(Date.UTC(y + 1, 5, 30), Date.now() - DAY);
  let hist = null;
  for (let a = 0; a < 3 && !hist; a++) { try { hist = await D.fetchHistory(start, end); } catch (e) { log('history retry', e.message); await new Promise(r => setTimeout(r, 20e3)); } }
  if (!hist) throw new Error(`no forcing for ${y}-${y + 1}`);
  const first = hist.t.findIndex(v => v !== null);
  if (first > 0) for (const k of ['time', 't', 'rh', 'p']) hist[k] = hist[k].slice(first);
  const t0 = hist.time[0], t1 = hist.time[hist.time.length - 1];
  // cells grouped by band and class: Map(hourIndex -> observation)
  const bands = new Map(); let nScenes = 0;
  for (const sc of S2.scenes) {
    const t = Date.parse(sc.time); if (t < t0 || t > t1) continue; nScenes++;
    const i = Math.round((t - t0) / HOUR);
    sc.cells.forEach((cell, j) => {
      const n = sc.n[j]; if (n < MIN_PIXELS) return;
      const bi = Math.floor(cell / S2.classes), c = cell % S2.classes; if (c === 0) return;
      const z = S2.band0 + S2.bandStep * bi;
      const si = Math.floor((c - 1) / S2.aspects), ai = (c - 1) % S2.aspects;
      if (!bands.has(z)) bands.set(z, new Map());
      const B = bands.get(z);
      if (!B.has(c)) B.set(c, { s: S2.slopes[si], a: ai * 45, obs: new Map() });
      B.get(c).obs.set(i, { f: sc.snow[j] / n, w: Math.min(n, 400) / 400 });
    });
  }
  const pairs = [];
  for (const [z, B] of bands) {
    const ph = SP.pastPhase(hist, z, par.dT);
    for (const C of B.values()) {
      SP.runPast(hist, ph, par.k, t1, (i, st) => {
        const o = C.obs.get(i); if (o) pairs.push({ w: y, i, z, a: C.a, obs: o.f, mod: Math.tanh(st.h / H0), wt: o.w });
      }, SP.siteMeltScale(C.s, C.a));
    }
  }
  all.push(...pairs);
  perWinter.push({ winter: `${y}-${String(y + 1).slice(2)}`, scenes: nScenes, ...stats(pairs) });
  log(JSON.stringify(perWinter[perWinter.length - 1]));
}

function stats(ps) {
  let se = 0, b = 0, w = 0;
  for (const p of ps) { se += p.wt * (p.mod - p.obs) ** 2; b += p.wt * (p.mod - p.obs); w += p.wt; }
  const byBand = new Map();
  for (const p of ps) { const k = `${p.w}/${p.i}/${p.z}`; if (!byBand.has(k)) byBand.set(k, []); byBand.get(k).push(p); }
  const acc = { so: 0, sm: 0, sn: 0, ho: 0, hm: 0, hn: 0 };
  for (const g of byBand.values()) {
    const m = g.reduce((a, p) => a + p.obs * p.wt, 0) / g.reduce((a, p) => a + p.wt, 0);
    if (m < 0.1 || m > 0.9) continue;
    for (const p of g) {
      if ([135, 180, 225].includes(p.a)) { acc.so += p.obs * p.wt; acc.sm += p.mod * p.wt; acc.sn += p.wt; }
      if ([315, 0, 45].includes(p.a)) { acc.ho += p.obs * p.wt; acc.hm += p.mod * p.wt; acc.hn += p.wt; }
    }
  }
  const r = x => +(100 * x).toFixed(1);
  return {
    cellValues: ps.length, rmsePct: r(Math.sqrt(se / w)), biasPct: r(b / w),
    nearSnowLine: acc.sn && acc.hn ? { sunnyObs: r(acc.so / acc.sn), sunnyModel: r(acc.sm / acc.sn), shadyObs: r(acc.ho / acc.hn), shadyModel: r(acc.hm / acc.hn) } : null,
  };
}

const out = {
  generated: new Date().toISOString(),
  model: 'assets/js/snowpack.js with data/snowcal.json constants, free run (no re-anchoring on stations)',
  params: { ...par },
  coverFromDepth: `tanh(h / ${H0} cm)`,
  observations: `data/snow/s2-archive.json: ${S2.scenes.length} Sentinel-2 passes, open ground, cells of at least ${MIN_PIXELS} clear pixels`,
  all: stats(all), winters: perWinter,
  note: 'rmsePct, biasPct: snow-covered share of band x slope x aspect cells, percentage points (bias > 0: model too snowy). nearSnowLine: mean share (%) of sunny (SE-S-SW) and shady (NW-N-NE) cells in bands whose observed mean is 10-90 %.',
};
fs.writeFileSync('data/snow/s2-validation.json', JSON.stringify(out, null, 1));
log('all:', JSON.stringify(out.all));
