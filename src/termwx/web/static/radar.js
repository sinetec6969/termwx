// termwx radar page: one NEXRAD site's Level 3 scans, drawn in the browser with WebGL on a
// MapLibre map, with the IEM mosaic beyond the site's range, warnings/watches/TFRs, SPC outlook and
// discussions, storm reports, and tap-to-read.
//
// Loaded on demand by app.js (only on the Radar page, only with WebGL2). The server sends
// each scan as raw gate levels on a fixed 0.5° azimuth grid plus a 256-color palette
// (see web/radar.py encode_scan); one mesh per site covers every frame, and the fragment
// shader looks each pixel's gate up in the scan texture and colors it through the palette.

import { AttributionControl, Map as MlMap, Marker } from "./vendor/maplibre-gl.mjs";

const VERSION = (window.TERMWX && window.TERMWX.version) || "dev";
const EARTH_M = 6371000;
const KM_PER_MI = 1.609344;
const MESH_AZ = 360; // 1° sectors; the texture lookup keeps the 0.5° detail
const MESH_RANGE = 48; // samples along each sector
const MESH_REACH_M = 470000;
const SITE_REACH_M = 460000; // a site this far from home is a deliberate look elsewhere
const TICK_MS = 650;
const HOLD_TICKS = 3;
const LOOP_EVERY = 120000;
const OVERLAYS_EVERY = 120000;
const PLACEFILES_EVERY = 30000; // the server refetches each placefile on its own Refresh
const NM_PER_M = 1 / 1852;
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const STREETS = "https://tiles.openfreemap.org/styles/dark";
const BG = "#0d1117";
// storm report types (IEM LSR codes) → [letter, color, legend name]; matches termwx.overlays.REPORT_KINDS
const REPORTS = {
  T: ["T", "#ff2d55", "tornado"], C: ["C", "#ff9f0a", "funnel"], W: ["W", "#ff9f0a", "waterspout"],
  H: ["H", "#30d158", "hail"], G: ["G", "#64d2ff", "wind gust"], D: ["D", "#0a84ff", "wind damage"],
  M: ["G", "#64d2ff", "marine wind"], F: ["F", "#34c759", "flash flood"],
};

// ── geometry ──────────────────────────────────────────────────────────────
const rad = (d) => (d * Math.PI) / 180;
const deg = (r) => (r * 180) / Math.PI;

function destination(lat, lon, azDeg, distM) {
  const p1 = rad(lat), l1 = rad(lon), th = rad(azDeg), d = distM / EARTH_M;
  const p2 = Math.asin(Math.sin(p1) * Math.cos(d) + Math.cos(p1) * Math.sin(d) * Math.cos(th));
  const l2 = l1 + Math.atan2(Math.sin(th) * Math.sin(d) * Math.cos(p1), Math.cos(d) - Math.sin(p1) * Math.sin(p2));
  return [deg(p2), deg(l2)];
}

function distanceM(lat1, lon1, lat2, lon2) {
  const p1 = rad(lat1), p2 = rad(lat2), dp = p2 - p1, dl = rad(lon2 - lon1);
  const a = Math.sin(dp / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2;
  return 2 * EARTH_M * Math.asin(Math.min(1, Math.sqrt(a)));
}

function bearing(lat1, lon1, lat2, lon2) {
  const p1 = rad(lat1), p2 = rad(lat2), dl = rad(lon2 - lon1);
  const y = Math.sin(dl) * Math.cos(p2);
  const x = Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl);
  return (deg(Math.atan2(y, x)) + 360) % 360;
}

function mercator(lat, lon) {
  const s = Math.sin(rad(Math.max(-85.05, Math.min(85.05, lat))));
  return [(lon + 180) / 360, 0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI)];
}

function compass(d) { return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][Math.round(d / 45) % 8]; }

function zoomForSpan(spanMi, lat, widthPx) {
  return Math.log2((78271.517 * Math.cos(rad(lat)) * Math.max(200, widthPx)) / (spanMi * KM_PER_MI * 1000));
}

/** Polar mesh around a site: [mercX, mercY, ground range m, azimuth/360] per vertex. */
function buildMesh(lat, lon) {
  const verts = new Float32Array((MESH_AZ + 1) * (MESH_RANGE + 1) * 4);
  let k = 0;
  for (let a = 0; a <= MESH_AZ; a++) {
    const az = (a * 360) / MESH_AZ;
    for (let r = 0; r <= MESH_RANGE; r++) {
      const g = (MESH_REACH_M * r) / MESH_RANGE;
      const [la, lo] = destination(lat, lon, az, g);
      const [x, y] = mercator(la, lo);
      verts[k++] = x; verts[k++] = y; verts[k++] = g; verts[k++] = az / 360;
    }
  }
  const idx = new Uint32Array(MESH_AZ * MESH_RANGE * 6);
  k = 0;
  const row = MESH_RANGE + 1;
  for (let a = 0; a < MESH_AZ; a++) {
    for (let r = 0; r < MESH_RANGE; r++) {
      const i0 = a * row + r, i1 = i0 + 1, j0 = i0 + row, j1 = j0 + 1;
      idx[k++] = i0; idx[k++] = j0; idx[k++] = i1;
      idx[k++] = i1; idx[k++] = j0; idx[k++] = j1;
    }
  }
  return { verts, idx };
}

/** "TWX1", uint32 header length, header JSON, palette[256×4], levels[az_bins × gates]. */
function parseScan(buf) {
  const dv = new DataView(buf);
  if (dv.getUint32(0, false) !== 0x54575831) throw new Error("not a termwx scan");
  const hl = dv.getUint32(4, true);
  const head = JSON.parse(new TextDecoder().decode(new Uint8Array(buf, 8, hl)));
  const pal = new Uint8Array(buf, 8 + hl, 1024);
  const data = new Uint8Array(buf, 8 + hl + 1024, head.az_bins * head.gates);
  head.range_m = head.first_gate_m + head.gates * head.gate_m;
  return { head, pal, data };
}

/** The scan's value at a point: {value, rf} or null for no echo / out of range. */
function sampleScan(scan, site, lat, lon) {
  const h = scan.head;
  const ground = distanceM(site.lat, site.lon, lat, lon);
  const slant = ground / Math.max(Math.cos(rad(h.elevation)), 0.5);
  const gate = Math.floor((slant - h.first_gate_m) / h.gate_m);
  if (gate < 0 || gate >= h.gates) return null;
  const row = Math.floor((bearing(site.lat, site.lon, lat, lon) / 360) * h.az_bins) % h.az_bins;
  const level = scan.data[row * h.gates + gate];
  if (h.rf !== null && level === h.rf) return { rf: true };
  const v = h.values[level];
  if (v === null || v === undefined) return null;
  return { value: v };
}

// ── the WebGL layer ───────────────────────────────────────────────────────
const VS = `#version 300 es
in vec2 a_pos;
in vec2 a_polar;
uniform mat4 u_matrix;
uniform float u_a;
uniform float u_b;
out vec2 v_uv;
void main() {
  v_uv = vec2(a_polar.x * u_a + u_b, a_polar.y);
  gl_Position = u_matrix * vec4(a_pos, 0.0, 1.0);
}`;
const FS = `#version 300 es
precision highp float;
in vec2 v_uv;
uniform sampler2D u_data;
uniform sampler2D u_pal;
uniform float u_opacity;
out vec4 color;
void main() {
  if (v_uv.x < 0.0 || v_uv.x >= 1.0) discard;
  float level = texture(u_data, v_uv).r * 255.0;
  vec4 c = texture(u_pal, vec2((level + 0.5) / 256.0, 0.5));
  if (c.a < 0.5) discard;
  color = vec4(c.rgb * u_opacity, u_opacity);
}`;

class ScanLayer {
  constructor() {
    this.id = "site-radar";
    this.type = "custom";
    this.renderingMode = "2d";
    this.scan = null; // {key, head, pal, data}
    this.site = null;
    this.opacity = 0.9;
    this.textures = new Map(); // scan key → {data, pal}
    this.gl = null;
  }

  onAdd(map, gl) {
    this.map = map;
    this.gl = gl;
    const sh = (type, src) => {
      const s = gl.createShader(type);
      gl.shaderSource(s, src);
      gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s));
      return s;
    };
    const p = gl.createProgram();
    gl.attachShader(p, sh(gl.VERTEX_SHADER, VS));
    gl.attachShader(p, sh(gl.FRAGMENT_SHADER, FS));
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p));
    this.prog = p;
    this.loc = {
      pos: gl.getAttribLocation(p, "a_pos"), polar: gl.getAttribLocation(p, "a_polar"),
      matrix: gl.getUniformLocation(p, "u_matrix"), a: gl.getUniformLocation(p, "u_a"),
      b: gl.getUniformLocation(p, "u_b"), data: gl.getUniformLocation(p, "u_data"),
      pal: gl.getUniformLocation(p, "u_pal"), opacity: gl.getUniformLocation(p, "u_opacity"),
    };
    this.meshFor = null;
  }

  onRemove(map, gl) {
    for (const t of this.textures.values()) { gl.deleteTexture(t.data); gl.deleteTexture(t.pal); }
    this.textures.clear();
    if (this.vao) gl.deleteVertexArray(this.vao);
    if (this.vbo) gl.deleteBuffer(this.vbo);
    if (this.ibo) gl.deleteBuffer(this.ibo);
    if (this.prog) gl.deleteProgram(this.prog);
    this.vao = this.vbo = this.ibo = this.prog = null;
    this.meshFor = null;
    this.gl = null;
  }

  setScan(scan, site) {
    this.scan = scan;
    this.site = site;
    if (this.map) this.map.triggerRepaint();
  }

  /** Drop textures for scans that are no longer in the loop. */
  keep(keys) {
    if (!this.gl) return;
    for (const [k, t] of this.textures) {
      if (!keys.has(k)) { this.gl.deleteTexture(t.data); this.gl.deleteTexture(t.pal); this.textures.delete(k); }
    }
  }

  _mesh(gl) {
    const key = `${this.site.lat},${this.site.lon}`;
    if (this.meshFor === key) return;
    const { verts, idx } = buildMesh(this.site.lat, this.site.lon);
    if (!this.vao) { this.vao = gl.createVertexArray(); this.vbo = gl.createBuffer(); this.ibo = gl.createBuffer(); }
    gl.bindVertexArray(this.vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.vbo);
    gl.bufferData(gl.ARRAY_BUFFER, verts, gl.STATIC_DRAW);
    gl.enableVertexAttribArray(this.loc.pos);
    gl.vertexAttribPointer(this.loc.pos, 2, gl.FLOAT, false, 16, 0);
    gl.enableVertexAttribArray(this.loc.polar);
    gl.vertexAttribPointer(this.loc.polar, 2, gl.FLOAT, false, 16, 8);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, this.ibo);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, idx, gl.STATIC_DRAW);
    gl.bindVertexArray(null);
    this.count = idx.length;
    this.meshFor = key;
  }

  _textures(gl, scan) {
    let t = this.textures.get(scan.key);
    if (t) return t;
    const tex = (w, h, fmt, ifmt, data) => {
      const id = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, id);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      gl.texImage2D(gl.TEXTURE_2D, 0, ifmt, w, h, 0, fmt, gl.UNSIGNED_BYTE, data);
      return id;
    };
    gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
    t = {
      data: tex(scan.head.gates, scan.head.az_bins, gl.RED, gl.R8, scan.data),
      pal: tex(256, 1, gl.RGBA, gl.RGBA8, scan.pal),
    };
    gl.pixelStorei(gl.UNPACK_ALIGNMENT, 4);
    this.textures.set(scan.key, t);
    return t;
  }

  render(gl, args) {
    const scan = this.scan;
    if (!scan || !this.site || !this.prog) return;
    const matrix = args.defaultProjectionData ? args.defaultProjectionData.mainMatrix : args.modelViewProjectionMatrix;
    this._mesh(gl);
    const t = this._textures(gl, scan);
    const h = scan.head;
    gl.useProgram(this.prog);
    gl.bindVertexArray(this.vao);
    gl.uniformMatrix4fv(this.loc.matrix, false, new Float32Array(matrix));
    const span = h.gates * h.gate_m;
    gl.uniform1f(this.loc.a, 1 / (Math.max(Math.cos(rad(h.elevation)), 0.5) * span));
    gl.uniform1f(this.loc.b, -h.first_gate_m / span);
    gl.uniform1f(this.loc.opacity, this.opacity);
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, t.data);
    gl.uniform1i(this.loc.data, 0);
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, t.pal);
    gl.uniform1i(this.loc.pal, 1);
    gl.disable(gl.DEPTH_TEST);
    gl.disable(gl.STENCIL_TEST);
    gl.disable(gl.CULL_FACE);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    gl.drawElements(gl.TRIANGLES, this.count, gl.UNSIGNED_INT, 0);
    gl.bindVertexArray(null);
    gl.activeTexture(gl.TEXTURE0);
  }
}

// ── the page ──────────────────────────────────────────────────────────────
export function supported() {
  try {
    return !!document.createElement("canvas").getContext("webgl2");
  } catch (_) {
    return false;
  }
}

export async function start(root, { post, toast }) {
  if (!document.querySelector("link[data-maplibre]")) {
    const css = document.createElement("link");
    css.rel = "stylesheet";
    css.href = `/static/vendor/maplibre-gl.css?v=${VERSION}`;
    css.dataset.maplibre = "1";
    document.head.appendChild(css);
  }
  const $ = (s) => root.querySelector(s);
  const ui = {
    map: $("#rg-map"), msg: $("#rg-msg"), readout: $("#rg-readout"), time: $("#rg-time"),
    scrub: $("#rg-scrub"), legend: $("#rg-legend"), credit: $("#rg-credit"),
    product: $("#rg-product"), tilt: $("#rg-tilt"), siteBtn: $("#rg-site-btn"),
    sites: $("#rg-sites"), siteList: $("#rg-site-list"), layers: $("#rg-layers"),
  };
  const local = JSON.parse(localStorage.getItem("termwx.radar") || "{}");
  const show = { mosaic: local.mosaic !== false, sites: local.sites !== false };
  const saveLocal = () => localStorage.setItem("termwx.radar", JSON.stringify(show));

  let dead = false;
  let state = null; // /radar/state
  let site = null; // {id, name, st, lat, lon}
  let frames = []; // [{key, time, elevation, scan}]
  let index = 0, playing = true, hold = 0;
  let loopToken = 0;
  let overlays = { type: "FeatureCollection", features: [] };
  let overlayBox = null;
  const EMPTY = { type: "FeatureCollection", features: [] };
  let placefiles = { ...EMPTY, sheets: {}, status: [] };
  let pfBox = null;
  const sheets = new Map(); // sheet id → {img: HTMLImageElement, w, h} once loaded
  let mosaicStamp = null;
  let cursor = null; // {lat, lon}
  let storms = {}; // frame time → the radar's storm markers (/radar/markers)
  let stormsShown = null;
  const timers = [];
  const markers = { home: null, cursor: null, places: new Map(), sites: new Map(), cells: new Map() };
  const layer = new ScanLayer();

  const getJSON = async (url) => {
    const r = await fetch(url, { cache: "no-store" });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  };
  const message = (text) => { ui.msg.textContent = text || ""; ui.msg.hidden = !text; };

  state = await getJSON("/radar/state");
  const [sitesAll, outlines, places] = await Promise.all([
    getJSON(`/radar/sites.json?v=${VERSION}`),
    Promise.all(["states", "counties"].map((n) => getJSON(`/map/${n}.json?v=${VERSION}`))),
    getJSON(`/map/places.json?v=${VERSION}`),
  ]);
  if (dead) return () => {};
  const ringLine = (r) => { const c = []; for (let i = 4; i < r.length - 1; i += 2) c.push([r[i] / 1000, r[i + 1] / 1000]); return c; };
  const statesGeo = { type: "Feature", properties: {}, geometry: { type: "MultiLineString", coordinates: outlines[0].flatMap((s) => s.rings.map(ringLine)) } };
  const countiesGeo = { type: "Feature", properties: {}, geometry: { type: "MultiLineString", coordinates: outlines[1].map(ringLine) } };
  places.sort((a, b) => b[3] - a[3]);

  const home = state.home || { lat: 39.5, lon: -96 };
  site = state.site;
  // Open on home, unless the chosen site is far from it (then on the site).
  const start = site && distanceM(home.lat, home.lon, site.lat, site.lon) > SITE_REACH_M ? site : home;
  const map = new MlMap({
    container: ui.map,
    style: baseStyle(),
    center: [start.lon, start.lat],
    zoom: zoomForSpan(state.span_mi || 150, start.lat, ui.map.clientWidth),
    minZoom: 3, maxZoom: 13,
    dragRotate: false, pitchWithRotate: false, touchPitch: false,
    renderWorldCopies: false, fadeDuration: 0,
    attributionControl: false,
  });
  map.touchZoomRotate.disableRotation();
  map.keyboard.disableRotation();
  map.addControl(new AttributionControl({ compact: true, customAttribution: "NEXRAD: NOAA/NWS · Mosaic: IEM · Map: Natural Earth" }), "bottom-left");

  function baseStyle() {
    if (state.basemap === "streets") return STREETS;
    return { version: 8, sources: {}, layers: [{ id: "bg", type: "background", paint: { "background-color": BG } }] };
  }

  function firstSymbol() {
    if (state.basemap !== "streets") return undefined;
    const l = map.getStyle().layers.find((x) => x.type === "symbol");
    return l ? l.id : undefined;
  }

  function addOurLayers() {
    const before = firstSymbol();
    if (!map.getSource("counties")) map.addSource("counties", { type: "geojson", data: countiesGeo });
    if (!map.getSource("states")) map.addSource("states", { type: "geojson", data: statesGeo });
    if (!map.getSource("overlays")) map.addSource("overlays", { type: "geojson", data: overlays });
    setMosaic();
    const is = (k) => ["==", ["get", "kind"], k];
    // watches shade their counties under the radar; everything else draws on top of it
    map.addLayer({ id: "ov-watch", type: "fill", source: "overlays", filter: is("watch"),
      paint: { "fill-color": ["get", "color"], "fill-opacity": 0.22 } }, before);
    if (!map.getLayer("site-radar")) map.addLayer(layer, before);
    map.addLayer({ id: "counties", type: "line", source: "counties", minzoom: 5.5,
      layout: { visibility: state.counties ? "visible" : "none" },
      paint: { "line-color": state.basemap === "streets" ? "#3b434d" : "#262c35", "line-width": 0.7 } }, before);
    map.addLayer({ id: "states", type: "line", source: "states",
      paint: { "line-color": "#6e7681", "line-width": 1.2 } }, before);
    map.addLayer({ id: "ov-outlook", type: "line", source: "overlays", filter: is("outlook"),
      layout: { "line-join": "round", "line-sort-key": ["get", "rank"] },
      paint: { "line-color": ["get", "color"], "line-width": 1.6, "line-opacity": 0.9 } });
    map.addLayer({ id: "ov-watch-line", type: "line", source: "overlays", filter: is("watch"),
      paint: { "line-color": ["get", "color"], "line-width": 0.8, "line-opacity": 0.8 } });
    map.addLayer({ id: "ov-md", type: "line", source: "overlays", filter: is("md"),
      layout: { "line-join": "round" },
      paint: { "line-color": ["get", "color"], "line-width": 2, "line-dasharray": [3, 1.5] } });
    map.addLayer({ id: "ov-fill", type: "fill", source: "overlays", filter: is("warning"),
      paint: { "fill-color": ["get", "color"], "fill-opacity": 0.08 } });
    map.addLayer({ id: "ov-line", type: "line", source: "overlays", filter: ["in", ["get", "kind"], ["literal", ["warning", "tfr"]]],
      layout: { "line-join": "round" },
      paint: { "line-color": ["get", "color"], "line-width": ["case", is("tfr"), 1.6, 2.4],
               "line-dasharray": ["case", is("tfr"), ["literal", [2, 1.5]], ["literal", [1, 0]]] } });
    for (const [type, [letter, color]] of Object.entries(REPORTS)) {
      icon(`lsr-${type}`, (ctx) => {
        ctx.beginPath(); ctx.arc(24, 24, 17, 0, 2 * Math.PI);
        ctx.fillStyle = color; ctx.fill(); ctx.lineWidth = 4; ctx.strokeStyle = BG; ctx.stroke();
        ctx.fillStyle = BG; ctx.font = "bold 22px system-ui, sans-serif"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
        ctx.fillText(letter, 24, 25);
      });
    }
    addPlacefileLayers();
    map.addLayer({ id: "ov-report", type: "symbol", source: "overlays", filter: is("report"),
      layout: { "icon-image": ["concat", "lsr-", ["get", "type"]], "icon-allow-overlap": true, "icon-size": ["interpolate", ["linear"], ["zoom"], 4, 0.55, 8, 0.9],
                "symbol-sort-key": ["case", ["get", "tornado"], 1, 0] } });
    addStormLayers();
  }

  // ── GRLevelX placefiles ──
  // The view's center-to-edge distance in nautical miles: an item shows while its Threshold is at least this.
  function viewRangeNm() {
    const c = map.getCenter(), b = map.getBounds();
    return distanceM(c.lat, c.lng, c.lat, b.getEast()) * NM_PER_M;
  }

  function pfFilter(g) {
    const kinds = Array.isArray(g) ? g : [g];
    return ["all", ["in", ["get", "g"], ["literal", kinds]], [">=", ["get", "th"], Math.floor(viewRangeNm())]];
  }

  function setPlacefileFilters() {
    if (!map.getLayer("pf-poly")) return;
    map.setFilter("pf-poly", pfFilter("poly"));
    map.setFilter("pf-line", pfFilter("line"));
    map.setFilter("pf-sym", pfFilter(["icon", "text"]));
  }

  function addPlacefileLayers() {
    if (!map.getSource("placefiles")) map.addSource("placefiles", { type: "geojson", data: placefiles });
    map.addLayer({ id: "pf-poly", type: "fill", source: "placefiles", filter: pfFilter("poly"),
      paint: { "fill-color": ["get", "color"], "fill-opacity": ["get", "op"] } });
    map.addLayer({ id: "pf-line", type: "line", source: "placefiles", filter: pfFilter("line"),
      layout: { "line-join": "round", "line-cap": "round" },
      paint: { "line-color": ["get", "color"], "line-opacity": ["get", "op"], "line-width": ["get", "width"] } });
    map.addLayer({ id: "pf-sym", type: "symbol", source: "placefiles", filter: pfFilter(["icon", "text"]),
      layout: { "icon-image": ["get", "img"], "icon-allow-overlap": true, "icon-ignore-placement": true,
                "icon-rotate": ["coalesce", ["get", "angle"], 0], "icon-rotation-alignment": "map",
                "icon-offset": ["coalesce", ["get", "off"], ["literal", [0, 0]]],
                "symbol-sort-key": ["case", ["==", ["get", "g"], "text"], 1, 0] } });
  }

  // Icons and text are drawn into map images the first time a feature asks for them
  // (MapLibre 6 awaits this before laying out the tile).
  map.setMissingStyleImageResolver(async (id) => {
    if (map.hasImage(id)) return;
    if (id.startsWith("pfi:")) {
      const [, sid, n] = id.split(":");
      const sheet = sheets.get(sid);
      if (!sheet) return;
      const cols = Math.floor(sheet.img.naturalWidth / sheet.w), i = Number(n) - 1;
      const col = i % cols, row = Math.floor(i / cols);
      const c = document.createElement("canvas");
      c.width = sheet.w; c.height = sheet.h;
      const ctx = c.getContext("2d");
      if (cols > 0 && i >= 0 && (row + 1) * sheet.h <= sheet.img.naturalHeight) {
        ctx.drawImage(sheet.img, col * sheet.w, row * sheet.h, sheet.w, sheet.h, 0, 0, sheet.w, sheet.h);
      }
      map.addImage(id, ctx.getImageData(0, 0, sheet.w, sheet.h));
    } else if (id.startsWith("pft:")) {
      const parts = id.split(":");
      const color = parts[1], px = Number(parts[2]) || 11, text = parts.slice(3).join(":");
      const ratio = 2, font = `600 ${px * ratio}px system-ui, sans-serif`;
      const c = document.createElement("canvas");
      let ctx = c.getContext("2d");
      ctx.font = font;
      c.width = Math.max(2, Math.ceil(ctx.measureText(text).width + 6 * ratio));
      c.height = Math.ceil(px * ratio * 1.4);
      ctx = c.getContext("2d");
      ctx.font = font; ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.lineJoin = "round"; ctx.lineWidth = 3 * ratio; ctx.strokeStyle = BG;
      ctx.strokeText(text, c.width / 2, c.height / 2);
      ctx.fillStyle = color; ctx.fillText(text, c.width / 2, c.height / 2);
      map.addImage(id, ctx.getImageData(0, 0, c.width, c.height), { pixelRatio: ratio });
    }
  });

  function loadSheet(sid, info) {
    return new Promise((resolve) => {
      const img = new Image();
      img.onload = () => { sheets.set(sid, { img, w: info.w, h: info.h, url: info.url }); resolve(); };
      img.onerror = () => resolve();
      img.src = info.url;
    });
  }

  async function loadPlacefiles(force = false) {
    const on = (state.placefiles || []).filter((p) => p.enabled);
    if (!on.length) {
      if (placefiles.features.length || placefiles.status.length) {
        placefiles = { ...EMPTY, sheets: {}, status: [] };
        if (map.getSource("placefiles")) map.getSource("placefiles").setData(placefiles);
        legend();
      }
      return;
    }
    const b = map.getBounds();
    const inside = pfBox && b.getWest() >= pfBox[0] && b.getSouth() >= pfBox[1] && b.getEast() <= pfBox[2] && b.getNorth() <= pfBox[3];
    if (inside && !force) return;
    const padX = (b.getEast() - b.getWest()) * 0.5, padY = (b.getNorth() - b.getSouth()) * 0.5;
    const box = [b.getWest() - padX, b.getSouth() - padY, b.getEast() + padX, b.getNorth() + padY].map((v) => Math.round(v * 100) / 100);
    let next;
    try {
      next = await getJSON(`/radar/placefiles?bbox=${box.join(",")}`);
    } catch (_) { return; }
    if (dead) return;
    pfBox = box;
    // a sheet id names a placefile slot; if that slot now holds a different sheet, cut its icons again
    for (const [sid, info] of Object.entries(next.sheets || {})) {
      const had = sheets.get(sid);
      if (had && had.url !== info.url) {
        sheets.delete(sid);
        for (const name of map.listImages()) if (name.startsWith(`pfi:${sid}:`)) map.removeImage(name);
      }
    }
    await Promise.all(Object.entries(next.sheets || {}).filter(([sid]) => !sheets.has(sid)).map(([sid, info]) => loadSheet(sid, info)));
    if (dead) return;
    placefiles = next;
    if (map.getSource("placefiles")) map.getSource("placefiles").setData(placefiles);
    legend();
  }

  function placefileHover(pt) {
    if (!map.getLayer("pf-sym")) return [];
    const box = [[pt.x - 14, pt.y - 14], [pt.x + 14, pt.y + 14]];
    const hits = map.queryRenderedFeatures(box, { layers: ["pf-sym", "pf-line"] });
    const out = [];
    for (const h of hits) {
      const text = (h.properties.hover || "").split("\n").map((s) => s.trim()).filter(Boolean).join(" · ");
      if (text && !out.includes(text)) out.push(text);
      if (out.length >= 2) break;
    }
    return out;
  }

  function placefileSheet() {
    const list = $("#rg-pf-list");
    const pfs = state.placefiles || [];
    list.innerHTML = pfs.length ? pfs.map((p, i) => {
      const st = (placefiles.status || []).find((s) => s.url === p.url);
      const title = (st && st.title) || p.title || p.url.replace(/^https?:\/\//, "");
      const err = (st && st.error) || p.error;
      return `<div class="rg-pf"><label class="rg-check"><input type="checkbox" data-pf="${i}"${p.enabled ? " checked" : ""}> ` +
        `<span><b>${esc(title)}</b>${err ? ` <span class="warn">⚠ ${esc(err)}</span>` : ""}<br><span class="dim small">${esc(p.url)}</span></span></label>` +
        `<button type="button" class="secondary" data-pf-remove="${i}" aria-label="Remove">✕</button></div>`;
    }).join("") : `<p class="dim small">None yet. Paste a placefile URL (the kind GR2Analyst or Supercell Wx reads).</p>`;
    $("#rg-pf-add").hidden = pfs.length >= (state.max_placefiles || 16);
  }

  // ── storm markers: tracks, mesocyclones, hail, TVS ──
  function icon(name, draw) {
    if (map.hasImage(name)) return;
    const c = document.createElement("canvas");
    c.width = c.height = 48;
    draw(c.getContext("2d"));
    map.addImage(name, c.getContext("2d").getImageData(0, 0, 48, 48), { pixelRatio: 2 });
  }

  function triangle(ctx, pts, fill, stroke, width) {
    ctx.beginPath();
    ctx.moveTo(...pts[0]); ctx.lineTo(...pts[1]); ctx.lineTo(...pts[2]); ctx.closePath();
    if (fill) { ctx.fillStyle = fill; ctx.fill(); }
    ctx.lineWidth = width; ctx.strokeStyle = stroke; ctx.stroke();
  }

  function addStormLayers() {
    for (const color of ["#ff3b30", "#e63ce6", "#34c759"]) { // upward triangle in the top half: sits above the cell
      icon(`hail${color}`, (ctx) => triangle(ctx, [[24, 4], [12, 22], [36, 22]], color, BG, 3));
    }
    icon("tvs", (ctx) => triangle(ctx, [[24, 42], [6, 10], [42, 10]], "#ff2828", BG, 3));
    icon("etvs", (ctx) => triangle(ctx, [[24, 42], [6, 10], [42, 10]], null, "#ff2828", 5));
    if (!map.getSource("storms")) map.addSource("storms", { type: "geojson", data: stormsGeo(null) });
    const vis = { visibility: state.markers ? "visible" : "none" };
    const kind = (k) => ["==", ["get", "kind"], k];
    map.addLayer({ id: "st-meso", type: "line", source: "storms", filter: kind("meso"), layout: vis,
      paint: { "line-color": ["case", [">=", ["get", "rank"], 5], "#ffd60a", "#aa963c"],
               "line-width": ["case", [">=", ["get", "rank"], 5], 3, 1.2] } });
    map.addLayer({ id: "st-past", type: "line", source: "storms", filter: kind("past"), layout: vis,
      paint: { "line-color": "#e6edf3", "line-width": 1.5, "line-opacity": 0.8 } });
    map.addLayer({ id: "st-fcst", type: "line", source: "storms", filter: kind("fcst"), layout: vis,
      paint: { "line-color": "#a0dcff", "line-width": 1.5, "line-dasharray": [2, 1] } });
    map.addLayer({ id: "st-fpt", type: "circle", source: "storms", filter: kind("fpt"), layout: vis,
      paint: { "circle-radius": 2.5, "circle-color": BG, "circle-stroke-color": "#a0dcff", "circle-stroke-width": 1.2 } });
    map.addLayer({ id: "st-cell", type: "circle", source: "storms", filter: kind("cell"), layout: vis,
      paint: { "circle-radius": 3.5, "circle-color": "#e6edf3", "circle-stroke-color": BG, "circle-stroke-width": 1 } });
    map.addLayer({ id: "st-icon", type: "symbol", source: "storms", filter: ["in", ["get", "kind"], ["literal", ["hail", "tvs"]]],
      layout: { ...vis, "icon-image": ["get", "icon"], "icon-allow-overlap": true, "icon-ignore-placement": true,
                "symbol-sort-key": ["case", kind("tvs"), 1, 0] } });
    stormsShown = null;
    setStorms();
  }

  function stormsGeo(m) {
    const fs = [];
    const add = (kind, geometry, props = {}) => fs.push({ type: "Feature", properties: { kind, ...props }, geometry });
    if (m) {
      for (const x of m.mesos) {
        const ring = [];
        for (let a = 0; a <= 360; a += 15) { const [la, lo] = destination(x.lat, x.lon, a, x.r * 1000); ring.push([lo, la]); }
        add("meso", { type: "LineString", coordinates: ring }, { rank: x.rank || 0 });
      }
      for (const c of m.cells) {
        if (c.past.length > 1) add("past", { type: "LineString", coordinates: c.past });
        if (c.fcst.length > 1) {
          add("fcst", { type: "LineString", coordinates: c.fcst });
          for (const pt of c.fcst.slice(1)) add("fpt", { type: "Point", coordinates: pt });
        }
        add("cell", { type: "Point", coordinates: [c.lon, c.lat] }, { id: c.id });
      }
      for (const h of m.hail) add("hail", { type: "Point", coordinates: [h.lon, h.lat] }, { icon: `hail${h.color}` });
      for (const x of m.tvs) add("tvs", { type: "Point", coordinates: [x.lon, x.lat] }, { icon: x.elevated ? "etvs" : "tvs" });
    }
    return { type: "FeatureCollection", features: fs };
  }

  function stormsNow() {
    const f = frames[index];
    return state.markers && f ? storms[f.time] || null : null;
  }

  function setStorms() {
    const m = stormsNow();
    const src = map.getSource("storms");
    if (src && m !== stormsShown) { src.setData(stormsGeo(m)); stormsShown = m; }
    cellLabels();
  }

  function cellLabels() {
    const m = stormsNow();
    const want = new Set();
    if (m && map.getZoom() >= 6.5) { // about 160 mi across on a phone, like the terminal
      const b = map.getBounds();
      for (const c of m.cells) {
        if (!b.contains([c.lon, c.lat])) continue;
        want.add(c.id);
        const mk = markers.cells.get(c.id);
        if (mk) mk.setLngLat([c.lon, c.lat]);
        else markers.cells.set(c.id, new Marker({ element: el("rg-cellid", c.id), anchor: "bottom-left", offset: [4, -2] })
          .setLngLat([c.lon, c.lat]).addTo(map));
      }
    }
    for (const [id, mk] of markers.cells) if (!want.has(id)) { mk.remove(); markers.cells.delete(id); }
  }

  async function loadStorms() {
    if (!state.markers || !site) { storms = {}; setStorms(); legend(); return; }
    const token = loopToken;
    try {
      const r = await getJSON(`/radar/markers?site=${site.id}&product=${state.product}&tilt=${state.tilt}`);
      if (dead || token !== loopToken) return;
      storms = r.frames || {};
    } catch (_) { return; }
    setStorms();
    legend();
  }

  function stormsNear(lat, lon) {
    const m = stormsNow();
    if (!m) return [];
    const km = (a, b) => distanceM(lat, lon, a, b) / 1000;
    const out = [];
    for (const c of m.cells) if (km(c.lat, c.lon) <= 8) out.push(`cell ${c.id}${c.kt != null ? ` from ${Math.round(c.from)}° at ${Math.round(c.kt)} kt` : ""}`);
    for (const h of m.hail) if (km(h.lat, h.lon) <= 8) out.push(`hail ${h.posh}% severe, up to ${h.size.toFixed(2)} in`);
    for (const x of m.mesos) if (km(x.lat, x.lon) <= Math.max(8, x.r)) out.push(x.rank != null ? `meso rank ${x.rank}${x.rv != null ? `, ${x.rv} kt rotation` : ""}` : "circulation");
    for (const x of m.tvs) if (km(x.lat, x.lon) <= 8) out.push(x.elevated ? "elevated TVS" : "TVS");
    return out;
  }

  // The mosaic sits under the site's data, with the site's own range cut out of it.
  function setMosaic() {
    if (!map.getStyle()) return;
    const newest = frames.length ? frames[frames.length - 1].scan : null;
    let url = null;
    if (show.mosaic && state.mosaic && product().mosaic && mosaicStamp && !(site && frames.length && !newest)) {
      // (with a site, wait for its scan so the hole is the right size)
      const hole = site && newest ? `?hole=${site.lat},${site.lon},${Math.round(newest.head.range_m / 1000)}` : "";
      url = `${location.origin}/radar/mosaic/${mosaicStamp}/{z}/{x}/{y}.png${hole}`;
    }
    const src = map.getSource("mosaic");
    if (src && src.tiles && src.tiles[0] === url) return; // unchanged: keep the tiles already loaded
    if (map.getLayer("mosaic")) map.removeLayer("mosaic");
    if (src) map.removeSource("mosaic");
    if (!url) return;
    map.addSource("mosaic", { type: "raster", tileSize: 256, minzoom: 3, maxzoom: 8, tiles: [url] });
    const below = map.getLayer("site-radar") ? "site-radar" : firstSymbol();
    map.addLayer({ id: "mosaic", type: "raster", source: "mosaic", paint: { "raster-opacity": 0.85, "raster-fade-duration": 0 } }, below);
  }

  // ── markers ──
  function el(cls, html) { const d = document.createElement("div"); d.className = cls; d.innerHTML = html; return d; }

  function setHome() {
    if (markers.home) markers.home.remove();
    if (!state.home) return;
    markers.home = new Marker({ element: el("rg-home", "✚"), anchor: "center" }).setLngLat([state.home.lon, state.home.lat]).addTo(map);
  }

  function placeLabels() {
    const b = map.getBounds(), z = map.getZoom();
    const want = new Set();
    const boxes = [];
    const max = z < 6 ? 10 : 16;
    const homePt = state.home ? map.project([state.home.lon, state.home.lat]) : null;
    if (show.sites && z >= 5.5) { // keep city names off the site markers
      for (const id of markers.sites.keys()) {
        const s = sitesAll.find((x) => x.id === id);
        const p = map.project([s.lon, s.lat]);
        boxes.push([p.x - 8, p.y - 8, p.x + 42, p.y + 8]);
      }
    }
    const fixed = boxes.length;
    for (const [name, la, lo] of state.basemap === "streets" ? [] : places) { // the street map has its own names
      const lat = la / 1000, lon = lo / 1000;
      if (!b.contains([lon, lat])) continue;
      const p = map.project([lon, lat]);
      const box = [p.x - 4, p.y - 9, p.x + 12 + name.length * 7, p.y + 9];
      if (homePt && Math.abs(p.x - homePt.x) < 14 && Math.abs(p.y - homePt.y) < 12) continue;
      if (boxes.some((o) => box[0] < o[2] && o[0] < box[2] && box[1] < o[3] && o[1] < box[3])) continue;
      boxes.push(box);
      want.add(name);
      if (!markers.places.has(name)) {
        const m = new Marker({ element: el("rg-place", `<i></i>${name}`), anchor: "left", offset: [-4, 0] }).setLngLat([lon, lat]).addTo(map);
        markers.places.set(name, m);
      }
      if (boxes.length - fixed >= max) break;
    }
    for (const [name, m] of markers.places) if (!want.has(name)) { m.remove(); markers.places.delete(name); }
  }

  function siteMarkers() {
    const b = map.getBounds();
    const want = new Set();
    if (show.sites) {
      for (const s of sitesAll) {
        if (!b.contains([s.lon, s.lat])) continue;
        want.add(s.id);
        let m = markers.sites.get(s.id);
        if (!m) {
          const e = el(s.tdwr ? "rg-site tdwr" : "rg-site", `<i></i><span>${s.id}</span>`);
          e.title = `${s.id} ${s.name}, ${s.st}${s.tdwr ? " (TDWR)" : ""}`;
          e.addEventListener("click", (ev) => { ev.stopPropagation(); chooseSite(s.id); });
          m = new Marker({ element: e, anchor: "center" }).setLngLat([s.lon, s.lat]).addTo(map);
          markers.sites.set(s.id, m);
        }
        m.getElement().classList.toggle("current", !!site && s.id === site.id);
        m.getElement().classList.toggle("far", map.getZoom() < 5.5);
        if (want.size > 60) break;
      }
    }
    for (const [id, m] of markers.sites) if (!want.has(id)) { m.remove(); markers.sites.delete(id); }
  }

  // ── overlays ──
  async function loadOverlays(force = false) {
    const b = map.getBounds();
    const inside = overlayBox && b.getWest() >= overlayBox[0] && b.getSouth() >= overlayBox[1] && b.getEast() <= overlayBox[2] && b.getNorth() <= overlayBox[3];
    if (inside && !force) return;
    const padX = (b.getEast() - b.getWest()) * 0.5, padY = (b.getNorth() - b.getSouth()) * 0.5;
    const box = [b.getWest() - padX, b.getSouth() - padY, b.getEast() + padX, b.getNorth() + padY].map((v) => Math.round(v * 100) / 100);
    try {
      overlays = await getJSON(`/radar/overlays?bbox=${box.join(",")}`);
      overlayBox = box;
    } catch (_) { return; }
    if (dead) return;
    const src = map.getSource("overlays");
    if (src) src.setData(overlays);
    legend();
  }

  // ── frames ──
  async function loadLoop(reset = false) {
    const token = ++loopToken;
    if (!site) {
      frames = [];
      layer.setScan(null, null);
      message(state.home ? "No NEXRAD site within range of this location." : "Waiting for a location…");
      header();
      return;
    }
    const product = state.product, tilt = state.tilt;
    if (reset) { frames = []; layer.setScan(null, site); header(); }
    let loop;
    try {
      loop = await getJSON(`/radar/loop?site=${site.id}&product=${product}&tilt=${tilt}`);
    } catch (e) {
      if (token === loopToken) { message(`radar unavailable: ${e.message}`); header(); }
      return;
    }
    if (dead || token !== loopToken) return;
    const had = new Map(frames.map((f) => [f.key, f]));
    frames = loop.frames.map((f) => had.get(f.key) || { ...f, scan: null });
    message(frames.length ? "" : loop.error || "no radar frames");
    if (reset || index >= frames.length) index = frames.length - 1;
    ui.scrub.max = Math.max(0, frames.length - 1);
    layer.keep(new Set(frames.map((f) => f.key)));
    const queue = frames.filter((f) => !f.scan).reverse(); // newest first
    const worker = async () => {
      while (queue.length) {
        const f = queue.shift();
        try {
          const r = await fetch(`/radar/scan/${f.key}.bin?product=${product}`);
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          f.scan = parseScan(await r.arrayBuffer());
          f.scan.key = f.key;
        } catch (_) { f.failed = true; }
        if (dead || token !== loopToken) return;
        if (f === frames[frames.length - 1]) setMosaic(); // the hole follows the newest scan's range
        if (f === frames[index] || !frames[index] || !frames[index].scan) show_(index);
      }
    };
    await Promise.all([worker(), worker()]);
    if (dead || token !== loopToken) return;
    frames = frames.filter((f) => f.scan);
    if (index >= frames.length) index = frames.length - 1;
    ui.scrub.max = Math.max(0, frames.length - 1);
    show_(index);
    setTiltOptions();
    await loadStorms();
  }

  async function loadMosaicStamp() {
    if (!state.mosaic) { mosaicStamp = null; return; }
    try {
      const m = await getJSON("/radar/mosaic/frames");
      mosaicStamp = m.frames && m.frames.length ? m.frames[m.frames.length - 1] : null;
    } catch (_) { mosaicStamp = null; }
    if (!dead && map.getStyle()) setMosaic();
  }

  function show_(i) {
    if (!frames.length) { layer.setScan(null, site); header(); return; }
    index = Math.max(0, Math.min(frames.length - 1, i));
    let f = frames[index];
    if (!f.scan) { // not loaded yet: show the nearest loaded one
      f = frames.slice().reverse().find((x) => x.scan) || f;
    }
    layer.setScan(f.scan, site);
    ui.scrub.value = index;
    setStorms();
    header();
    if (cursor) readout();
  }

  function tick() {
    if (!playing || document.hidden || frames.filter((f) => f.scan).length < 2) return;
    if (index === frames.length - 1) {
      if (++hold < HOLD_TICKS) return;
      hold = 0;
      show_(0);
    } else {
      let next = index + 1;
      while (next < frames.length - 1 && !frames[next].scan) next++;
      show_(next);
    }
  }

  // ── text ──
  function product() { return state.products.find((p) => p.key === state.product) || state.products[0]; }

  function header() {
    const f = frames[index];
    const p = product();
    ui.siteBtn.textContent = site ? `${site.id} ▾` : "Site ▾";
    if (!f) { ui.time.textContent = site ? "loading…" : ""; return; }
    const t = new Date(f.time);
    const mins = Math.max(0, Math.round((Date.now() - t) / 60000));
    const hhmm = t.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    ui.time.textContent = `${hhmm} · ${mins} min ago · ${index + 1}/${frames.length} · ${(f.scan ? f.scan.head.elevation : f.elevation)}° ${playing ? "▶" : "⏸"}`;
    ui.credit.textContent = `${site.id} ${site.name}, ${site.st} · ${p.name} · NWS ${site.tdwr ? "TDWR" : "NEXRAD"} Level 3 via AWS` +
      (p.mosaic && show.mosaic && state.mosaic ? " · beyond its range: IEM mosaic" : "") +
      " · tap the map to read a value";
  }

  function legend() {
    const p = product();
    const chips = p.legend.map((c) => `<span style="--c:${c.color}">${c.label}</span>`).join("");
    const events = new Map();
    for (const f of overlays.features) if (f.properties.kind === "warning") events.set(f.properties.event, f.properties.color);
    const watches = new Map(), mds = [], kinds = new Map();
    let risk = null;
    for (const { properties: f } of overlays.features) {
      if (f.kind === "watch") watches.set(f.event, f.color);
      else if (f.kind === "outlook" && (!risk || f.rank > risk.rank)) risk = f;
      else if (f.kind === "md" && !mds.includes(f.number)) mds.push(f.number);
      else if (f.kind === "report") kinds.set(f.type, f.color);
    }
    const tfr = overlays.features.some((f) => f.properties.kind === "tfr");
    const warn = [...events].map(([e, c]) => `<span class="ol" style="--c:${c}">${e.replace(" Warning", "")}</span>`).join("") +
      [...watches].map(([e, c]) => `<span class="ol watch" style="--c:${c}">${e}</span>`).join("") +
      (tfr ? `<span class="ol tfr" style="--c:#bf5af2">TFR</span>` : "") +
      (risk ? `<span class="ol" style="--c:${risk.color}">SPC ${risk.label === "TSTM" ? "thunder" : risk.name}</span>` : "") +
      (mds.length ? `<span class="ol md" style="--c:#0a84ff">MD ${mds.slice(0, 3).join(", ")}</span>` : "") +
      Object.keys(REPORTS).filter((k) => kinds.has(k)).map((k) => `<span class="lsr" style="--c:${REPORTS[k][1]}"><b>${REPORTS[k][0]}</b>${REPORTS[k][2]}</span>`).join("");
    const m = stormsNow();
    const st = m ? `<span class="mk cell">cells</span>` + (m.mesos.length ? `<span class="mk meso">meso</span>` : "") +
      (m.hail.length ? `<span class="mk hail">hail</span>` : "") + (m.tvs.length ? `<span class="mk tvs">TVS</span>` : "") : "";
    const pfs = (placefiles.status || []).map((s) => `<span class="pf">${esc(s.title.slice(0, 28))}${s.error ? " ⚠" : ""}</span>`).join("");
    ui.legend.innerHTML = `<span class="u">${p.unit || "CC"}</span>${chips}${st}${warn}${pfs}`;
  }

  function inRing(ring, lon, lat) {
    let inside = false;
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      const [xi, yi] = ring[i], [xj, yj] = ring[j];
      if ((yi > lat) !== (yj > lat) && lon < (xj - xi) * (lat - yi) / (yj - yi) + xi) inside = !inside;
    }
    return inside;
  }

  // What the watch / outlook / discussion / report layers say about a point (warnings come from the map).
  function overlaysAt(lat, lon) {
    const out = [];
    let risk = null;
    const seen = new Set();
    for (const { geometry: g, properties: f } of overlays.features) {
      if (f.kind === "report") {
        if (distanceM(lat, lon, g.coordinates[1], g.coordinates[0]) <= 8000) {
          const t = f.time ? ` at ${new Date(f.time).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}` : "";
          out.push(`${f.text}${t}`);
        }
        continue;
      }
      if (!["watch", "outlook", "md"].includes(f.kind) || g.type !== "Polygon" || !inRing(g.coordinates[0], lon, lat)) continue;
      if (f.kind === "outlook") { if (!risk || f.rank > risk.rank) risk = f; continue; }
      const label = f.kind === "md" ? `MD ${f.number}${f.concerning ? `: ${f.concerning.toLowerCase()}` : ""}` : f.event;
      if (!seen.has(label)) { seen.add(label); out.unshift(label); }
    }
    if (risk) out.splice(seen.size, 0, risk.label === "TSTM" ? "SPC general thunder" : `SPC ${risk.name} risk`);
    return out;
  }

  function readout() {
    if (!cursor) { ui.readout.hidden = true; if (markers.cursor) { markers.cursor.remove(); markers.cursor = null; } return; }
    const f = frames[index];
    const p = product();
    let text = "";
    if (f && f.scan && site) {
      const s = sampleScan(f.scan, site, cursor.lat, cursor.lon);
      if (!s) text = "no echo";
      else if (s.rf) text = "range folded";
      else text = `${(s.value * p.scale).toFixed(p.decimals)} ${p.unit}`.trim();
      const km = distanceM(site.lat, site.lon, cursor.lat, cursor.lon) / 1000;
      const dist = state.units === "metric" ? `${km.toFixed(0)} km` : `${(km / KM_PER_MI).toFixed(0)} mi`;
      text += ` <span class="dim">· ${dist} ${compass(bearing(site.lat, site.lon, cursor.lat, cursor.lon))} of ${site.id}</span>`;
    } else {
      text = "no scan loaded";
    }
    const pt = map.project([cursor.lon, cursor.lat]);
    const hits = map.getLayer("ov-fill") ? map.queryRenderedFeatures(pt, { layers: ["ov-fill"] }) : [];
    const names = [...new Set(hits.map((h) => h.properties.event))];
    const near = stormsNear(cursor.lat, cursor.lon);
    const notes = overlaysAt(cursor.lat, cursor.lon);
    if (near.length) text += `<br><span class="storm">${near.join(" · ")}</span>`;
    const pfNotes = placefileHover(pt);
    if (names.length) text += `<br><span class="warn">${esc(names.join(", "))}</span>`;
    if (notes.length) text += `<br><span class="ov">${esc(notes.join(" · "))}</span>`;
    if (pfNotes.length) text += `<br><span class="pfh">${pfNotes.map(esc).join("<br>")}</span>`;
    ui.readout.innerHTML = text;
    ui.readout.hidden = false;
    if (!markers.cursor) markers.cursor = new Marker({ element: el("rg-cursor", ""), anchor: "center" }).setLngLat([cursor.lon, cursor.lat]).addTo(map);
    else markers.cursor.setLngLat([cursor.lon, cursor.lat]);
  }

  function setProductOptions() {
    ui.product.innerHTML = state.products.map((p) => `<option value="${p.key}" title="${p.name}">${p.short}</option>`).join("");
    ui.product.value = state.product;
    setTiltOptions();
  }

  function setTiltOptions() {
    const p = product();
    const el_ = frames.length && frames[frames.length - 1].scan ? frames[frames.length - 1].scan.head.elevation : null;
    ui.tilt.innerHTML = Array.from({ length: p.tilts }, (_, i) =>
      `<option value="${i}">Tilt ${i + 1}${i === state.tilt && el_ !== null ? ` · ${el_}°` : ""}</option>`).join("");
    ui.tilt.value = String(state.tilt);
  }

  function siteSheet() {
    const h = state.home || home;
    const near = sitesAll.map((s) => [s, distanceM(h.lat, h.lon, s.lat, s.lon) / 1000]).sort((a, b) => a[1] - b[1]).slice(0, 25);
    const auto = (near.find(([s]) => !s.tdwr) || [])[0]; // "auto" is the nearest WSR-88D
    const metric = state.units === "metric";
    const row = (id, label, sub, on) => `<button type="button" class="rg-row${on ? " on" : ""}" data-site="${id}"><b>${label}</b><span class="dim">${sub}</span></button>`;
    ui.siteList.innerHTML = row("auto", "⌖ Nearest to you", auto ? `${auto.id} ${auto.name}` : "", state.site_setting === "auto") +
      near.map(([s, km]) => row(s.id, s.tdwr ? `${s.id} <span class="tdwr">TDWR</span>` : s.id, `${s.name}, ${s.st} · ${metric ? `${km.toFixed(0)} km` : `${(km / KM_PER_MI).toFixed(0)} mi`}`,
        state.site_setting !== "auto" && site && s.id === site.id)).join("");
    ui.sites.hidden = false;
  }

  // ── applying settings (from this phone or, over SSE, from another one) ──
  async function apply(next) {
    const before = state;
    state = next;
    const siteChanged = (before.site && before.site.id) !== (state.site && state.site.id);
    site = state.site;
    if (before.basemap !== state.basemap) {
      map.setStyle(baseStyle(), { diff: false });
      map.once("style.load", () => { addOurLayers(); placeLabels(); });
    } else if (map.getLayer("counties")) {
      map.setLayoutProperty("counties", "visibility", state.counties ? "visible" : "none");
    }
    $("#rg-l-streets").checked = state.basemap === "streets";
    $("#rg-l-counties").checked = state.counties;
    $("#rg-l-markers").checked = state.markers;
    for (const i of ui.layerChecks.querySelectorAll("input[data-layer]")) i.checked = state.layers.includes(i.dataset.layer);
    if (JSON.stringify((before.placefiles || []).map((p) => [p.url, p.enabled])) !==
        JSON.stringify((state.placefiles || []).map((p) => [p.url, p.enabled]))) {
      sheets.clear(); // slots may have moved; icons are cut again as needed
      for (const name of map.listImages()) if (name.startsWith("pfi:")) map.removeImage(name);
      loadPlacefiles(true).then(placefileSheet);
    }
    placefileSheet();
    if (JSON.stringify(before.layers) !== JSON.stringify(state.layers)) loadOverlays(true);
    if (before.markers !== state.markers) {
      for (const id of ["st-meso", "st-past", "st-fcst", "st-fpt", "st-cell", "st-icon"]) {
        if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", state.markers ? "visible" : "none");
      }
      if (state.markers) loadStorms(); else { setStorms(); legend(); }
    }
    setProductOptions();
    legend();
    siteMarkers();
    if (JSON.stringify(before.home) !== JSON.stringify(state.home) && state.home) {
      setHome();
      map.flyTo({ center: [state.home.lon, state.home.lat] });
    }
    if (siteChanged && site && !map.getBounds().contains([site.lon, site.lat])) map.flyTo({ center: [site.lon, site.lat] });
    if (siteChanged || before.product !== state.product || before.tilt !== state.tilt) {
      cursor = null; readout();
      await loadLoop(true);
      setMosaic();
    }
  }

  async function change(data) {
    const res = await post("radar", data);
    if (res && res.state && !dead) await apply(res.state);
  }
  async function chooseSite(id) { ui.sites.hidden = true; await change({ site: id }); }

  // ── events ──
  const onClick = (e) => {
    const b = e.target.closest("[data-rg], [data-site]");
    if (!b) return;
    if (b.dataset.site) { chooseSite(b.dataset.site); return; }
    const what = b.dataset.rg;
    if (what === "play") { playing = !playing; hold = 0; header(); }
    else if (what === "zoom") map.zoomTo(map.getZoom() + Number(b.dataset.step), { duration: 250 });
    else if (what === "home" && state.home) map.flyTo({ center: [state.home.lon, state.home.lat], zoom: zoomForSpan(state.span_mi || 150, state.home.lat, ui.map.clientWidth) });
    else if (what === "close") { ui.sites.hidden = true; ui.layers.hidden = true; }
  };
  root.addEventListener("click", onClick);
  ui.siteBtn.addEventListener("click", siteSheet);
  $("#rg-layers-btn").addEventListener("click", () => { ui.layers.hidden = !ui.layers.hidden; });
  ui.product.addEventListener("change", () => change({ product: ui.product.value }));
  ui.tilt.addEventListener("change", () => change({ tilt: Number(ui.tilt.value) }));
  ui.scrub.addEventListener("input", () => { playing = false; show_(Number(ui.scrub.value)); });
  ui.readout.addEventListener("click", () => { cursor = null; readout(); });
  $("#rg-l-streets").addEventListener("change", (e) => change({ basemap: e.target.checked ? "streets" : "outlines" }));
  $("#rg-l-counties").addEventListener("change", (e) => change({ counties: e.target.checked }));
  ui.layerChecks = $("#rg-overlay-checks");
  ui.layerChecks.innerHTML = Object.entries(state.layer_names).map(([k, name]) =>
    `<label class="rg-check"><input type="checkbox" data-layer="${k}"${state.layers.includes(k) ? " checked" : ""}> ${name}</label>`).join("");
  ui.layerChecks.addEventListener("change", () => {
    const on = [...ui.layerChecks.querySelectorAll("input[data-layer]")].filter((i) => i.checked).map((i) => i.dataset.layer);
    change({ layers: on });
  });
  placefileSheet();
  const savePlacefiles = (list) => change({ placefiles: list.map((p) => ({ url: p.url, enabled: p.enabled })) });
  $("#rg-pf-list").addEventListener("change", (e) => {
    const i = e.target.dataset.pf;
    if (i === undefined) return;
    savePlacefiles(state.placefiles.map((p, j) => (j === Number(i) ? { ...p, enabled: e.target.checked } : p)));
  });
  $("#rg-pf-list").addEventListener("click", (e) => {
    const b = e.target.closest("[data-pf-remove]");
    if (b) savePlacefiles(state.placefiles.filter((_, j) => j !== Number(b.dataset.pfRemove)));
  });
  $("#rg-pf-add").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("#rg-pf-url"), url = input.value.trim();
    if (!/^https?:\/\/\S+$/.test(url)) { toast("a placefile URL starts with http:// or https://", true); return; }
    if (state.placefiles.some((p) => p.url === url)) { toast("that placefile is already on the list", true); return; }
    input.value = "";
    await savePlacefiles([...state.placefiles, { url, enabled: true }]);
  });
  $("#rg-l-mosaic").checked = show.mosaic;
  $("#rg-l-mosaic").addEventListener("change", (e) => { show.mosaic = e.target.checked; saveLocal(); setMosaic(); header(); });
  $("#rg-l-markers").checked = state.markers;
  $("#rg-l-markers").addEventListener("change", (e) => change({ markers: e.target.checked }));
  $("#rg-l-sites").checked = show.sites;
  $("#rg-l-sites").addEventListener("change", (e) => { show.sites = e.target.checked; saveLocal(); siteMarkers(); });

  map.on("click", (e) => { cursor = { lat: e.lngLat.lat, lon: e.lngLat.lng }; readout(); });
  let moveTimer;
  map.on("moveend", () => {
    siteMarkers();
    placeLabels();
    cellLabels();
    clearTimeout(moveTimer);
    moveTimer = setTimeout(() => { loadOverlays(); loadPlacefiles(); }, 600);
  });
  map.on("zoomend", setPlacefileFilters);
  const onSection = async (ev) => {
    if (!["radar", "location"].includes(ev.detail)) return;
    try {
      const next = await getJSON("/radar/state");
      if (!dead) await apply(next);
    } catch (_) { /* offline; the next event will try again */ }
  };
  window.addEventListener("termwx:section", onSection);

  map.on("load", async () => {
    if (dead) return;
    addOurLayers();
    setHome();
    siteMarkers();
    placeLabels();
    const attrib = ui.map.querySelector(".maplibregl-compact-show");
    if (attrib) attrib.classList.remove("maplibregl-compact-show");
    setProductOptions();
    legend();
    header();
    loadOverlays(true);
    loadPlacefiles(true);
    await loadMosaicStamp();
    await loadLoop(true);
  });
  map.on("error", (e) => { if (e && e.error && /openfreemap/.test(String(e.error.url || e.error.message))) toast("street map unavailable", true); });

  timers.push(setInterval(tick, TICK_MS));
  timers.push(setInterval(() => { if (!document.hidden) { loadLoop(); loadMosaicStamp(); } }, LOOP_EVERY));
  timers.push(setInterval(() => { if (!document.hidden) loadOverlays(true); }, OVERLAYS_EVERY));
  timers.push(setInterval(() => { if (!document.hidden) loadPlacefiles(true); }, PLACEFILES_EVERY));
  timers.push(setInterval(header, 30000));

  return () => {
    dead = true;
    timers.forEach(clearInterval);
    clearTimeout(moveTimer);
    root.removeEventListener("click", onClick);
    window.removeEventListener("termwx:section", onSection);
    map.remove();
  };
}
