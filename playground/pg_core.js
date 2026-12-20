/* ==========================================================================
   Playground Core Engine (book-agnostic)
   Zero-CDN pure ES6 sketch-SVG interactive lab framework, shared by every
   book in the series. Book-specific code lives in app.js, which must call
     PG.boot({
       book:     { slug, title, home },
       tabs:     [...],          // module objects ({render,next,prev,seek,reset})
       badges:   { id: {icon,name,desc} },
       stateFields: { tabIdx: ["field", ...] },
       tracesUrl: "./data/traces.json",  // optional
       onTraces:  (data) => {},          // optional
     });
   The engine owns: sketch SVG helpers, badges + chip + toast, playback bar,
   theme toggle, share-link, scene-card PNG, caption/status/explainer cards.
   ========================================================================== */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  /* -- Deterministic Sketch Helpers (stable per-shape seed, zero flicker) - */

  function hashSeed(str) {
    let h = 2166136261 >>> 0;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619) >>> 0;
    }
    return h || 1;
  }

  function mkRng(seed) {
    let a = (typeof seed === "string" ? hashSeed(seed) : seed) >>> 0;
    return function () {
      a = (a + 0x6d2b79f5) >>> 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function f1(n) {
    return Math.round(n * 10) / 10;
  }

  function toneVar(tone, part) {
    const t = tone || "slate";
    return `var(--${t}-${part})`;
  }

  function sketchLine(x1, y1, x2, y2, opts) {
    const o = opts || {};
    const rng = mkRng(o.seed || `L:${x1}:${y1}:${x2}:${y2}`);
    const j = o.jitter != null ? o.jitter : 1.4;
    const stroke = o.stroke || "var(--ink)";
    const sw = o.width || 2;
    const dash = o.dashed ? ` stroke-dasharray="${o.dashed === true ? "6 5" : o.dashed}"` : "";
    const j1 = (rng() - 0.5) * j;
    const j2 = (rng() - 0.5) * j;
    const j3 = (rng() - 0.5) * j;
    const j4 = (rng() - 0.5) * j;
    const mx = (x1 + x2) / 2 + (rng() - 0.5) * j * 2.2;
    const my = (y1 + y2) / 2 + (rng() - 0.5) * j * 2.2;
    const p1 = `M ${f1(x1 + j1)} ${f1(y1 + j2)} Q ${f1(mx)} ${f1(my)} ${f1(x2 + j3)} ${f1(y2 + j4)}`;
    let out = `<path d="${p1}" fill="none" stroke="${stroke}" stroke-width="${sw}" stroke-linecap="round"${dash}/>`;
    if (!o.single && !o.dashed) {
      const j5 = (rng() - 0.5) * j;
      const j6 = (rng() - 0.5) * j;
      const j7 = (rng() - 0.5) * j;
      const j8 = (rng() - 0.5) * j;
      const mx2 = (x1 + x2) / 2 + (rng() - 0.5) * j * 2.4;
      const my2 = (y1 + y2) / 2 + (rng() - 0.5) * j * 2.4;
      const p2 = `M ${f1(x1 + j5)} ${f1(y1 + j6)} Q ${f1(mx2)} ${f1(my2)} ${f1(x2 + j7)} ${f1(y2 + j8)}`;
      out += `<path d="${p2}" fill="none" stroke="${stroke}" stroke-width="${f1(sw * 0.65)}" stroke-opacity="0.45" stroke-linecap="round"/>`;
    }
    return out;
  }

  function sketchArrow(x1, y1, x2, y2, opts) {
    const o = opts || {};
    const stroke = o.stroke || "var(--ink)";
    const sw = o.width || 2;
    const head = o.head || 9;
    const ang = Math.atan2(y2 - y1, x2 - x1);
    const ex = x2 - Math.cos(ang) * 3;
    const ey = y2 - Math.sin(ang) * 3;
    const h1x = x2 - Math.cos(ang - 0.45) * head;
    const h1y = y2 - Math.sin(ang - 0.45) * head;
    const h2x = x2 - Math.cos(ang + 0.45) * head;
    const h2y = y2 - Math.sin(ang + 0.45) * head;
    return (
      sketchLine(x1, y1, ex, ey, o) +
      `<path d="M ${f1(h1x)} ${f1(h1y)} L ${f1(x2)} ${f1(y2)} L ${f1(h2x)} ${f1(h2y)}" fill="none" stroke="${stroke}" stroke-width="${sw}" stroke-linecap="round" stroke-linejoin="round"/>`
    );
  }

  function sketchRect(x, y, w, h, opts) {
    const o = opts || {};
    const rng = mkRng(o.seed || `R:${x}:${y}:${w}:${h}`);
    const j = o.jitter != null ? o.jitter : 1.3;
    const fill = o.fill || "var(--paper-card)";
    const stroke = o.stroke || "var(--ink)";
    const sw = o.width || 2;
    const rx = o.rx != null ? o.rx : 8;
    const dash = o.dashed ? ` stroke-dasharray="${o.dashed === true ? "6 4" : o.dashed}"` : "";
    const cls = o.cls ? ` class="${o.cls}"` : "";
    const data = o.data || "";
    const ja1 = (rng() - 0.5) * j;
    const jb1 = (rng() - 0.5) * j;
    const ja2 = (rng() - 0.5) * j;
    const jb2 = (rng() - 0.5) * j;
    const ja3 = (rng() - 0.5) * j;
    const jb3 = (rng() - 0.5) * j;
    const ja4 = (rng() - 0.5) * j;
    const jb4 = (rng() - 0.5) * j;
    let out = `<g${cls}${data}>`;
    if (o.shadow) {
      out += `<rect x="${f1(x + 3.5)}" y="${f1(y + 3.5)}" width="${f1(w)}" height="${f1(h)}" rx="${rx}" fill="var(--shadow-ink)"/>`;
    }
    const p1 = `M ${f1(x + ja1 + rx * 0.4)} ${f1(y + jb1)} L ${f1(x + w - ja2 - rx * 0.4)} ${f1(y + jb2)} Q ${f1(x + w - ja2)} ${f1(y + jb2)} ${f1(x + w - ja2)} ${f1(y + jb2 + rx)} L ${f1(x + w - ja3)} ${f1(y + h - jb3 - rx * 0.4)} Q ${f1(x + w - ja3)} ${f1(y + h - jb3)} ${f1(x + w - ja3 - rx)} ${f1(y + h - jb3)} L ${f1(x + ja4 + rx * 0.4)} ${f1(y + h - jb4)} Q ${f1(x + ja4)} ${f1(y + h - jb4)} ${f1(x + ja4)} ${f1(y + h - jb4 - rx)} L ${f1(x + ja1)} ${f1(y + jb1 + rx * 0.4)} Q ${f1(x + ja1)} ${f1(y + jb1)} ${f1(x + ja1 + rx * 0.4)} ${f1(y + jb1)} Z`;
    out += `<path d="${p1}" fill="${fill}" stroke="${stroke}" stroke-width="${sw}" stroke-linecap="round" stroke-linejoin="round"${dash}/>`;
    if (!o.dashed) {
      const ddx1 = (rng() - 0.5) * j;
      const ddy1 = (rng() - 0.5) * j;
      const ddx2 = (rng() - 0.5) * j;
      const ddy2 = (rng() - 0.5) * j;
      out += `<rect x="${f1(x + ddx1 + 0.8)}" y="${f1(y + ddy1 + 0.8)}" width="${f1(w + ddx2 - 1.6)}" height="${f1(h + ddy2 - 1.6)}" rx="${rx}" fill="none" stroke="${stroke}" stroke-width="${f1(sw * 0.5)}" stroke-opacity="0.35"/>`;
    }
    out += `</g>`;
    return out;
  }

  function sketchCircle(cx, cy, r, opts) {
    const o = opts || {};
    const rng = mkRng(o.seed || `C:${cx}:${cy}:${r}`);
    const fill = o.fill || "var(--paper-card)";
    const stroke = o.stroke || "var(--ink)";
    const sw = o.width || 2.2;
    const dash = o.dashed ? ` stroke-dasharray="${o.dashed === true ? "5 4" : o.dashed}"` : "";
    const cls = o.cls ? ` class="${o.cls}"` : "";
    const data = o.data || "";
    const ox = (rng() - 0.5) * 1.6;
    const oy = (rng() - 0.5) * 1.6;
    const s1 = (rng() - 0.5) * 1.2;
    const s2 = (rng() - 0.5) * 1.2;
    const s3 = (rng() - 0.5) * 1.2;
    const p1 = `M ${f1(cx - r + s1)} ${f1(cy)} A ${f1(r + s2)} ${f1(r - s2 / 2)} ${f1(40 + s3 * 18)} 1 1 ${f1(cx - r / 2 + s3)} ${f1(cy - r + s1)} A ${f1(r + s1 / 2)} ${f1(r - s3 / 2)} ${f1(80 - s2 * 14)} 1 1 ${f1(cx - r + s1)} ${f1(cy)}`;
    let out = `<g${cls}${data}>`;
    if (o.shadow) {
      out += `<circle cx="${f1(cx + 3)}" cy="${f1(cy + 3.5)}" r="${f1(r)}" fill="var(--shadow-ink)"/>`;
    }
    out += `<circle cx="${f1(cx)}" cy="${f1(cy)}" r="${f1(r)}" fill="none"/>`;
    out += `<path d="${p1}" fill="none" stroke="${stroke}" stroke-width="${sw}" stroke-linecap="round"${dash}/>`;
    if (!o.dashed) {
      const rx2 = r + (rng() - 0.3) * 1.3;
      const ry2 = r + (rng() - 0.7) * 1.3;
      out += `<ellipse cx="${f1(cx + ox * 0.9)}" cy="${f1(cy + oy * 0.9)}" rx="${f1(rx2)}" ry="${f1(ry2)}" fill="none" stroke="${stroke}" stroke-width="${f1(sw * 0.45)}" stroke-opacity="0.38"/>`;
    }
    out += `</g>`;
    return out;
  }

  function svgText(x, y, text, opts) {
    const o = opts || {};
    const anchor = o.anchor || "middle";
    const size = o.size || 13;
    const weight = o.weight || 600;
    const fill = o.fill || "var(--ink)";
    const fam =
      o.mono ? "var(--font-mono)" : o.hand ? "var(--font-hand)" : "var(--font-ui)";
    return `<text x="${f1(x)}" y="${f1(y)}" text-anchor="${anchor}" font-family="${fam}" font-size="${size}" font-weight="${weight}" fill="${fill}">${esc(text)}</text>`;
  }

  function measureApprox(text, size, mono) {
    const s = String(text || "");
    let px = 0;
    for (const ch of s) {
      px += /[\x00-\x7f]/.test(ch) ? (mono ? 0.62 : 0.56) : 1.02;
    }
    return px * size;
  }

  function sketchZigzag(x1, y1, x2, y2, opts) {
    const o = opts || {};
    const stroke = o.stroke || "var(--red-stroke)";
    const sw = o.width || 2.4;
    const dx = x2 - x1;
    const dy = y2 - y1;
    const ang = Math.atan2(dy, dx);
    const cx = dy * 0.7071;
    const cy = -dx * 0.7071;
    const pts = [
      `${f1(x1)},${f1(y1)}`,
      `${f1(x1 + dx * 0.26 - cx * 10)},${f1(y1 + dy * 0.26 - cy * 10)}`,
      `${f1(x1 + dx * 0.34 + cx * 10)},${f1(y1 + dy * 0.34 + cy * 10)}`,
      `${f1(x1 + dx * 0.5 - cx * 11)},${f1(y1 + dy * 0.5 - cy * 11)}`,
      `${f1(x1 + dx * 0.66 + cx * 12)},${f1(y1 + dy * 0.66 + cy * 12)}`,
      `${f1(x1 + dx * 0.76 - cx * 9)},${f1(y1 + dy * 0.76 - cy * 9)}`,
      `${f1(x2)},${f1(y2)}`,
    ];
    const hl = 10;
    const head = `M ${f1(x2 - Math.cos(ang - 0.5) * hl)} ${f1(y2 - Math.sin(ang - 0.5) * hl)} L ${f1(x2)} ${f1(y2)} L ${f1(x2 - Math.cos(ang + 0.5) * hl)} ${f1(y2 - Math.sin(ang + 0.5) * hl)}`;
    return (
      `<polyline points="${pts.join(" ")}" fill="none" stroke="${stroke}" stroke-width="${sw}" stroke-linejoin="round" stroke-linecap="round"/>` +
      `<path d="${head}" fill="none" stroke="${stroke}" stroke-width="${sw}" stroke-linecap="round" stroke-linejoin="round"/>`
    );
  }

  function sketchSpeechBubble(x, y, w, text, opts) {
    const o = opts || {};
    const tone = o.tone || "amber";
    const rng = mkRng(o.seed || `bub:${x}:${text}`);
    const j1 = (rng() - 0.5) * 1.2;
    const maxChars = Math.max(4, Math.floor((w - 26) / 12.5));
    const lines = [];
    let cur = String(text);
    while (cur.length > maxChars && lines.length < 3) {
      let cut = cur.slice(0, maxChars);
      const lp = Math.max(cut.lastIndexOf("，"), cut.lastIndexOf("、"), cut.lastIndexOf(" "), cut.lastIndexOf("。"));
      if (lp > maxChars * 0.4) cut = cut.slice(0, lp + 1);
      lines.push(cut);
      cur = cur.slice(cut.length);
    }
    lines.push(cur);
    const lineH = 17.5;
    const h = lines.length * lineH + 26;
    const outRect = `<rect x="${f1(x)}" y="${f1(y)}" width="${f1(w)}" height="${f1(h)}" rx="${o.rx || 8}" fill="${toneVar(tone, "fill")}" stroke="${toneVar(tone, "stroke")}" stroke-width="2"/>`;
    const tailX = Math.max(x + 24, Math.min(x + w - 24, o.tailX || x + w * 0.5));
    const tailY = o.tailY != null ? o.tailY : y - 1;
    let tail = "";
    if (Math.abs(tailY - y) > 3) {
      tail = `<path d="M ${f1(tailX - 7)} ${f1(y + 3)} Q ${f1(tailX + 2)} ${f1(y + 3)} ${f1(tailX + j1)} ${f1(tailY)} L ${f1(tailX + 8)} ${f1(y + 4)} Z" fill="${toneVar(tone, "fill")}" stroke="${toneVar(tone, "stroke")}" stroke-width="1.8" stroke-linejoin="round"/>`;
    }
    let txt = "";
    lines.forEach((ln, i) => {
      txt += svgText(x + 15 + j1, y + 20 + i * lineH, ln, { anchor: "start", size: o.size || 12, weight: 650, fill: toneVar(tone, "text") });
    });
    return `<g>${outRect}${tail}${txt}</g>`;
  }

  function formatTs(sec) {
    const s = Math.round(sec * 10) / 10;
    return s % 1 === 0 ? `${s}s` : `${parseFloat(s.toFixed(2))}s`;
  }

  function wrapSvg(vbW, vbH, inner) {
    return `<div class="svg-stage-wrap"><svg viewBox="0 0 ${vbW} ${vbH}" width="100%" role="img">${inner}</svg></div>`;
  }

  /* -- Badges (localStorage, per-book key) --------------------------------- */

  let BADGES = {};
  let BADGE_KEY = "pg-badges";

  function loadBadges() {
    try {
      return new Set(JSON.parse(localStorage.getItem(BADGE_KEY) || "[]"));
    } catch (_e) {
      return new Set();
    }
  }
  function saveBadges(set) {
    try {
      localStorage.setItem(BADGE_KEY, JSON.stringify([...set]));
    } catch (_e) { /* ignore */ }
  }
  function badgeCount() {
    return loadBadges().size;
  }
  function awardBadge(id) {
    if (!BADGES[id]) return;
    const set = loadBadges();
    if (set.has(id)) return;
    set.add(id);
    saveBadges(set);
    showBadgeToast(BADGES[id]);
    updateBadgeChip();
  }
  function showBadgeToast(b) {
    let host = $("badge-toast-host");
    if (!host) {
      host = document.createElement("div");
      host.id = "badge-toast-host";
      document.body.appendChild(host);
    }
    const el = document.createElement("div");
    el.className = "badge-toast badge-pop";
    el.innerHTML = `<div class="badge-toast-icon">${b.icon}</div><div class="badge-toast-body"><div class="badge-toast-title">解锁徽章 · ${esc(b.name)}</div><div class="badge-toast-desc">${esc(b.desc)}</div></div>`;
    host.appendChild(el);
    setTimeout(() => el.classList.add("badge-out"), 3400);
    setTimeout(() => el.remove(), 3900);
  }
  function updateBadgeChip() {
    const chip = $("badge-count-chip");
    if (chip) chip.textContent = `徽章 ${badgeCount()}/${Object.keys(BADGES).length}`;
  }

  /* -- Panel / caption card renderers -------------------------------------- */

  function renderStatusCard(statusKind, title, badge, metrics) {
    const cells = (metrics || [])
      .map(
        (m) =>
          `<div class="metric-box"><div class="metric-label">${esc(m.label)}</div><div class="metric-val ${m.cls || ""}">${esc(m.val)}</div></div>`
      )
      .join("");
    return `
      <div class="panel-heading"><span>实时不变量仪表盘</span></div>
      <div class="status-stamp ${statusKind}">
        <span>${esc(title)}</span>
        <span class="stamp-badge">${esc(badge)}</span>
      </div>
      <div class="metrics-grid">${cells}</div>
    `;
  }

  function renderExplainer(title, htmlBody, chapterHref, chapterLabel) {
    const link = chapterHref
      ? `<div class="chapter-link-row">
        <span style="font-size:11.5px;color:var(--ink-muted);">对照原书深入推导</span>
        <a class="chapter-link" href="${chapterHref}">${esc(chapterLabel)} →</a>
      </div>`
      : "";
    return `
      <h3 class="sticky-title">${esc(title)}</h3>
      <div class="sticky-body">${htmlBody}</div>
      ${link}
    `;
  }

  /* -- Global app state ------------------------------------------------------ */

  const appState = {
    tab: 0,
    playing: false,
    timer: null,
    speedMs: 1000,
    traces: null,
    tracesLoaded: false,
    tracesError: false,
  };

  let TABS = [];
  let BOOK = { slug: "book", title: "", home: "../" };
  let STATE_FIELDS = {};
  let TRACE_CFG = null;
  let THEME_KEY = "pg-theme";
  let CARD_PREFIX = "playground";

  function stopPlayback() {
    appState.playing = false;
    if (appState.timer) {
      clearInterval(appState.timer);
      appState.timer = null;
    }
    const btn = $("btn-play");
    if (btn) btn.textContent = "播放";
  }

  function setPlaybackUI(stepIdx, totalSteps, enabled) {
    const bar = $("playback-bar");
    if (!bar) return;
    bar.classList.toggle("hidden", !enabled);
    if (!enabled) return;
    const maxIdx = Math.max(0, totalSteps - 1);
    const slider = $("timeline-slider");
    slider.min = "0";
    slider.max = String(maxIdx);
    slider.value = String(Math.min(stepIdx, maxIdx));
    $("timeline-counter").textContent = `${Math.min(stepIdx + 1, totalSteps)} / ${totalSteps}`;
  }

  function setCaption(text, isAlert) {
    const el = $("stage-caption");
    if (!text) {
      el.classList.add("hidden");
      el.classList.remove("alert");
      el.textContent = "";
      return;
    }
    el.classList.remove("hidden");
    el.classList.toggle("alert", !!isAlert);
    el.textContent = text;
  }

  function currentTab() {
    return TABS[appState.tab];
  }

  function switchTab(idx) {
    stopPlayback();
    appState.tab = Math.max(0, Math.min(idx, TABS.length - 1));
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.tab) === appState.tab);
    });
    const t = currentTab();
    if (t && typeof t.applyQuery === "function") t.applyQuery(window.__pgQuery);
    if (t) t.render();
  }

  /* -- Theme & playback wiring ---------------------------------------------- */

  function initTheme() {
    const qTheme = new URLSearchParams(window.location.search).get("theme");
    const saved = qTheme || localStorage.getItem(THEME_KEY);
    const dark = saved === "dark";
    document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
    $("theme-icon").innerHTML = dark ? "&#9728;" : "&#9790;";
    $("theme-label").textContent = dark ? "浅色手账" : "深色手账";

    $("theme-toggle").onclick = () => {
      const isDark = document.documentElement.getAttribute("data-theme") === "dark";
      const next = isDark ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      localStorage.setItem(THEME_KEY, next);
      $("theme-icon").innerHTML = next === "dark" ? "&#9728;" : "&#9790;";
      $("theme-label").textContent = next === "dark" ? "浅色手账" : "深色手账";
    };
  }

  function initPlayback() {
    $("btn-play").onclick = () => {
      if (appState.playing) {
        stopPlayback();
      } else {
        appState.playing = true;
        $("btn-play").textContent = "暂停";
        appState.timer = setInterval(() => currentTab().next(), appState.speedMs);
      }
    };
    $("btn-next").onclick = () => {
      stopPlayback();
      currentTab().next();
    };
    $("btn-prev").onclick = () => {
      stopPlayback();
      currentTab().prev();
    };
    $("btn-reset").onclick = () => currentTab().reset();
    $("timeline-slider").oninput = (e) => {
      stopPlayback();
      currentTab().seek(Number(e.target.value));
    };
    $("speed-select").onchange = (e) => {
      appState.speedMs = Number(e.target.value) || 1000;
      if (appState.playing) {
        clearInterval(appState.timer);
        appState.timer = setInterval(() => currentTab().next(), appState.speedMs);
      }
    };
  }

  async function loadTraces() {
    const url = TRACE_CFG && TRACE_CFG.url;
    if (!url) return;
    let data = null;
    try {
      const resp = await fetch(url);
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      data = await resp.json();
    } catch (_err) {
      appState.tracesError = true;
      const notice = $("cors-notice");
      if (notice) notice.classList.remove("hidden");
      return;
    }
    appState.traces = data;
    appState.tracesLoaded = true;
    if (TRACE_CFG && typeof TRACE_CFG.onLoad === "function") TRACE_CFG.onLoad(data);
  }

  /* -- Shareable deep-state ------------------------------------------------- */

  function serializeTab(idx, tab) {
    const fields = STATE_FIELDS[idx] || [];
    const p = new URLSearchParams();
    p.set("tab", String(idx));
    fields.forEach((k) => {
      let v = tab[k];
      if (v === undefined || v === null) return;
      if (k === "sel" && Array.isArray(v)) v = v.join(",");
      if (k === "pick" && Array.isArray(v)) v = v.join("");
      p.set(k, typeof v === "boolean" ? (v ? "1" : "0") : String(v));
    });
    return p.toString();
  }

  function applyDeepState() {
    const q = window.__pgQuery;
    if (!q) return;
    const idx = appState.tab;
    const tab = currentTab();
    const fields = STATE_FIELDS[idx] || [];
    let touched = false;
    fields.forEach((k) => {
      const raw = q.get(k);
      if (raw == null) return;
      const cur = tab[k];
      let v = raw;
      if (typeof cur === "number") v = Number(raw);
      else if (typeof cur === "boolean") v = raw === "1" || raw === "true";
      else if (k === "sel" && raw.includes(",")) v = raw.split(",").map(Number);
      else if (k === "pick") v = raw.split("");
      tab[k] = v;
      touched = true;
    });
    if (touched && typeof tab.render === "function") tab.render();
  }

  /* -- Scene card PNG --------------------------------------------------------- */

  function currentSceneCaption() {
    const cap = $("stage-caption");
    return cap && !cap.classList.contains("hidden") ? cap.textContent.trim() : "";
  }

  function serializeParams(idx, tab) {
    const fields = STATE_FIELDS[idx] || [];
    const parts = [];
    fields.forEach((k) => {
      let v = tab[k];
      if (v === undefined || v === null) return;
      if (k === "sel" && Array.isArray(v)) v = v.join(",");
      if (k === "pick" && Array.isArray(v)) v = v.join("");
      parts.push(`${k}=${typeof v === "boolean" ? (v ? "on" : "off") : v}`);
    });
    return parts.slice(0, 6).join(" · ");
  }

  function wrapTextLines(text, maxChars, maxLines) {
    const lines = [];
    let cur = String(text || "");
    while (cur.length > maxChars && lines.length < maxLines) {
      let cut = cur.slice(0, maxChars);
      const lp = Math.max(cut.lastIndexOf("，"), cut.lastIndexOf("、"), cut.lastIndexOf(" "), cut.lastIndexOf("。"), cut.lastIndexOf("；"));
      if (lp > maxChars * 0.4) cut = cut.slice(0, lp + 1);
      lines.push(cut);
      cur = cur.slice(cut.length);
    }
    if (cur) lines.push(cur + (cur.length > maxChars ? "…" : ""));
    return lines.slice(0, maxLines);
  }

  function initSceneCardButton() {
    const btn = $("scene-card-btn");
    if (!btn) return;
    btn.onclick = () => {
      const stageSvg = document.querySelector("#stage-host svg");
      if (!stageSvg) { btn.textContent = "无画面"; setTimeout(() => { btn.innerHTML = "&#128247; 存为卡片"; }, 1500); return; }

      const idx = appState.tab;
      const title = ($("stage-title")?.textContent || "手绘交互游乐场").trim();
      const params = serializeParams(idx, currentTab());
      const caption = currentSceneCaption();
      const badgeTxt = `徽章 ${badgeCount()}/${Object.keys(BADGES).length}`;
      const theme = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
      const css = getComputedStyle(document.documentElement);
      const bg = css.getPropertyValue("--paper-bg").trim() || (theme === "dark" ? "#171923" : "#FCFBF7");
      const ink = css.getPropertyValue("--ink").trim() || (theme === "dark" ? "#EAE6DC" : "#2B2D42");
      const muted = css.getPropertyValue("--ink-muted").trim() || "#9AA3BC";
      const accent = css.getPropertyValue("--amber-stroke").trim() || "#B45309";

      const clone = stageSvg.cloneNode(true);
      clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
      const vb = stageSvg.getAttribute("viewBox") || "0 0 780 470";
      clone.setAttribute("viewBox", vb);
      const vbW = parseFloat(vb.split(" ")[2]) || 780;
      const vbH = parseFloat(vb.split(" ")[3]) || 470;

      const svgText = new XMLSerializer().serializeToString(clone);
      const svgB64 = "data:image/svg+xml;base64," + btoa(unescape(encodeURIComponent(svgText)));
      const img = new Image();
      img.onload = () => {
        try {
          const pad = 34;
          const capLines = wrapTextLines(caption, 46, 3);
          const capH = caption ? capLines.length * 20 + 18 : 0;
          const headerH = 92;
          const footerH = 44;
          const cardW = Math.max(vbW + pad * 2, 620);
          const cardH = headerH + vbH + 16 + capH + footerH + pad * 2;

          const canvas = document.createElement("canvas");
          const dpr = Math.min(2, window.devicePixelRatio || 1);
          canvas.width = cardW * dpr;
          canvas.height = cardH * dpr;
          canvas.style.width = cardW + "px";
          canvas.style.height = cardH + "px";
          const ctx = canvas.getContext("2d");
          ctx.scale(dpr, dpr);

          ctx.fillStyle = bg;
          ctx.fillRect(0, 0, cardW, cardH);
          ctx.strokeStyle = ink;
          ctx.lineWidth = 2.4;
          ctx.setLineDash([]);
          ctx.strokeRect(10, 10, cardW - 20, cardH - 20);

          ctx.fillStyle = accent;
          ctx.font = `800 22px "LXGW WenKai", "Kaiti SC", "STKaiti", "PingFang SC", sans-serif`;
          ctx.fillText(title, pad, pad + 28);
          ctx.fillStyle = muted;
          ctx.font = `600 12.5px ui-monospace, "SF Mono", Menlo, monospace`;
          const tabLabel = document.querySelectorAll(".tab-btn")[idx]?.querySelector(".tab-label")?.textContent?.trim() || `Tab ${idx + 1}`;
          ctx.fillText(`${BOOK.title} · ${tabLabel} · ${theme === "dark" ? "深色手账" : "浅色手账"}`, pad, pad + 52);

          const sx = pad;
          const sy = pad + headerH - 34;
          const availW = cardW - pad * 2;
          const scale = Math.min(availW / vbW, 1);
          const dW = vbW * scale;
          const dH = vbH * scale;
          ctx.drawImage(img, sx + (availW - dW) / 2, sy, dW, dH);

          let cy = sy + dH + 8;
          if (caption) {
            ctx.fillStyle = ink;
            ctx.font = `600 12px "PingFang SC", "Microsoft YaHei", sans-serif`;
            capLines.forEach((ln) => { cy += 20; ctx.fillText(ln, pad, cy); });
            cy += 18;
          } else {
            cy += 4;
          }

          ctx.strokeStyle = muted;
          ctx.lineWidth = 1.2;
          ctx.setLineDash([5, 4]);
          ctx.beginPath();
          ctx.moveTo(pad, cy + 6);
          ctx.lineTo(cardW - pad, cy + 6);
          ctx.stroke();
          ctx.setLineDash([]);
          ctx.fillStyle = muted;
          ctx.font = `600 11.5px ui-monospace, "SF Mono", Menlo, monospace`;
          ctx.fillText(params ? `参数 ${params}` : "默认参数", pad, cy + 28);
          ctx.fillStyle = accent;
          ctx.font = `800 12px "LXGW WenKai", "Kaiti SC", "PingFang SC", sans-serif`;
          ctx.fillText(badgeTxt, cardW - pad - 120, cy + 28);

          canvas.toBlob((blob) => {
            if (!blob) { btn.textContent = "生成失败"; setTimeout(() => { btn.innerHTML = "&#128247; 存为卡片"; }, 1600); return; }
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url;
            a.download = `${CARD_PREFIX}-${tabLabel.replace(/\s+/g, "-").replace(/[\\/:*?"<>|]/g, "")}-${idx + 1}.png`;
            document.body.appendChild(a);
            a.click();
            a.remove();
            URL.revokeObjectURL(url);
            btn.textContent = "已存 PNG";
            setTimeout(() => { btn.innerHTML = "&#128247; 存为卡片"; }, 1600);
          }, "image/png");
        } catch (err) {
          btn.textContent = "生成失败";
          setTimeout(() => { btn.innerHTML = "&#128247; 存为卡片"; }, 1600);
        }
      };
      img.onerror = () => { btn.textContent = "生成失败"; setTimeout(() => { btn.innerHTML = "&#128247; 存为卡片"; }, 1600); };
      img.src = svgB64;
    };
  }

  function initShareButton() {
    const btn = $("share-link-btn");
    if (!btn) return;
    btn.onclick = async () => {
      const idx = appState.tab;
      const qs = serializeTab(idx, currentTab());
      const url = `${window.location.origin}${window.location.pathname}?${qs}`;
      try {
        await navigator.clipboard.writeText(url);
        btn.textContent = "已复制！";
      } catch (_e) {
        window.prompt("复制当前现场链接：", url);
        btn.textContent = "已生成";
      }
      setTimeout(() => { btn.innerHTML = "&#128279; 分享现场"; }, 1600);
    };
  }

  function start() {
    initTheme();
    initPlayback();
    if ($("dismiss-notice")) {
      $("dismiss-notice").onclick = () => $("cors-notice").classList.add("hidden");
    }
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.onclick = () => switchTab(Number(btn.dataset.tab));
    });

    const params = new URLSearchParams(window.location.search);
    window.__pgQuery = params;
    const tabParam = params.get("tab");
    const initIdx = tabParam != null && !Number.isNaN(Number(tabParam)) ? Number(tabParam) : 0;
    switchTab(initIdx);
    applyDeepState();
    initShareButton();
    initSceneCardButton();
    updateBadgeChip();
    loadTraces();
  }

  function run() {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", start);
    } else {
      start();
    }
  }

  /* -- Public API ------------------------------------------------------------- */

  window.PG = {
    boot(cfg) {
      BOOK = cfg.book || BOOK;
      TABS = cfg.tabs || [];
      BADGES = cfg.badges || {};
      STATE_FIELDS = cfg.stateFields || {};
      BADGE_KEY = `${BOOK.slug}-pg-badges-v1`;
      THEME_KEY = `${BOOK.slug}-pg-theme`;
      CARD_PREFIX = BOOK.slug;
      TRACE_CFG = cfg.tracesUrl ? { url: cfg.tracesUrl, onLoad: cfg.onTraces } : null;
      run();
    },
    // re-exported helpers for book modules
    $, esc, f1, toneVar, mkRng, hashSeed,
    sketchLine, sketchArrow, sketchRect, sketchCircle, sketchZigzag, sketchSpeechBubble,
    svgText, measureApprox, formatTs, wrapSvg,
    renderStatusCard, renderExplainer,
    setCaption, setPlaybackUI, stopPlayback,
    awardBadge, badgeCount,
    appState,
    switchTab,
  };
})();
