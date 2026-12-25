/* ============================================================================
   Onça Design System v2 — shared runtime (buildless, no framework).
   Reusable across all six context views. Pure helpers + primitives only;
   each screen supplies its own render() and lead order.
   ============================================================================ */
(function (global) {
  "use strict";

  /* ---- escaping / formatting ------------------------------------------- */
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  // ISO -> DD/MM/AAAA for display (#399/#400: one PT-BR format across /exec, /sample and /docs);
  // values/keys stay ISO for sort/filter.
  function fmtDate(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
    return m ? `${m[3]}/${m[2]}/${m[1]}` : String(iso || "");
  }

  /* ---- threat tier taxonomy (shared with the live site) ---------------- */
  const TIERS = [
    { min: 0.85, key: "crit", label: "CRÍTICO", g: "▲" },
    { min: 0.65, key: "high", label: "ALTO",    g: "◆" },
    { min: 0.40, key: "med",  label: "MÉDIO",   g: "●" },
    { min: 0.00, key: "low",  label: "BAIXO",   g: "▬" },
  ];
  const tierOf = (s) => TIERS.find((t) => (s ?? 0) >= t.min) || TIERS[TIERS.length - 1];
  // A tier badge always pairs color + glyph + word (never color alone).
  function tierBadge(score) {
    const t = tierOf(score);
    // #400: say what the word grades — the signal's relevance in its sector, not a risk rating
    const pct = Math.round((Number(score) || 0) * 100);
    return `<span class="badge badge--${t.key}" title="relevância do sinal no setor: ${t.label.toLowerCase()} (${pct}/100). Compare cartões do mesmo setor; não é nota de risco."><span class="g" aria-hidden="true">${t.g}</span>${t.label}</span>`;
  }

  /* ---- confidence heat (0..1 -> 5 ordinal tiers) ----------------------- */
  function heat(conf) {
    const c = Number(conf) || 0;
    const pct = Math.round(c * 100);
    const t = c >= 0.9 ? 5 : c >= 0.8 ? 4 : c >= 0.7 ? 3 : c >= 0.6 ? 2 : 1;
    return `<span class="heat t${t}" title="confiança ${pct}%">${pct}%</span>`;
  }

  /* ---- source labelling ------------------------------------------------ */
  const SOURCE_LABELS = {
    "bcb.gov.br": "BCB", "dados.cvm.gov.br": "CVM", "rad.cvm.gov.br": "CVM",
    "sec.gov": "SEC", "news.google.com": "Google Notícias",
    "valor.globo.com": "Valor Econômico", "moneytimes.com.br": "Money Times",
  };
  function hostOf(url) {
    try { return new URL(url).hostname.replace(/^www\./, ""); }
    catch (e) { return String(url || ""); }
  }
  // #400: a dataset landing page is named as what it is — the open-data set, not the record
  const sourceLabel = (url) => {
    const h = hostOf(url), base = SOURCE_LABELS[h] || h;
    return /\/dataset\/[^/?#]+\/?$/.test(String(url || "").split(/[?#]/)[0]) ? base + " · dados abertos" : base;
  };

  /* ---- citation model (proven footnote idiom from the live site) ------- */
  // Every synthesized claim shows its clickable source. Citations with no http
  // URL (internal signal ids) carry no link — that ABSENCE is itself the
  // exception signal the admin view surfaces, never hidden.
  function citationModel(f) {
    const strip = (u) => String(u || "").replace(/[)\].,;:!?]+$/, "");
    const isHttp = (u) => typeof u === "string" && /^https?:\/\//i.test(u);
    const entries = [];
    const numByUrl = new Map();
    // A citation may carry its publisher (`label`): a Google News redirect then shows as
    // "Estadão" (via Google Notícias in the tooltip) instead of one opaque "Google Notícias" pile.
    const add = (url, label, via) => {
      const k = strip(url);
      if (numByUrl.has(k)) return numByUrl.get(k);
      const n = entries.length + 1;
      numByUrl.set(k, n);
      entries.push({ n, url, label: label || sourceLabel(url), via: via || "" });
      return n;
    };
    // #417: the source of "o que aconteceu" comes first; the longer text may not have cited it
    const cites = ((f.brief && f.brief.citations) || []).concat(f.citations || []);
    cites.forEach((c) => { if (isHttp(c.url)) add(c.url, c.label, c.via); });
    // #290: a structured BCB record (id only, no URL) links to its public dataset page, so a card
    // built from open data still names and links its source. Several ids of one dataset share a line.
    cites.forEach((c) => {
      const d = !isHttp(c.url) && DATASET_PAGES[String(c.id || "").split(":")[0]];
      if (d) add(d[1], d[0], "dados abertos");
    });
    return { entries, numByUrl, strip, add, isHttp };
  }
  const DATASET_PAGES = {
    "pix": ["Banco Central — Estatísticas do Pix", "https://dadosabertos.bcb.gov.br/dataset/pix"],
    "juros-d": ["Banco Central — Taxas de juros por instituição",
      "https://dadosabertos.bcb.gov.br/dataset/taxas-de-juros-de-operacoes-de-credito"],
    "bcb-auth": ["Banco Central — Instituições em funcionamento",
      "https://dadosabertos.bcb.gov.br/dataset/relacao-de-instituicoes-em-funcionamento-no-pais"],
    "market": ["Banco Central — IF.data", "https://www3.bcb.gov.br/ifdata/"],
  };
  // #290: the feed carries one card per day for the same id (the weekly view), so an id → card map
  // must keep the NEWEST copy — last-wins kept the oldest, and the drawer showed a stale card.
  function newestById(cards) {
    const out = {}, key = (c) => String(c.date || "") + "|" + String(c.run_at || "");  // ISO: sorts as text
    (cards || []).forEach((c) => { const o = out[c.id]; if (!o || key(c) > key(o)) out[c.id] = c; });
    return out;
  }
  const URL_RE = /https?:\/\/[^\s<>]+/g;
  function linkifyNarrative(text, model) {
    // #400: tokens from the synthesis prompt that older narratives echoed ("Source: <url>", "[NOVO]")
    text = String(text || "").replace(/\bSources?:\s*/g, "Fonte: ").replace(/\s*\[NOVO\]/g, "");
    let out = "", last = 0, m;
    URL_RE.lastIndex = 0;
    while ((m = URL_RE.exec(text))) {
      out += esc(text.slice(last, m.index));
      let url = m[0], trail = "";
      const tm = url.match(/[)\].,;:!?]+$/);
      if (tm) { trail = tm[0]; url = url.slice(0, -trail.length); }
      const n = model.numByUrl.get(model.strip(url)) || model.add(url);
      out += `<sup class="sup"><a href="${esc(url)}" target="_blank" rel="noopener">[${n}]</a></sup>` + esc(trail);
      last = m.index + m[0].length;
    }
    return out + esc(text.slice(last));
  }
  function citationFooter(model) {
    if (!model.entries.length) return "";
    const groups = new Map();
    model.entries.forEach((e) => {
      let g = groups.get(e.label);
      if (!g) { g = { label: e.label, refs: [] }; groups.set(e.label, g); }
      g.refs.push(e);
    });
    return `<div class="cites">` + [...groups.values()].map((g) => {
      const refs = g.refs.map((e) => e.url
        ? `<a class="refnum" href="${esc(e.url)}" target="_blank" rel="noopener"${e.via ? ` title="via ${esc(e.via)}"` : ""}>[${e.n}]</a>`
        : `<span class="refnum dead">[${e.n}]</span>`).join(" ");
      return `<span class="cite-grp"><span class="src">${esc(g.label)}</span> ${refs}</span>`;
    }).join("") + `</div>`;
  }

  /* ---- inline SVG sparkline (hand-rolled idiom, no chart lib) ----------- */
  // Encodes trend by LINE SHAPE + baseline, not color alone. Degenerate
  // input (0 or 1 point, or all-equal) renders an honest flat baseline with a
  // label rather than a misleading spike.
  function sparkline(values, opts) {
    opts = opts || {};
    const w = opts.w || 120, h = opts.h || 24, pad = 2;
    // A fixed-height, width-filling sparkline: preserveAspectRatio="none" lets the
    // SVG stretch to its column while CSS pins the height; vector-effect keeps the
    // stroke crisp under that non-uniform scale.
    const par = opts.fill === false ? "" : ' preserveAspectRatio="none"';
    const vals = (values || []).map((v) => Number(v) || 0);
    if (vals.length < 2) {
      return `<svg viewBox="0 0 ${w} ${h}"${par} role="img" aria-label="sem série suficiente">
        <line x1="${pad}" y1="${h - pad}" x2="${w - pad}" y2="${h - pad}"
          stroke="var(--border-2)" stroke-width="1" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/></svg>`;
    }
    const max = Math.max(...vals), min = Math.min(...vals);
    const span = max - min || 1;
    const stepX = (w - pad * 2) / (vals.length - 1);
    const pts = vals.map((v, i) => {
      const x = pad + i * stepX;
      const y = (max === min)
        ? h - pad - 1
        : h - pad - ((v - min) / span) * (h - pad * 2);
      return [x, y];
    });
    const d = pts.map((p, i) => (i ? "L" : "M") + p[0].toFixed(1) + " " + p[1].toFixed(1)).join(" ");
    const stroke = opts.stroke || "var(--cat-steel)";
    // baseline reference (zero) so a flat-low series reads as "quiet", not blank.
    const zeroY = (max === min) ? h - pad - 1 : h - pad - ((0 - min) / span) * (h - pad * 2);
    return `<svg viewBox="0 0 ${w} ${h}"${par} role="img" aria-label="${esc(opts.label || "série")}">
      <line x1="${pad}" y1="${zeroY.toFixed(1)}" x2="${w - pad}" y2="${zeroY.toFixed(1)}"
        stroke="var(--border)" stroke-width="1" vector-effect="non-scaling-stroke"/>
      <path d="${d}" fill="none" stroke="${stroke}" stroke-width="1.75"
        stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>
    </svg>`;
  }

  /* ---- theme -------------------------------------------------------------
     Persist per-user; default follows OS, falls back to dark (the war-room
     default of the live site). */
  const THEME_KEY = "onca.theme.v2";
  function initTheme() {
    let t = null;
    try { t = localStorage.getItem(THEME_KEY); } catch (e) {}
    if (!t) {
      const mq = global.matchMedia && global.matchMedia("(prefers-color-scheme: light)");
      t = mq && mq.matches ? "light" : "dark";
    }
    document.documentElement.setAttribute("data-theme", t);
    return t;
  }
  function toggleTheme() {
    const cur = document.documentElement.getAttribute("data-theme");
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try { localStorage.setItem(THEME_KEY, next); } catch (e) {}
    return next;
  }

  /* ---- CloudFront OAC / SigV4 payload hash (WAF Phase 0) ---------------
     The /api/review, /api/run/, /api/quotes, /api/registry and /api/act paths are
     Lambda function URLs whose AuthType is AWS_IAM: CloudFront signs each origin
     request with SigV4 through Origin Access Control, and the underlying
     *.lambda-url.*.on.aws hostname refuses anything unsigned. Lambda function URLs
     do NOT accept UNSIGNED-PAYLOAD and CloudFront will not hash the body for us, so
     the VIEWER must send the SHA-256 of the request body in `x-amz-content-sha256`;
     CloudFront folds that header into the signature. Omit it and every POST returns
     InvalidSignatureException. The origin request policy is
     ALL_VIEWER_EXCEPT_HOST_HEADER, so the header reaches the signer untouched.

     The JWT paths (/api/ask, /api/gaps, /api/feed) hit the API Gateway HTTP API
     instead of a function URL and must use a plain fetch. ---------------------- */
  const EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
  async function sha256Hex(body) {
    if (!body) return EMPTY_SHA256;                  // GET / bodiless POST
    const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
    return Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");
  }
  // fetch() for a function-URL-backed path. Falls back to a plain fetch where
  // crypto.subtle is missing (a non-secure context, e.g. the file opened locally) —
  // there is no CloudFront on that path either, so there is nothing to sign for.
  // #213: operator control-plane paths (/api/act, /api/run, /api/review) need the operator
  // secret at the edge, not just the shared basic-auth. Operator pages carry it as ?opkey=;
  // forward it as a header (CloudFront checks then strips it). Tenant pages have no ?opkey.
  function opkeyHeader() {
    try { const k = new URLSearchParams(global.location.search).get("opkey");
          return k ? { "x-onca-opkey": k } : {}; } catch (e) { return {}; }
  }
  async function oacFetch(path, opts) {
    const o = Object.assign({}, opts || {});
    o.headers = Object.assign({}, o.headers, opkeyHeader());
    if (!(global.crypto && global.crypto.subtle)) return fetch(path, o);
    o.headers = Object.assign({}, o.headers,
      { "x-amz-content-sha256": await sha256Hex(o.body) });
    return fetch(path, o);
  }

  /* ---- honest empty state --------------------------------------------- */
  // Inline SVG for the empty-state glyphs: "⦸" had no glyph in the iOS/Android system fonts we
  // checked (rendered as a tofu box) and the others drew at inconsistent weights. Callers keep
  // passing the short glyph; anything not mapped is still inserted verbatim.
  const SVG_ICO = (d) => `<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" ` +
    `stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${d}</svg>`;
  const EMPTY_ICONS = {
    "○": SVG_ICO('<circle cx="12" cy="12" r="8" stroke-dasharray="3 3"/>'),
    "✓": SVG_ICO('<circle cx="12" cy="12" r="9"/><path d="m8 12.5 2.8 2.8L16.5 9.5"/>'),
    "!": SVG_ICO('<path d="M12 3 2.5 20h19z"/><path d="M12 10v4.5M12 17.5v.01"/>'),
    "⦸": SVG_ICO('<circle cx="12" cy="12" r="9"/><path d="m5.6 5.6 12.8 12.8"/>'),
    "◐": SVG_ICO('<rect x="5" y="10.5" width="14" height="10" rx="2"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/>'),
  };
  function empty(title, detail, ico) {
    return `<div class="empty"><div class="em-ico" aria-hidden="true">${EMPTY_ICONS[ico || "○"] || ico}</div>
      <div class="em-t">${esc(title)}</div>${detail ? `<div class="em-d">${esc(detail)}</div>` : ""}</div>`;
  }

  /* ---- loading: the animated Ç (app.css .loading) ---------------------- */
  // Every loading panel uses this, so "still fetching" never looks like an empty panel.
  // inline=true for a status line inside text (pushbox "verificando…", Ask "Consultando…").
  function loading(label, inline) {
    const tag = inline ? "span" : "div";
    return `<${tag} class="loading${inline ? " loading--inline" : ""}" role="status" aria-live="polite">` +
      `<span class="ld-c" aria-hidden="true">ç</span>${label ? `<span class="ld-t">${esc(label)}</span>` : ""}</${tag}>`;
  }

  global.OncaUI = {
    esc, fmtDate, TIERS, tierOf, tierBadge, heat,
    hostOf, sourceLabel, citationModel, linkifyNarrative, citationFooter, newestById,
    sparkline, initTheme, toggleTheme, empty, loading, oacFetch, EMPTY_ICONS,
  };
})(window);
