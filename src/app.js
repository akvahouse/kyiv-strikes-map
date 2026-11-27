/* Обстріли Києва 2022–2026 — Google Maps + deck.gl page. No build step. */
(function () {
  'use strict';

  // ---------- Constants ----------
  const URLS = {
    incidents: '../data/incidents.json',
    geo: '../data/geo/kyiv_districts.geojson',
    districts: '../data/districts.json',
  };
  const KYIV = { lat: 50.45, lng: 30.52 };
  const KYIV_BOUNDS = { north: 50.8, south: 50.1, west: 29.95, east: 31.1 };
  const POINTS_MIN_ZOOM = 14;
  const YEARS = ['2022', '2023', '2024', '2025', '2026'];

  // Sequential yellow→red (ColorBrewer YlOrRd), shared by heat, choropleth and legend.
  const RAMP = [
    [255, 255, 178], [254, 217, 118], [254, 178, 76],
    [253, 141, 60], [240, 59, 32], [189, 0, 38],
  ];
  // Choropleth fill fades out as the user zooms in so the base map stays readable.
  const CHORO_FILL = { zoomLo: 11, zoomHi: 14, alphaLo: 0.30, alphaHi: 0.06 };
  const WEAPON_COLORS = {
    missile: [214, 48, 49],
    drone: [240, 165, 0],
    other: [128, 128, 128],
  };
  const OUTCOME_STROKE = {
    hit: [33, 33, 33],
    debris: [255, 255, 255],
    unknown: [160, 160, 160],
  };

  const WEAPON_LABEL = { missile: 'ракета', drone: 'дрон', mixed: 'змішана атака', unknown: 'невідомо' };
  const OUTCOME_LABEL = { hit: 'влучання', debris: 'уламки', unknown: 'невідомо' };
  const SOURCE_KIND_LABEL = { official: 'офіційні', media: 'медіа', aggregator: 'агрегатори' };
  const PRECISION_LABEL = { address: 'адреса', neighborhood: 'вулиця / мікрорайон', district: 'район' };
  const METRIC_LABEL = { index: 'індекс (ранг щільності на км² і на мешканця)', count: 'кількість випадків', per_km2: 'випадків на км²', per_100k: 'випадків на 100 тис. мешканців' };

  // Google "night" style for dark mode (roadmap only; satellite tiles are unaffected).
  const DARK_STYLE = [
    { elementType: 'geometry', stylers: [{ color: '#242f3e' }] },
    { elementType: 'labels.text.stroke', stylers: [{ color: '#242f3e' }] },
    { elementType: 'labels.text.fill', stylers: [{ color: '#746855' }] },
    { featureType: 'administrative.locality', elementType: 'labels.text.fill', stylers: [{ color: '#d59563' }] },
    { featureType: 'poi', elementType: 'labels.text.fill', stylers: [{ color: '#d59563' }] },
    { featureType: 'poi.park', elementType: 'geometry', stylers: [{ color: '#263c3f' }] },
    { featureType: 'poi.park', elementType: 'labels.text.fill', stylers: [{ color: '#6b9a76' }] },
    { featureType: 'road', elementType: 'geometry', stylers: [{ color: '#38414e' }] },
    { featureType: 'road', elementType: 'geometry.stroke', stylers: [{ color: '#212a37' }] },
    { featureType: 'road', elementType: 'labels.text.fill', stylers: [{ color: '#9ca5b3' }] },
    { featureType: 'road.highway', elementType: 'geometry', stylers: [{ color: '#746855' }] },
    { featureType: 'road.highway', elementType: 'geometry.stroke', stylers: [{ color: '#1f2835' }] },
    { featureType: 'road.highway', elementType: 'labels.text.fill', stylers: [{ color: '#f3d19c' }] },
    { featureType: 'transit', elementType: 'geometry', stylers: [{ color: '#2f3948' }] },
    { featureType: 'transit.station', elementType: 'labels.text.fill', stylers: [{ color: '#d59563' }] },
    { featureType: 'water', elementType: 'geometry', stylers: [{ color: '#17263c' }] },
    { featureType: 'water', elementType: 'labels.text.fill', stylers: [{ color: '#515c6d' }] },
    { featureType: 'water', elementType: 'labels.text.stroke', stylers: [{ color: '#17263c' }] },
  ];

  // ---------- State ----------
  const state = {
    metric: 'index',
    years: new Set(YEARS),
    weapons: new Set(['missile', 'drone', 'other']),
    outcomes: new Set(['hit', 'debris']),
    confirmed: new Set(['confirmed', 'unconfirmed']),
    layers: { heat: true, districts: true, points: true },
    zoom: 11,
  };

  let incidents = [];
  let districtInfo = [];      // [{name, area_km2, population}]
  let geo = null;             // FeatureCollection
  let generated = '';
  let dataReady = false;

  let filtered = [];          // incidents passing filters
  let located = [];           // filtered with lat/lon
  let stats = new Map();      // name → {count, hits, debris, killed, injured, per_km2, per_100k}
  let metricMax = 0;
  let statsVersion = 0;

  let map = null;
  let overlay = null;
  let infoWindow = null;

  const darkQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  const mobileQuery = window.matchMedia ? window.matchMedia('(max-width: 767.98px)') : null;

  const $ = (sel) => document.querySelector(sel);

  // ---------- Helpers ----------
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function safeUrl(u) {
    try {
      const url = new URL(String(u));
      return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null;
    } catch (e) {
      return null;
    }
  }

  function fmtDate(iso) {
    if (!iso) return '—';
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
    return m ? `${m[3]}.${m[2]}.${m[1]}` : String(iso);
  }

  // Build timestamp (ISO with offset) shown as the calendar date in Kyiv.
  function fmtGenerated(iso) {
    if (!iso) return '—';
    const d = new Date(iso);
    if (isNaN(d)) return fmtDate(String(iso).slice(0, 10));
    try {
      return new Intl.DateTimeFormat('uk-UA', { timeZone: 'Europe/Kyiv', day: '2-digit', month: '2-digit', year: 'numeric' }).format(d);
    } catch (e) {
      return fmtDate(String(iso).slice(0, 10));
    }
  }

  // Ukrainian plural: 1 випадок, 2 випадки, 5 випадків
  function plural(n, one, few, many) {
    const n10 = n % 10, n100 = n % 100;
    if (n10 === 1 && n100 !== 11) return one;
    if (n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14)) return few;
    return many;
  }

  function fmtNum(v, metric) {
    if (metric === 'index') return (Math.round(v * 10) / 10).toLocaleString('uk-UA', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
    if (metric === 'count') return Math.round(v).toLocaleString('uk-UA');
    if (!v) return '0';
    if (v < 1) return v.toLocaleString('uk-UA', { maximumSignificantDigits: 2 });
    const digits = metric === 'per_km2' ? 2 : 1;
    return v.toLocaleString('uk-UA', { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function weaponGroup(w) {
    return w === 'missile' || w === 'drone' ? w : 'other';
  }

  // Missing `confirmed` counts as confirmed (records built before source kinds existed).
  function isConfirmed(i) {
    return i.confirmed !== false;
  }

  function hasCoords(i) {
    return typeof i.lat === 'number' && typeof i.lon === 'number' && isFinite(i.lat) && isFinite(i.lon);
  }

  function rampColor(t) {
    const x = Math.max(0, Math.min(1, t)) * (RAMP.length - 1);
    const i = Math.min(RAMP.length - 2, Math.floor(x));
    const f = x - i;
    const a = RAMP[i], b = RAMP[i + 1];
    return [0, 1, 2].map((k) => Math.round(a[k] + (b[k] - a[k]) * f));
  }

  // 0..1 position of a district value on the choropleth scale (index scale starts at rank 1).
  function metricShare(v) {
    if (state.metric === 'index') return metricMax > 1 ? (v - 1) / (metricMax - 1) : 0;
    return metricMax > 0 ? v / metricMax : 0;
  }

  function heatWeight(i) {
    const base = i.outcome === 'hit' ? 1 : i.outcome === 'debris' ? 0.6 : 0.8;
    const cas = (Number(i.killed) || 0) + (Number(i.injured) || 0);
    return (base + Math.min(0.5, cas * 0.05)) * (isConfirmed(i) ? 1 : 0.5);
  }

  // Large kernel at city zoom so the field reads as continuous; tighter as the user zooms in.
  // Stops: z≤11 → 45 px, 12 → 35, 13 → 28, ≥14 → 22 (linear in between).
  const HEAT_RADIUS_STOPS = [[11, 45], [12, 35], [13, 28], [14, 22]];
  function heatRadius(zoom) {
    const st = HEAT_RADIUS_STOPS;
    if (zoom <= st[0][0]) return st[0][1];
    for (let k = 1; k < st.length; k++) {
      if (zoom <= st[k][0]) {
        const [z0, r0] = st[k - 1], [z1, r1] = st[k];
        return Math.round(r0 + ((r1 - r0) * (zoom - z0)) / (z1 - z0));
      }
    }
    return st[st.length - 1][1];
  }

  function choroAlpha(zoom) {
    const c = CHORO_FILL;
    const t = Math.max(0, Math.min(1, (zoom - c.zoomLo) / (c.zoomHi - c.zoomLo)));
    return Math.round((c.alphaLo + (c.alphaHi - c.alphaLo) * t) * 255);
  }

  // Ascending ranks (lowest value = 1); ties share the average of their positions.
  function assignRanks(rows, key, out) {
    const sorted = [...rows].sort((a, b) => a[key] - b[key]);
    let k = 0;
    while (k < sorted.length) {
      let j = k;
      while (j + 1 < sorted.length && sorted[j + 1][key] === sorted[k][key]) j++;
      const r = (k + j) / 2 + 1;
      for (let q = k; q <= j; q++) sorted[q][out] = r;
      k = j + 1;
    }
  }

  // ---------- Data ----------
  async function fetchJson(url) {
    const r = await fetch(url, { cache: 'no-cache' });
    if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
    return r.json();
  }

  async function loadData() {
    try {
      const [inc, g, d] = await Promise.all([fetchJson(URLS.incidents), fetchJson(URLS.geo), fetchJson(URLS.districts)]);
      incidents = Array.isArray(inc.incidents) ? inc.incidents : [];
      generated = inc.generated || '';
      geo = g;
      districtInfo = Array.isArray(d) ? d : [];
      dataReady = true;
      recompute();
    } catch (err) {
      $('#summary').textContent = 'Не вдалося завантажити дані. Запустіть python scripts/build_data.py і відкрийте сторінку через python -m http.server.';
      console.warn('Data load failed:', err);
    }
  }

  function passes(i) {
    const year = String(i.date || '').slice(0, 4);
    if (!state.years.has(year)) return false;
    if (!state.weapons.has(weaponGroup(i.weapon))) return false;
    if (!state.confirmed.has(isConfirmed(i) ? 'confirmed' : 'unconfirmed')) return false;
    if (i.outcome === 'hit' || i.outcome === 'debris') return state.outcomes.has(i.outcome);
    // Unknown outcome: shown only while the outcome filter is not restricting (both boxes on).
    return state.outcomes.has('hit') && state.outcomes.has('debris');
  }

  function recompute() {
    if (!dataReady) return;
    filtered = incidents.filter(passes);
    located = filtered.filter(hasCoords);

    stats = new Map();
    for (const d of districtInfo) {
      stats.set(d.name, { name: d.name, area: d.area_km2, pop: d.population, count: 0, hits: 0, debris: 0, killed: 0, injured: 0 });
    }
    let unassigned = 0;
    for (const i of filtered) {
      const s = i.district ? stats.get(i.district) : null;
      if (!s) { unassigned++; continue; }
      s.count++;
      if (i.outcome === 'hit') s.hits++;
      if (i.outcome === 'debris') s.debris++;
      s.killed += Number(i.killed) || 0;
      s.injured += Number(i.injured) || 0;
    }
    for (const s of stats.values()) {
      s.per_km2 = s.area > 0 ? s.count / s.area : 0;
      s.per_100k = s.pop > 0 ? (s.count / s.pop) * 1e5 : 0;
    }
    // Index: mean of the district's ranks by per_km2 and per_100k (1 = lowest density).
    const rows = [...stats.values()];
    assignRanks(rows, 'per_km2', 'rank_km2');
    assignRanks(rows, 'per_100k', 'rank_100k');
    for (const s of rows) s.index = (s.rank_km2 + s.rank_100k) / 2;
    metricMax = Math.max(0, ...[...stats.values()].map((s) => s[state.metric]));
    statsVersion++;

    renderSummary();
    renderRanking(unassigned);
    renderLegend();
    updateLayers();
  }

  // ---------- Panel ----------
  function renderSummary() {
    const n = filtered.length;
    const locs = new Set(located.map((i) => `${i.lat.toFixed(4)},${i.lon.toFixed(4)}`)).size;
    const genDate = fmtGenerated(generated);
    $('#summary').textContent =
      `${n.toLocaleString('uk-UA')} ${plural(n, 'випадок', 'випадки', 'випадків')} ` +
      `у ${locs.toLocaleString('uk-UA')} ${plural(locs, 'локації', 'локаціях', 'локаціях')} · дані на ${genDate}`;
  }

  function renderRanking(unassigned) {
    const m = state.metric;
    const rows = [...stats.values()].sort((a, b) => a[m] - b[m] || a.name.localeCompare(b.name, 'uk'));
    const ol = $('#ranking');
    ol.textContent = '';
    rows.forEach((s, idx) => {
      const li = document.createElement('li');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'rank-btn';
      btn.title = 'Показати район на карті';
      const pct = metricMax > 0 ? (s[m] / metricMax) * 100 : 0;
      btn.innerHTML =
        `<span class="rank-n">${idx + 1}</span>` +
        `<span class="rank-name">${esc(s.name)}</span>` +
        `<span class="rank-val">${fmtNum(s[m], m)}</span>` +
        `<span class="rank-track"><span class="rank-bar" style="width:${pct.toFixed(1)}%"></span></span>`;
      btn.addEventListener('click', () => zoomToDistrict(s.name));
      li.appendChild(btn);
      ol.appendChild(li);
    });
    const note = $('#ranking-note');
    if (unassigned > 0) {
      note.hidden = false;
      note.textContent = `${unassigned} ${plural(unassigned, 'випадок', 'випадки', 'випадків')} без визначеного району не входять до рейтингу.`;
    } else {
      note.hidden = true;
    }
  }

  function renderLegend() {
    const legend = $('#legend');
    if (!map) { legend.hidden = true; return; }
    const pointsShown = state.layers.points && state.zoom >= POINTS_MIN_ZOOM;
    const any = state.layers.heat || state.layers.districts || pointsShown;
    legend.hidden = !any;
    $('#legend-heat').hidden = !state.layers.heat;
    $('#legend-districts').hidden = !state.layers.districts;
    $('#legend-points').hidden = !pointsShown;
    $('#legend-districts-title').textContent = 'Райони: ' + METRIC_LABEL[state.metric];
    $('#legend-districts-min').textContent = state.metric === 'index' ? fmtNum(1, 'index') : '0';
    $('#legend-districts-max').textContent = fmtNum(metricMax, state.metric);
  }

  function bindControls() {
    document.querySelectorAll('input[name="metric"]').forEach((el) => {
      el.addEventListener('change', () => {
        if (el.checked) { state.metric = el.value; recompute(); }
      });
    });
    const bindSet = (rootSel, set) => {
      document.querySelectorAll(`${rootSel} input[type="checkbox"]`).forEach((el) => {
        el.addEventListener('change', () => {
          if (el.checked) set.add(el.value); else set.delete(el.value);
          recompute();
        });
      });
    };
    bindSet('#filter-years', state.years);
    bindSet('#filter-weapons', state.weapons);
    bindSet('#filter-outcomes', state.outcomes);
    bindSet('#filter-confirmed', state.confirmed);
    document.querySelectorAll('#layer-toggles input[type="checkbox"]').forEach((el) => {
      el.addEventListener('change', () => {
        state.layers[el.value] = el.checked;
        renderLegend();
        updateLayers();
      });
    });

    const panel = $('#panel');
    const toggle = $('#sheet-toggle');
    toggle.addEventListener('click', () => setSheet(!panel.classList.contains('open')));
  }

  function setSheet(open) {
    $('#panel').classList.toggle('open', open);
    $('#sheet-toggle').setAttribute('aria-expanded', String(open));
  }

  // ---------- Map ----------
  function districtBounds(name) {
    if (!geo) return null;
    const f = geo.features.find((x) => x.properties && x.properties.name === name);
    if (!f) return null;
    let n = -90, s = 90, e = -180, w = 180;
    const walk = (c) => {
      if (typeof c[0] === 'number') {
        if (c[1] > n) n = c[1];
        if (c[1] < s) s = c[1];
        if (c[0] > e) e = c[0];
        if (c[0] < w) w = c[0];
      } else c.forEach(walk);
    };
    walk(f.geometry.coordinates);
    return { north: n, south: s, east: e, west: w };
  }

  function zoomToDistrict(name) {
    if (!map) return;
    const b = districtBounds(name);
    if (!b) return;
    if (mobileQuery && mobileQuery.matches) setSheet(false);
    map.fitBounds(b, 24);
  }

  function districtTooltip(name) {
    const s = stats.get(name);
    if (!s) return `<b>${esc(name)}</b>`;
    return (
      `<b>${esc(name)}</b><br>` +
      `Випадків: ${s.count} (влучань ${s.hits}, уламків ${s.debris})<br>` +
      `На км²: ${fmtNum(s.per_km2, 'per_km2')} · на 100 тис.: ${fmtNum(s.per_100k, 'per_100k')}<br>` +
      `Загиблі / поранені: ${s.killed} / ${s.injured}<br>` +
      `<span style="opacity:.7">Площа ${Number(s.area).toLocaleString('uk-UA')} км², населення ${Number(s.pop).toLocaleString('uk-UA')}</span>`
    );
  }

  function buildLayers() {
    const layers = [];
    const deckNs = window.deck;

    if (state.layers.districts && geo) {
      const fillAlpha = choroAlpha(state.zoom);
      const strong = state.zoom >= CHORO_FILL.zoomHi;
      const lineAlpha = strong ? 210 : 170;
      const lineWidth = strong ? 1.5 : 1;
      layers.push(new deckNs.GeoJsonLayer({
        id: 'districts',
        data: geo,
        pickable: true,
        stroked: true,
        filled: true,
        getFillColor: (f) => {
          const s = stats.get(f.properties.name);
          const v = s ? s[state.metric] : 0;
          const c = rampColor(metricShare(v));
          return [c[0], c[1], c[2], fillAlpha];
        },
        getLineColor: darkQuery && darkQuery.matches ? [230, 230, 230, lineAlpha] : [80, 80, 80, lineAlpha],
        lineWidthUnits: 'pixels',
        getLineWidth: lineWidth,
        autoHighlight: true,
        highlightColor: [255, 255, 255, 50],
        updateTriggers: {
          getFillColor: [statsVersion, state.metric, fillAlpha],
          getLineColor: [darkQuery && darkQuery.matches, lineAlpha],
          getLineWidth: [lineWidth],
        },
      }));
    }

    if (state.layers.heat && located.length > 0) {
      layers.push(new deckNs.HeatmapLayer({
        id: 'heat',
        data: located,
        getPosition: (i) => [i.lon, i.lat],
        getWeight: heatWeight,
        radiusPixels: heatRadius(state.zoom),
        intensity: state.zoom <= 12 ? 1.6 : 1.2,
        threshold: 0.02,
        colorRange: RAMP,
        aggregation: 'SUM',
        updateTriggers: { getWeight: statsVersion },
      }));
    }

    if (state.layers.points && state.zoom >= POINTS_MIN_ZOOM && located.length > 0) {
      layers.push(new deckNs.ScatterplotLayer({
        id: 'points',
        data: located,
        pickable: true,
        stroked: true,
        filled: true,
        radiusUnits: 'pixels',
        getRadius: 7,
        lineWidthUnits: 'pixels',
        getLineWidth: 2,
        getPosition: (i) => [i.lon, i.lat],
        // Unconfirmed (aggregator-only) incidents are hollow: no fill, ring in the weapon colour.
        getFillColor: (i) => {
          const c = WEAPON_COLORS[weaponGroup(i.weapon)];
          return isConfirmed(i) ? c : [c[0], c[1], c[2], 0];
        },
        getLineColor: (i) => (isConfirmed(i)
          ? OUTCOME_STROKE[i.outcome] || OUTCOME_STROKE.unknown
          : WEAPON_COLORS[weaponGroup(i.weapon)]),
        autoHighlight: true,
        highlightColor: [255, 255, 255, 90],
        updateTriggers: { getFillColor: statsVersion, getLineColor: statsVersion },
      }));
    }
    return layers;
  }

  function updateLayers() {
    if (!overlay || !dataReady) return;
    overlay.setProps({ layers: buildLayers() });
  }

  function infoHtml(i) {
    const cas = (v) => (v == null ? 'невідомо' : String(v));
    const links = (i.sources || [])
      .map((u, k) => {
        const href = safeUrl(u);
        if (!href) return '';
        let host = href;
        try { host = new URL(href).hostname.replace(/^www\./, ''); } catch (e) { /* keep href */ }
        return `<li><a href="${esc(href)}" target="_blank" rel="noopener">${esc(host)}${(i.sources.length > 1) ? ` (${k + 1})` : ''}</a></li>`;
      })
      .join('');
    const kinds = new Set(Array.isArray(i.source_kinds) ? i.source_kinds : []);
    const kindText = ['official', 'media', 'aggregator'].filter((k) => kinds.has(k)).map((k) => SOURCE_KIND_LABEL[k]).join(' / ');
    const unconfirmedNote = isConfirmed(i) ? '' : '<span class="iw-muted">Лише з Telegram-агрегаторів, не підтверджено офіційно</span>';
    const kindRow = kindText || unconfirmedNote
      ? `<dt>Джерела</dt><dd>${esc(kindText || '—')}${unconfirmedNote ? `<br>${unconfirmedNote}` : ''}</dd>`
      : '';
    return (
      `<div class="iw">` +
      `<div class="iw-date">${esc(fmtDate(i.date))}</div>` +
      `<dl>` +
      `<dt>Зброя</dt><dd>${esc(WEAPON_LABEL[i.weapon] || i.weapon || 'невідомо')}</dd>` +
      `<dt>Наслідок</dt><dd>${esc(OUTCOME_LABEL[i.outcome] || i.outcome || 'невідомо')}</dd>` +
      `<dt>Місце</dt><dd>${esc(i.place || '—')}${i.district ? `<br><span style="color:#6b6b66">${esc(i.district)} район</span>` : ''}</dd>` +
      `<dt>Загиблі</dt><dd>${esc(cas(i.killed))}</dd>` +
      `<dt>Поранені</dt><dd>${esc(cas(i.injured))}</dd>` +
      `<dt>Точність</dt><dd>${esc(PRECISION_LABEL[i.geo_precision] || i.geo_precision || '—')}</dd>` +
      kindRow +
      `</dl>` +
      (links ? `<div>Джерела:</div><ul class="iw-sources">${links}</ul>` : '') +
      `</div>`
    );
  }

  function onDeckClick(info) {
    // A click on empty map or on a district closes the open card.
    if (!info || !info.layer || !info.object || info.layer.id !== 'points') {
      if (infoWindow) infoWindow.close();
      return;
    }
    if (info.layer.id === 'points') {
      const i = info.object;
      infoWindow.setContent(infoHtml(i));
      infoWindow.setPosition({ lat: i.lat, lng: i.lon });
      infoWindow.open({ map });
    }
  }

  function getTooltip(info) {
    if (!info || !info.object || !info.layer || info.layer.id !== 'districts') return null;
    return {
      html: districtTooltip(info.object.properties.name),
      className: 'deck-tip',
      style: {
        backgroundColor: 'var(--surface)',
        color: 'var(--text)',
        border: '1px solid var(--border)',
        borderRadius: '6px',
        boxShadow: 'var(--shadow)',
        padding: '8px 10px',
        maxWidth: '260px',
      },
    };
  }

  function keyFromConfig() {
    const k = typeof window.GMAPS_KEY === 'string' ? window.GMAPS_KEY.trim() : '';
    if (!k || /PASTE|YOUR_KEY|ваш_ключ/i.test(k) || k.length < 20) return null;
    return k;
  }

  function showKeyCard(reason) {
    const card = $('#key-card');
    card.hidden = false;
    const r = $('#key-card-reason');
    if (reason) { r.hidden = false; r.textContent = reason; } else { r.hidden = true; }
    $('#legend').hidden = true;
  }

  function loadGoogleMaps(key) {
    return new Promise((resolve, reject) => {
      const cb = '__kyivMapsReady';
      window[cb] = () => { delete window[cb]; resolve(); };
      const params = new URLSearchParams({
        key,
        v: 'quarterly',
        loading: 'async',
        language: 'uk',
        region: 'UA',
        callback: cb,
      });
      const s = document.createElement('script');
      s.src = `https://maps.googleapis.com/maps/api/js?${params}`;
      s.async = true;
      s.onerror = () => reject(new Error('Google Maps script failed to load'));
      document.head.appendChild(s);
    });
  }

  async function initMap() {
    const key = keyFromConfig();
    if (!key) { showKeyCard(null); return; }
    if (!window.deck || !window.deck.GoogleMapsOverlay) {
      showKeyCard('Не вдалося завантажити бібліотеку deck.gl з unpkg.com. Перевірте підключення до інтернету.');
      return;
    }
    // Google calls this global when the key is rejected (wrong key, referrer or disabled API).
    window.gm_authFailure = () => {
      const el = document.getElementById('map');
      if (el) el.style.visibility = 'hidden';
      showKeyCard('Google відхилив ключ із src/config.js. Перевірте, що увімкнено Maps JavaScript API, а обмеження HTTP referrer містить ' + location.origin + '/*. Після зміни обмежень Google застосовує їх до 5 хвилин.');
    };
    try {
      await loadGoogleMaps(key);
      const { Map, InfoWindow } = await google.maps.importLibrary('maps');
      map = new Map(document.getElementById('map'), {
        center: KYIV,
        zoom: 11,
        minZoom: 9,
        maxZoom: 19,
        mapTypeId: 'roadmap',
        mapTypeControl: true,
        mapTypeControlOptions: {
          mapTypeIds: ['roadmap', 'satellite', 'hybrid'],
          position: google.maps.ControlPosition.TOP_LEFT,
        },
        streetViewControl: false,
        fullscreenControl: false,
        clickableIcons: false,
        gestureHandling: 'greedy',
        styles: darkQuery && darkQuery.matches ? DARK_STYLE : null,
        restriction: { latLngBounds: KYIV_BOUNDS, strictBounds: false },
      });
      infoWindow = new InfoWindow({ maxWidth: 300 });
      document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && infoWindow) infoWindow.close(); });

      overlay = new window.deck.GoogleMapsOverlay({
        interleaved: false, // raster map without mapId → overlaid canvas
        layers: [],
        onClick: onDeckClick,
        getTooltip,
      });
      overlay.setMap(map);

      map.addListener('zoom_changed', () => {
        const z = map.getZoom();
        if (typeof z !== 'number') return;
        const prev = state.zoom;
        state.zoom = z;
        const crossed = (prev >= POINTS_MIN_ZOOM) !== (z >= POINTS_MIN_ZOOM);
        if (crossed) renderLegend();
        updateLayers();
      });

      if (darkQuery) {
        const onScheme = () => {
          map.setOptions({ styles: darkQuery.matches ? DARK_STYLE : null });
          updateLayers();
        };
        if (darkQuery.addEventListener) darkQuery.addEventListener('change', onScheme);
        else if (darkQuery.addListener) darkQuery.addListener(onScheme);
      }

      // Fallback for a rejected key when Google does not call gm_authFailure: no tiles after 12 s.
      const tileTimer = setTimeout(() => {
        if (!$('#key-card').hidden) return; // gm_authFailure already explained it
        showKeyCard('Карта не завантажилась за 12 секунд. Можливо, ключ у src/config.js недійсний або для нього не ввімкнено Maps JavaScript API (див. консоль браузера).');
      }, 12000);
      google.maps.event.addListenerOnce(map, 'tilesloaded', () => {
        clearTimeout(tileTimer);
        const el = document.getElementById('map');
        if (el.style.visibility !== 'hidden') { $('#key-card').hidden = true; renderLegend(); }
      });

      renderLegend();
      updateLayers();
    } catch (err) {
      console.warn('Map init failed:', err);
      showKeyCard('Не вдалося завантажити Google Maps. Перевірте підключення до інтернету та ключ у src/config.js.');
    }
  }

  // ---------- Boot ----------
  bindControls();
  loadData();
  initMap();
})();
