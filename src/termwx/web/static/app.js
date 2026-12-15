// termwx web client: page routing, live updates over SSE, controls, the sky loop and the radar loop.
"use strict";
(() => {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const main = $("#page");
  const SECTIONS = window.TERMWX.sections;
  const TOPBAR_SECTIONS = ["location", "weather", "alerts", "settings"];
  const AUTO_RELOAD = { sats: 15000, aviation: 60000, drone: 60000, now: 120000 };
  let current = null;
  let cleanup = [];
  let reloadTimer = null;
  let autoTimer = null;
  let pendingReload = false;

  // ── width in monospace columns, so the server renders Rich panels to fit ──
  function measureCols() {
    const m = $("#measure");
    const charW = m.getBoundingClientRect().width / 10 || 7.5;
    const inner = Math.min(main.clientWidth, 1100) - 20 - 24 - 2; // main padding, card padding, borders
    const cols = Math.max(28, Math.min(140, Math.floor(inner / charW)));
    document.cookie = `cols=${cols}; path=/; max-age=31536000; samesite=strict`;
    return cols;
  }
  let cols = measureCols();
  let resizeTimer;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      const c = measureCols();
      if (c !== cols) { cols = c; loadPage(current, { keep: true }); }
    }, 250);
  });

  // ── toast ──
  let toastTimer;
  function toast(msg, err = false) {
    const t = $("#toast");
    t.textContent = msg;
    t.className = err ? "err" : "";
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (t.hidden = true), err ? 5000 : 2200);
  }

  // ── relative times ("5m ago") without a round-trip ──
  function ago(ts) {
    const s = (Date.now() - Date.parse(ts)) / 1000;
    if (!isFinite(s)) return "";
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m ago`;
    return `${Math.floor(s / 86400)}d ago`;
  }
  function tickTimes(root = document) {
    $$("time[data-ts]", root).forEach((t) => {
      t.textContent = (t.dataset.prefix || "") + ago(t.dataset.ts);
      t.title = new Date(t.dataset.ts).toLocaleString();
    });
  }
  setInterval(tickTimes, 30000);

  // ── pages ──
  function pageFromHash() {
    const h = location.hash.replace("#", "");
    return SECTIONS[h] ? h : main.dataset.first || "now";
  }

  function setActiveTab(page) {
    $$("#tabs [data-page]").forEach((a) => a.classList.toggle("active", a.dataset.page === page));
    if (["space", "radar", "settings"].includes(page)) $("#more-btn").classList.add("active");
  }

  // The server already rendered the first page into the shell; just wire it up.
  function adopt(page) {
    current = page;
    setActiveTab(page);
    afterRender(page);
  }

  function afterRender(page) {
    tickTimes(main);
    if ($("#sky", main)) cleanup.push(startSky($("#sky", main)));
    if ($("#radar", main)) cleanup.push(startRadarMap($("#radar", main)));
    if ($("#push-card", main)) setupPush($("#push-card", main));
    clearInterval(autoTimer);
    if (AUTO_RELOAD[page]) autoTimer = setInterval(() => !document.hidden && scheduleReload(0), AUTO_RELOAD[page]);
  }

  async function loadPage(page, { keep = false } = {}) {
    if (!page) return;
    const changed = page !== current;
    const open = keep ? new Set($$("details[open][data-key]", main).map((d) => d.dataset.key)) : null;
    const closed = keep ? new Set($$("details:not([open])[data-key]", main).map((d) => d.dataset.key)) : null;
    if (changed) {
      cleanup.forEach((f) => f());
      cleanup = [];
      current = page;
      setActiveTab(page);
      main.innerHTML = '<div class="loading">loading…</div>';
      window.scrollTo(0, 0);
    }
    let html;
    try {
      const r = await fetch(`/p/${page}?cols=${cols}`, { cache: "no-store" });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      html = await r.text();
    } catch (e) {
      if (changed) main.innerHTML = `<section class="card"><p class="warn">Could not load: ${e.message}</p></section>`;
      return;
    }
    if (page !== current) return; // navigated away meanwhile
    if (!changed) { cleanup.forEach((f) => f()); cleanup = []; }
    main.innerHTML = html;
    if (keep) {
      $$("details[data-key]", main).forEach((d) => {
        if (open.has(d.dataset.key)) d.open = true;
        else if (closed.has(d.dataset.key)) d.open = false;
      });
    }
    afterRender(page);
  }

  function busy() {
    const a = document.activeElement;
    return a && main.contains(a) && ["INPUT", "TEXTAREA", "SELECT"].includes(a.tagName);
  }

  function scheduleReload(delay = 400) {
    clearTimeout(reloadTimer);
    reloadTimer = setTimeout(() => {
      if (busy()) { pendingReload = true; return; }
      if (current === "radar") return; // the radar refreshes itself
      loadPage(current, { keep: true });
    }, delay);
  }
  main.addEventListener("focusout", () => setTimeout(() => {
    if (pendingReload && !busy()) { pendingReload = false; scheduleReload(0); }
  }, 50));

  let topTimer;
  function reloadTopbar() {
    clearTimeout(topTimer);
    topTimer = setTimeout(async () => {
      try {
        const r = await fetch("/f/topbar", { cache: "no-store" });
        if (r.ok) { $("#topbar").innerHTML = await r.text(); updateDot(); }
      } catch (_) { /* offline; SSE will tell us */ }
    }, 300);
  }
  function updateDot() { $("#tabs .dot").hidden = !$("#topbar .banner"); }

  window.addEventListener("hashchange", () => { closeSheet(); loadPage(pageFromHash()); });

  // ── live updates ──
  let es;
  let wasDown = false;
  function connect() {
    es = new EventSource("/events");
    es.onopen = () => {
      $("#conn").hidden = true;
      if (wasDown) { wasDown = false; scheduleReload(0); reloadTopbar(); }
    };
    es.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch (_) { return; }
      window.dispatchEvent(new CustomEvent("termwx:section", { detail: msg.section }));
      if ((SECTIONS[current] || []).includes(msg.section)) scheduleReload();
      if (TOPBAR_SECTIONS.includes(msg.section)) reloadTopbar();
    };
    es.onerror = () => { $("#conn").hidden = false; wasDown = true; };
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { scheduleReload(0); reloadTopbar(); }
  });

  // ── controls ──
  function numeric(v) { return v !== "" && !isNaN(v) && /^-?[\d.]+$/.test(v) ? Number(v) : v; }

  async function post(action, data = {}) {
    try {
      const r = await fetch(`/api/${action}`, {
        method: "POST", headers: { "Content-Type": "application/json", "X-Termwx": "1" }, body: JSON.stringify(data),
      });
      const body = await r.json().catch(() => ({}));
      if (!r.ok || body.ok === false) { toast(body.error || `HTTP ${r.status}`, true); return null; }
      return body;
    } catch (e) {
      toast(`offline: ${e.message}`, true);
      return null;
    }
  }

  const CONFIRM = { refresh: "Refreshing…", "sats/update": "Updating TLEs…", favorite: null };
  async function act(action, data) {
    const res = await post(action, data);
    if (!res) return;
    if (action === "favorite") toast(res.favorite ? "★ Saved" : "Removed from favorites");
    else if (CONFIRM[action]) toast(CONFIRM[action]);
    scheduleReload(150);
    reloadTopbar();
  }

  document.addEventListener("click", async (e) => {
    const loc = e.target.closest("[data-loc]");
    if (loc) {
      e.preventDefault();
      if (await post("location", JSON.parse(loc.dataset.loc))) { toast("Location changed"); location.hash = "#now"; reloadTopbar(); }
      return;
    }
    if (e.target.closest("[data-gps]")) { e.preventDefault(); useGps(); return; }
    const btn = e.target.closest("button[data-action]");
    if (!btn || btn.closest("form[data-action]") && btn.type === "submit") return;
    e.preventDefault();
    const data = {};
    for (const [k, v] of Object.entries(btn.dataset)) if (k !== "action") data[k] = numeric(v);
    closeSheet();
    act(btn.dataset.action, data);
  });

  document.addEventListener("submit", async (e) => {
    const form = e.target;
    if (form.matches("[data-search]")) { e.preventDefault(); search(form); return; }
    if (!form.matches("[data-action]")) return;
    e.preventDefault();
    const data = {};
    new FormData(form).forEach((v, k) => (data[k] = k === "track" || k === "icao" || k === "value" ? v : numeric(v)));
    if (form.dataset.action === "runway") {
      data.value = (data.hdg || "").trim() || data.value;
      delete data.hdg;
    }
    document.activeElement && document.activeElement.blur();
    await act(form.dataset.action, data);
    if (form.dataset.action === "sats/settings") toast("Tracker settings saved");
  });

  document.addEventListener("change", (e) => {
    if (e.target.matches("select[data-autosubmit]")) e.target.form.requestSubmit();
  });

  async function search(form) {
    const q = form.q.value.trim();
    const ul = $("#results");
    if (!q) return;
    ul.innerHTML = '<li class="dim">searching…</li>';
    try {
      const r = await fetch(`/api/search?q=${encodeURIComponent(q)}`);
      const body = await r.json();
      if (!r.ok) throw new Error(body.error || r.status);
      ul.innerHTML = "";
      if (!body.results.length) ul.innerHTML = '<li class="dim">no places found</li>';
      for (const res of body.results) {
        const li = document.createElement("li");
        const b = document.createElement("button");
        b.type = "button";
        b.dataset.loc = JSON.stringify(res);
        b.textContent = `${res.label} `;
        const s = document.createElement("small");
        s.className = "dim";
        s.textContent = `${res.country || ""} ${res.coords}`;
        b.append(s);
        li.append(b);
        ul.append(li);
      }
    } catch (err) {
      ul.innerHTML = "";
      toast(`search failed: ${err.message}`, true);
    }
  }

  function useGps() {
    if (!navigator.geolocation) { toast("This browser can't share its location", true); return; }
    if (!window.isSecureContext) { toast("Location needs HTTPS — open termwx through tailscale serve", true); return; }
    toast("Finding you…");
    navigator.geolocation.getCurrentPosition(async (pos) => {
      const q = `${pos.coords.latitude.toFixed(4)},${pos.coords.longitude.toFixed(4)}`;
      try {
        const r = await fetch(`/api/search?q=${encodeURIComponent(q)}`);
        const body = await r.json();
        if (!body.results || !body.results.length) throw new Error("no place found");
        if (await post("location", body.results[0])) { toast(`Location: ${body.results[0].label}`); location.hash = "#now"; reloadTopbar(); }
      } catch (e) { toast(`location failed: ${e.message}`, true); }
    }, (err) => toast(`location failed: ${err.message}`, true), { enableHighAccuracy: false, timeout: 15000, maximumAge: 300000 });
  }

  // ── More sheet ──
  function closeSheet() { $("#sheet").hidden = true; }
  $("#more-btn").addEventListener("click", () => { $("#sheet").hidden = !$("#sheet").hidden; });
  $("#sheet").addEventListener("click", (e) => { if (e.target.id === "sheet" || e.target.closest("a")) closeSheet(); });

  // ── the animated ASCII sky (frames rendered by the TUI's scene code) ──
  function startSky(el) {
    const pre = $("pre", el);
    let frames = [], i = 0, tick = 0, fps = 8, timer = null, loading = false, stopped = false;
    const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
    async function more() {
      if (loading || stopped) return;
      loading = true;
      try {
        const r = await fetch(`/scene?tick=${tick}&n=${reduce ? 1 : 64}&cols=${cols}`, { cache: "no-store" });
        const body = await r.json();
        fps = body.fps || 8;
        tick += body.frames.length;
        frames = frames.slice(i).concat(body.frames);
        i = 0;
      } catch (_) { /* keep looping what we have */ }
      loading = false;
    }
    function step() {
      if (document.hidden || !frames.length) return;
      pre.innerHTML = frames[Math.min(i, frames.length - 1)];
      if (reduce) return;
      i++;
      if (frames.length - i < 16) more();
      if (i >= frames.length) i = frames.length - 1;
    }
    more().then(() => { step(); if (!reduce) timer = setInterval(step, 1000 / fps); });
    return () => { stopped = true; clearInterval(timer); };
  }

  // ── radar ──
  // The interactive map (static/radar.js, MapLibre + WebGL2), loaded only on this page.
  // Without WebGL2, or if the module can't load, fall back to server-drawn frames.
  function startRadarMap(root) {
    let stop = null, dead = false;
    const fallback = (why) => {
      if (dead) return;
      if (why) console.warn("radar map unavailable, using images:", why);
      $("#rg", root).hidden = true;
      const png = $("#radar-png", root);
      png.hidden = false;
      stop = startRadar(png);
    };
    const hasGL = (() => { try { return !!document.createElement("canvas").getContext("webgl2"); } catch (_) { return false; } })();
    if (!hasGL) { fallback(); return () => { dead = true; if (stop) stop(); }; }
    import(`/static/radar.js?v=${window.TERMWX.version}`)
      .then((m) => (dead ? null : m.start($("#rg", root), { post, toast })))
      .then((s) => { if (dead && s) s(); else if (s) stop = s; })
      .catch((e) => fallback(e));
    return () => { dead = true; if (stop) stop(); };
  }

  function startRadar(root) {
    const img = $("#radar-img", root), map = $("#radar-map", root), msg = $("#radar-msg", root);
    const label = $("#radar-time", root), scrub = $("#radar-scrub", root), legend = $("#radar-legend", root);
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    let view = null, frames = [], idx = 0, playing = true, hold = 0, timer = null, refresh = null, stopped = false;
    const cache = new Map();

    function size() {
      const r = map.getBoundingClientRect();
      return { w: Math.round(r.width * dpr), h: Math.round(r.height * dpr) };
    }
    function url(t) {
      return `/radar/frame.png?lat=${view.lat}&lon=${view.lon}&span=${view.span}&w=${view.w}&h=${view.h}&t=${t}&scale=${dpr}`;
    }
    function fmt(stamp) {
      const d = new Date(Date.UTC(+stamp.slice(0, 4), +stamp.slice(4, 6) - 1, +stamp.slice(6, 8), +stamp.slice(8, 10), +stamp.slice(10, 12)));
      return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    }
    function show() {
      if (!frames.length) return;
      const t = frames[idx];
      const im = cache.get(t);
      if (im && im.complete && im.naturalWidth) img.src = im.src;
      label.textContent = `${fmt(t)} · ${idx + 1}/${frames.length}${playing ? "" : " ⏸"} · ${view.span} mi`;
      scrub.value = idx;
    }
    function preload() {
      // newest first so the current picture shows right away
      [...frames].reverse().forEach((t) => {
        if (cache.has(t)) return;
        const im = new Image();
        im.decoding = "async";
        im.onload = () => { if (frames[idx] === t) show(); };
        im.src = url(t);
        cache.set(t, im);
      });
    }
    async function meta(extra = "") {
      const { w, h } = size();
      const base = view ? `lat=${view.lat}&lon=${view.lon}&span=${view.span}&` : "";
      try {
        const r = await fetch(`/radar/meta?${base}w=${w}&h=${h}${extra}`, { cache: "no-store" });
        const m = await r.json();
        if (stopped) return;
        if (!m.covered || m.error || !m.frames.length) {
          msg.textContent = m.message || m.error || "no radar frames";
          label.textContent = "";
          return;
        }
        msg.textContent = "";
        const moved = !view || ["lat", "lon", "span", "w", "h"].some((k) => view[k] !== m.view[k]);
        view = m.view;
        if (moved) cache.clear();
        frames = m.frames;
        idx = frames.length - 1;
        scrub.max = frames.length - 1;
        legend.innerHTML = "";
        const add = (text, color) => { const s = document.createElement("span"); s.style.setProperty("--c", color); s.textContent = text; legend.append(s); };
        m.dbz.forEach((d) => add(`${d.dbz}`, d.color));
        m.warnings.forEach((w) => add(w.event, w.color));
        if (m.tfrs) add(`${m.tfrs} TFR${m.tfrs > 1 ? "s" : ""}`, "#bf5af2");
        preload();
        show();
      } catch (e) { msg.textContent = `radar unavailable: ${e.message}`; }
    }
    function tickLoop() {
      if (!playing || frames.length < 2 || document.hidden) return;
      if (idx === frames.length - 1) { if (++hold < 3) return; hold = 0; idx = 0; } else idx++;
      show();
    }

    // drag to pan, pinch to zoom
    const pts = new Map();
    let start = null, pinch0 = null;
    map.addEventListener("pointerdown", (e) => {
      map.setPointerCapture(e.pointerId);
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pts.size === 1) start = { x: e.clientX, y: e.clientY };
      if (pts.size === 2) { const [a, b] = [...pts.values()]; pinch0 = Math.hypot(a.x - b.x, a.y - b.y); }
    });
    map.addEventListener("pointermove", (e) => {
      if (!pts.has(e.pointerId)) return;
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pts.size === 1 && start) img.style.transform = `translate(${e.clientX - start.x}px, ${e.clientY - start.y}px)`;
      if (pts.size === 2 && pinch0) {
        const [a, b] = [...pts.values()];
        img.style.transform = `scale(${Math.hypot(a.x - b.x, a.y - b.y) / pinch0})`;
      }
    });
    const end = (e) => {
      if (!pts.has(e.pointerId)) return;
      const r = map.getBoundingClientRect();
      if (pts.size === 2 && pinch0) {
        const [a, b] = [...pts.values()];
        const k = Math.hypot(a.x - b.x, a.y - b.y) / pinch0;
        pinch0 = null; start = null;
        pts.clear();
        img.style.transform = "";
        if (k > 1.25) meta("&zoom=1"); else if (k < 0.8) meta("&zoom=-1");
        return;
      }
      pts.delete(e.pointerId);
      if (start && pts.size === 0) {
        const dx = (start.x - e.clientX) / r.width, dy = (start.y - e.clientY) / r.height;
        start = null;
        img.style.transform = "";
        if (Math.abs(dx) > 0.03 || Math.abs(dy) > 0.03) meta(`&dx=${dx.toFixed(3)}&dy=${dy.toFixed(3)}`);
      }
    };
    map.addEventListener("pointerup", end);
    map.addEventListener("pointercancel", end);

    root.addEventListener("click", (e) => {
      const b = e.target.closest("[data-radar]");
      if (!b) return;
      const what = b.dataset.radar;
      if (what === "play") { playing = !playing; hold = 0; show(); }
      else if (what === "zoom") meta(`&zoom=${b.dataset.step}`);
      else if (what === "home") { const span = view && view.span; view = null; meta(span ? `&span=${span}` : ""); }
    });
    scrub.addEventListener("input", () => { playing = false; idx = +scrub.value; show(); });

    meta();
    timer = setInterval(tickLoop, 600);
    refresh = setInterval(() => !document.hidden && meta(), 5 * 60 * 1000);
    return () => { stopped = true; clearInterval(timer); clearInterval(refresh); };
  }

  // ── phone notifications (web/push.py, sw.js) ──
  function b64uBytes(s) {
    const raw = atob((s + "=".repeat((4 - (s.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  }
  function sameKey(sub, key) {
    const k = sub && sub.options && sub.options.applicationServerKey;
    if (!k) return true; // can't tell: assume it's ours
    const a = new Uint8Array(k), b = b64uBytes(key);
    return a.length === b.length && a.every((x, i) => x === b[i]);
  }
  /** A browser push call that may never answer (no push service connection): give up after ms. */
  function within(promise, ms, what) {
    return Promise.race([promise, new Promise((_, no) => setTimeout(() => no(new Error(what)), ms))]);
  }
  /** Ask again when a call goes unanswered: Firefox drops a push call made just as the worker starts. */
  async function retrying(fn, tries, ms, what) {
    for (let i = 1; ; i++) {
      try { return await within(fn(), ms, what); } catch (e) { if (i >= tries) throw e; }
    }
  }
  async function setupPush(card) {
    if (card.dataset.push !== "on") return;
    const status = $("#push-status", card), on = $("#push-on", card), off = $("#push-off", card), test = $("#push-test", card);
    const show = (text, state) => {
      status.textContent = text;
      status.className = state === "on" ? "good" : state === "bad" ? "warn" : "dim";
      on.hidden = state === "on" || state === "bad" || state === "none";
      off.hidden = test.hidden = state !== "on";
    };
    const ios = /iPhone|iPad|iPod/.test(navigator.userAgent);
    const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
    if (!window.isSecureContext || !("serviceWorker" in navigator) || !("PushManager" in window) || !("Notification" in window)) {
      show(ios && !standalone
        ? "On iPhone and iPad, notifications only work from the home screen: tap Share → Add to Home Screen, open termwx from there, and come back here."
        : "This browser can't receive push notifications (it needs HTTPS, as through tailscale serve).", "none");
      return;
    }
    let info, reg, sub;
    try {
      info = await (await fetch("/push/key", { cache: "no-store" })).json();
      reg = await within(navigator.serviceWorker.ready, 10000, "the app's background worker isn't running; reload the page");
      sub = await retrying(() => reg.pushManager.getSubscription(), 4, 4000, "the browser's push service isn't answering");
    } catch (e) { show(`Couldn't check notifications: ${e.message}`, "bad"); return; }
    if (!info.available) { show("This server can't send notifications: install termwx[web].", "none"); return; }
    if (sub && !sameKey(sub, info.key)) { await sub.unsubscribe().catch(() => {}); sub = null; }
    if (Notification.permission === "denied") {
      show("Notifications are blocked for this site. Allow them in the browser's (or iOS Settings → termwx) notification settings.", "bad");
      return;
    }
    if (sub) {
      const st = await post("push/status", { endpoint: sub.endpoint });
      if (st && !st.subscribed) await post("push/subscribe", { subscription: sub.toJSON(), quiet: true }); // the server forgot it
      show(`Alerts are on for this device (${st ? st.devices : "?"} device${st && st.devices === 1 ? "" : "s"} in all).`, "on");
    } else {
      show("Alerts are off for this device. Turn them on to hear about warnings with termwx closed.", "off");
    }
    on.onclick = async () => {
      on.disabled = true;
      try {
        const perm = await Notification.requestPermission();
        if (perm !== "granted") { show("Notifications weren't allowed. Allow them in the browser's settings to turn alerts on.", "bad"); return; }
        sub = await retrying(() => reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64uBytes(info.key) }),
          3, 15000, "the browser's push service isn't answering; try again in a minute");
        const r = await post("push/subscribe", { subscription: sub.toJSON(), label: navigator.userAgent.slice(0, 80) });
        if (r) show(r.delivered ? "Alerts are on. You should have a notification saying so." : "Alerts are on, but the test didn't go through: try Send a test.", "on");
      } catch (e) {
        show(`Couldn't turn alerts on: ${e.message}`, "bad");
      } finally { on.disabled = false; }
    };
    off.onclick = async () => {
      if (sub) { await post("push/unsubscribe", { endpoint: sub.endpoint }); await sub.unsubscribe().catch(() => {}); sub = null; }
      show("Alerts are off for this device.", "off");
    };
    test.onclick = async () => {
      if (!sub) return;
      const r = await post("push/test", { endpoint: sub.endpoint });
      if (r) toast(r.delivered ? "Test sent" : "The push service didn't accept it", !r.delivered);
    };
  }

  // ── start ──
  updateDot();
  const first = pageFromHash();
  if (first === main.dataset.first) adopt(first); else loadPage(first);
  // First visit: the server guessed our width in columns; re-render if it guessed wrong.
  if (first === main.dataset.first && +main.dataset.cols !== cols) loadPage(first, { keep: true });
  connect();
  if ("serviceWorker" in navigator && window.isSecureContext) navigator.serviceWorker.register("/sw.js").catch(() => {});
})();
