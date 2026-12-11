/* ============================================================================
   Onça Design System v2 — shared CONTEXT-SCREEN runtime.
   ----------------------------------------------------------------------------
   app.js stays "pure helpers + primitives only" (its own contract). This file
   is the layer above it: the reusable PANEL compositions + auth + scoped-feed
   loader shared by the five buyer-facing context screens (newentry, adquirencia,
   fintech, seguros, wealth). Admin loads it ONLY for auth (#277: the same sign-in form and
   broker session, via ask.js) — it is operator-side and keeps its own inline render.

   ONE system, six dashboards: every panel here is built from the same app.css
   component vocabulary (panel / exc / covrow / qrow / tile / badge / sparkline /
   citationFooter) as the admin reference screen. A screen differs only by which
   panels it LEADS with and the (server-scoped) feed it is handed.

   Honesty invariants carried through every panel:
     - Every synthesized claim shows its clickable source (citationFooter); a card
       with no http citation is labelled "sem fonte", never silently dropped.
     - A derived/inferred value carries the dashed `badge--infer` "inferência"
       label — NEVER shown as a sourced fact. Counts are counts (cited), never a
       market-size estimate.
     - Missing data is an honest empty state, never a fabricated number.
     - Scoped feeds carry NO integrity/reviews/proposals — operator panels simply
       do not exist on these screens (data-stripped server-side, ADR 002).
   ============================================================================ */
(function (global) {
  "use strict";
  const U = global.OncaUI;
  const esc = U.esc;

  /* ======================================================================
     AUTH — own sign-in form (#277: e-mail + password via the session broker) and, for
     Google/Apple, Cognito Authorization Code + PKCE straight to the provider (public SPA
     client). The SaaS screens share one login path:
     login -> id_token -> GET /api/feed with a Bearer token.
     The token is DISPLAY-decoded only; the API's JWT authorizer is the real
     trust boundary (server-side scoping, ADR 002).
     ====================================================================== */
  const AUTH = {
    domain: "https://auth.onssa.org",
    clientId: "4docsvvsocsujjqtj3aofduio3",
    apiUrl: "", // same origin — /api/feed is fronted by CloudFront -> HTTP API (JWT)
    // #242: Cognito validates redirect_uri / logout_uri literally, and only "/" and "/exec" are
    // registered (infra/app.py). Any other screen (/v2/*, the clean routes /app, /fintech…)
    // signs in and out THROUGH /exec and is sent back to where it started (RETURN_PATH_KEY).
    redirectUri: location.origin + (["/", "/exec"].indexOf(location.pathname) !== -1 ? location.pathname : "/exec"),
  };
  // ADR 029 (#254): inside the store app the shell injects window.__ONCA_APP__ before the page
  // loads. Sign-in then runs in the SYSTEM browser (Google refuses embedded WebViews) and comes
  // back on the app's own redirect; the page hands the Hosted UI URL to the shell instead of
  // navigating, and the shell reloads /exec?code=… in this same WebView, where the PKCE verifier
  // still sits in sessionStorage and the code exchange (and its refresh cookie) happens as usual.
  const APP = (global.__ONCA_APP__ && global.ReactNativeWebView) ? global.__ONCA_APP__ : null;
  if (APP && APP.redirectUri === "onca://auth") AUTH.redirectUri = APP.redirectUri;
  // auth.onssa.org cutover: app builds before bridge 2 only honour the prefix domain (bridge.ts isHostedUiUrl).
  if (APP && !(APP.bridge >= 2)) AUTH.domain = "https://onca-668449743071.auth.us-east-1.amazoncognito.com";
  // #259: a cookie the page itself can see, so Android writes the cookie jar to disk on every load.
  // react-native-webview flushes CookieManager in onPageFinished only when the PAGE has cookies,
  // and onca_rt is scoped to /api/session: without this the refresh cookie stayed in memory and an
  // app killed soon after sign-in came back signed out. Value is a constant, no personal data.
  if (APP && global.document) {
    try { global.document.cookie = "onca_app=1; Path=/; Max-Age=31536000; Secure; SameSite=Strict"; } catch (e) {}
  }
  // #277: the sign-in sheet's stylesheet travels with this file (v2/signin.css), so every page
  // that loads context.js (the legacy v1 board included) gets it without its own <link>.
  if (global.document && global.document.head && !global.document.querySelector("link[data-si-css]")) {
    const l = global.document.createElement("link");
    l.rel = "stylesheet"; l.href = "/v2/signin.css"; l.setAttribute("data-si-css", "");
    global.document.head.appendChild(l);
  }
  function toShell(msg) { global.ReactNativeWebView.postMessage(JSON.stringify(msg)); }
  // #258 (App Store 3.1.1 / 3.1.3): inside the app there is no purchase call to action — no link to
  // the storefront, no price, no "Assine". The plan is managed on the web; say so in plain text.
  function inApp() { return !!APP; }
  // #258: a #170 card link goes to the native share sheet (Android's WebView has no navigator.share)
  function shareViaShell(url) { if (APP) toShell({ type: "share", url }); }
  // #289: the shell's bridge version (0 = a browser). Bridge 3 accepts the /c/<id> share path.
  function appBridge() { return APP ? (Number(APP.bridge) || 1) : 0; }
  // #256/#257: request/reply with the shell (native push token, app lock). The shell answers by
  // calling window.__oncaShell.reply(id, value); no answer within the timeout resolves null.
  let shellSeq = 0;
  const shellWait = {};
  if (APP) global.__oncaShell = { reply(id, value) { const f = shellWait[id]; if (f) { delete shellWait[id]; f(value); } } };
  function askShell(type, data, timeoutMs) {
    if (!APP) return Promise.resolve(null);
    const id = ++shellSeq;
    return new Promise((resolve) => {
      shellWait[id] = resolve;
      toShell(Object.assign({}, data || {}, { type, id }));
      setTimeout(() => { if (shellWait[id]) { delete shellWait[id]; resolve(null); } }, timeoutMs || 30000);
    });
  }
  const PLAN_NOTE = "Gerencie seu plano em onssa.org.";
  if (APP && global.document) global.document.documentElement.classList.add("onca-app");
  const RETURN_PATH_KEY = "onca_return_path";
  // only a same-site path we wrote ourselves; never "//host" (no open redirect)
  const safePath = (p) => typeof p === "string" && /^\/(?!\/)[A-Za-z0-9_\-\/.]*$/.test(p);
  function rememberReturnPath(kind) {
    try {
      if (AUTH.redirectUri !== location.origin + location.pathname && safePath(location.pathname))
        sessionStorage.setItem(RETURN_PATH_KEY, JSON.stringify({ p: location.pathname, t: Date.now(), k: kind }));
      else sessionStorage.removeItem(RETURN_PATH_KEY);
    } catch (e) {}
  }
  // Back on /exec after a login/logout that started elsewhere: go to that screen. Returns true
  // when it navigated (the caller should stop booting this page).
  function returnToOrigin(suffix, kind) {
    let p = null;
    try {
      const m = JSON.parse(sessionStorage.getItem(RETURN_PATH_KEY) || "null");
      sessionStorage.removeItem(RETURN_PATH_KEY);
      // an abandoned sign-in must not bounce a later, direct /exec visit: 15-minute window
      // only the trip that is completing (a login with a code, or a logout) — so an abandoned
      // sign-in can't bounce a later direct /exec visit — and within a 15-minute window
      if (m && m.k === kind && Date.now() - (m.t || 0) < 15 * 60 * 1000) p = m.p;
    } catch (e) {}
    if (!safePath(p) || p === location.pathname) return false;
    location.replace(p + (suffix || ""));
    return true;
  }
  const TOKEN_KEY = "onca_id_token", VERIFIER_KEY = "onca_pkce_verifier";
  // #287: how this tab signed in (password | google | apple), read once by /exec's engagement
  // event and then removed. Only the method enum is kept, never the address.
  const SIGNIN_METHOD_KEY = "onca_signin_method";
  function noteSignInMethod(m) { try { sessionStorage.setItem(SIGNIN_METHOD_KEY, m); } catch (e) {} }
  function takeSignInMethod() {
    let m = null;
    try { m = sessionStorage.getItem(SIGNIN_METHOD_KEY); sessionStorage.removeItem(SIGNIN_METHOD_KEY); } catch (e) {}
    return m === "password" || m === "google" || m === "apple" ? m : null;
  }

  function b64UrlEncode(bytes) {
    let bin = ""; bytes.forEach((b) => { bin += String.fromCharCode(b); });
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function randomPkceVerifier() {
    const arr = new Uint8Array(64); crypto.getRandomValues(arr); return b64UrlEncode(arr);
  }
  async function pkceChallenge(verifier) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
    return b64UrlEncode(new Uint8Array(digest));
  }
  function decodeJwt(token) {
    try {
      const b64 = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
      const json = decodeURIComponent(atob(b64).split("").map(
        (c) => "%" + ("00" + c.charCodeAt(0).toString(16)).slice(-2)).join(""));
      return JSON.parse(json);
    } catch (e) { return null; }
  }
  function getIdToken() { try { return sessionStorage.getItem(TOKEN_KEY); } catch (e) { return null; } }
  function isLoggedIn() {
    const t = getIdToken(); if (!t) return false;
    const p = decodeJwt(t); return !!(p && p.exp && p.exp * 1000 > Date.now());
  }
  // A federated (Google) login carries an `identities` claim on the ID token; a
  // native Cognito password login never does. Used to decide whether an
  // authenticated-but-unprovisioned identity gets the self-registration form
  // (Google) or the "talk to us" gate (password — never self-serve, ADR 016).
  function isFederated() {
    if (!isLoggedIn()) return false;
    const p = decodeJwt(getIdToken()) || {};
    return !!p.identities;
  }
  // #277: no Cognito page in the client sign-in path (the managed-login page can't be resized:
  // 32px inputs and a 16px checkbox on a phone). login() with no provider opens OUR sign-in
  // form (openSignIn, below); the password goes to /api/session/password, never to Cognito from
  // the browser. `idp`, when a string ("Google", "SignInWithApple"), goes straight to that
  // identity provider (`identity_provider=` on /oauth2/authorize) and comes back through the
  // code exchange — used by the form's provider buttons and after self-registration to
  // silently re-auth through Google (session cookie already live).
  // Guarded with typeof because this function is also wired directly as an onclick handler,
  // which would otherwise pass the click MouseEvent as `idp`.
  async function login(idp) {
    const useIdp = typeof idp === "string" ? idp : null;
    if (!useIdp) { openSignIn(); return; }
    // #166/#170: a deep link (#hoje-…, ?c=…) must survive the login redirect — Cognito only
    // returns to the bare redirect_uri.
    try {
      const back = location.search.replace(/[?&](code|state)=[^&]*/g, "") + location.hash;
      if (back && back !== "?") sessionStorage.setItem("onca_return", back);
    } catch (e) {}
    rememberReturnPath("login");
    noteSignInMethod(useIdp === "Google" ? "google" : "apple");
    const verifier = randomPkceVerifier();
    sessionStorage.setItem(VERIFIER_KEY, verifier);
    const challenge = await pkceChallenge(verifier);
    const params = new URLSearchParams({
      client_id: AUTH.clientId, response_type: "code", scope: "openid email",
      redirect_uri: AUTH.redirectUri, code_challenge: challenge, code_challenge_method: "S256",
      lang: "pt-BR",   // the provider redirect and any Cognito error page render in Portuguese
      identity_provider: useIdp,   // always a provider here: the password path never leaves the page
    });
    const authUrl = `${AUTH.domain}/oauth2/authorize?${params.toString()}`;
    if (APP) { toShell({ type: "auth", url: authUrl }); return; }
    location.href = authUrl;
  }
  /* ---- Session broker (#161/#164) -----------------------------------------
     The Cognito refresh token never touches page JavaScript: /api/session/exchange does
     the PKCE code exchange server-side and keeps it in an HttpOnly, SameSite=Strict
     cookie scoped to /api/session; /api/session/refresh trades it for a fresh 1h ID
     token (sliding, per-tenant idle limit); /api/session/logout revokes it. Only the
     short-lived ID token lives here, in sessionStorage. */
  const USER_FEED_CACHE = "onca-user-feed";
  const DEVICE_SESSION_KEY = "onca_u_session";   // {sub, last_active, idle_days, app_lock_minutes} — no token
  function sessionPost(path, body) {
    return fetch("/api/session/" + path, {
      method: "POST", credentials: "same-origin", cache: "no-store",
      headers: { "content-type": "application/json", "x-onca-session": "1" },
      body: JSON.stringify(body || {}),
    });
  }
  // lockMax: the tenant's app-lock ceiling in minutes (#257), straight from the server reply —
  // absent = no tenant policy. The store app gets it on every reply, so a policy change (or its
  // removal) reaches the shell on the next refresh.
  function markDeviceSession(idleDays, lockMax) {
    const p = decodeJwt(getIdToken() || "") || {};
    if (!p.sub) return;
    let prev = {};
    try { prev = JSON.parse(localStorage.getItem(DEVICE_SESSION_KEY) || "{}"); } catch (e) {}
    const rec = { sub: p.sub, last_active: Date.now(),
      idle_days: idleDays || (prev.sub === p.sub && prev.idle_days) || 7,
      app_lock_minutes: Number(lockMax) || null };
    try { localStorage.setItem(DEVICE_SESSION_KEY, JSON.stringify(rec)); } catch (e) {}
    if (APP) toShell({ type: "lock:policy", max: rec.app_lock_minutes });
  }
  function appLockMax() {
    try { return Number(JSON.parse(localStorage.getItem(DEVICE_SESSION_KEY) || "{}").app_lock_minutes) || null; }
    catch (e) { return null; }
  }
  // Every trace of the signed-in user on this device: token, offline feed, per-user
  // prefs ("onca_u_*" keys), the device-session marker. Called on logout AND when the
  // server says the session is over (idle limit, operator remote sign-out).
  async function clearUserData() {
    // #167: this device stops receiving the user's pushes (the server prunes the now-dead
    // subscription at its next send; logout also deletes it server-side first)
    try {
      if (global.navigator && navigator.serviceWorker) {
        const reg = await navigator.serviceWorker.getRegistration("/exec");
        const ps = reg && reg.pushManager ? await reg.pushManager.getSubscription() : null;
        if (ps) await ps.unsubscribe();
      }
    } catch (e) {}
    try { sessionStorage.removeItem(TOKEN_KEY); } catch (e) {}
    try {   // the /exec chat transcript (per user, sessionStorage) goes with the session
      Object.keys(sessionStorage).filter((k) => k.indexOf("onca_chat") === 0)
        .forEach((k) => sessionStorage.removeItem(k));
    } catch (e) {}
    try {
      Object.keys(localStorage).filter((k) => k.indexOf("onca_u_") === 0)
        .forEach((k) => localStorage.removeItem(k));
    } catch (e) {}
    try { if (global.caches) await caches.delete(USER_FEED_CACHE); } catch (e) {}
    try {
      if (global.indexedDB && indexedDB.databases) {
        (await indexedDB.databases()).filter((d) => d.name && d.name.indexOf("onca-u") === 0)
          .forEach((d) => indexedDB.deleteDatabase(d.name));
      }
    } catch (e) {}
  }
  let _refreshing = null, _noSession = false;
  // Resolve a usable ID token: "ok" (valid now), "ended" (no/ended server session — user
  // data wiped), or "offline" (couldn't reach the broker; nothing wiped).
  function ensureSession() {
    if (isLoggedIn()) { markDeviceSession(); return Promise.resolve("ok"); }
    if (_noSession) return Promise.resolve("ended");   // asked once this page: none
    if (_refreshing) return _refreshing;
    _refreshing = (async () => {
      let r;
      try { r = await sessionPost("refresh"); }
      catch (e) { return "offline"; }
      let j = {};
      if (r.ok) {
        j = await r.json().catch(() => ({}));
        if (j.id_token) {
          sessionStorage.setItem(TOKEN_KEY, j.id_token);
          markDeviceSession(j.idle_days, j.app_lock_minutes);
          return "ok";
        }
      }
      if (r.status === 401 || r.status === 403 || j.session === "none") {
        _noSession = true;
        let had = false;
        try { had = !!localStorage.getItem(DEVICE_SESSION_KEY); } catch (e) {}
        if (had) await clearUserData();
        return "ended";
      }
      return "offline";
    })().finally(() => { _refreshing = null; });
    return _refreshing;
  }
  async function logout() {
    try { if (global.__oncaBeforeLogout) await global.__oncaBeforeLogout(); } catch (e) {}
    try { await sessionPost("logout"); } catch (e) {}
    await clearUserData();
    rememberReturnPath("logout");
    const params = new URLSearchParams({ client_id: AUTH.clientId, logout_uri: AUTH.redirectUri });
    if (APP) { toShell({ type: "logout", url: `${AUTH.domain}/logout?${params.toString()}` }); return; }
    location.href = `${AUTH.domain}/logout?${params.toString()}`;
  }
  async function exchangeCodeForToken(code) {
    const verifier = sessionStorage.getItem(VERIFIER_KEY);
    sessionStorage.removeItem(VERIFIER_KEY);
    if (!verifier) return false;
    try {
      const r = await sessionPost("exchange",
        { code, code_verifier: verifier, redirect_uri: AUTH.redirectUri });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const j = await r.json();
      if (!j.id_token) throw new Error("sem id_token");
      await acceptSession(j);
      return true;
    } catch (e) { console.error("Onça auth: troca de código falhou", e); return false; }
  }
  // The reply of /api/session/exchange AND of /api/session/password|new-password (same body:
  // id_token, idle_days; the HttpOnly refresh cookie is set by the server): keep the ID token
  // for this tab and mark the device session.
  async function acceptSession(j) {
    // a different person on this device: nothing of the previous user may survive
    let prev = {};
    try { prev = JSON.parse(localStorage.getItem(DEVICE_SESSION_KEY) || "{}"); } catch (e) {}
    const sub = (decodeJwt(j.id_token) || {}).sub;
    if (prev.sub && prev.sub !== sub) await clearUserData();
    sessionStorage.setItem(TOKEN_KEY, j.id_token);
    markDeviceSession(j.idle_days, j.app_lock_minutes);
  }
  async function handleAuthCallback() {
    const url = new URL(location.href);
    const code = url.searchParams.get("code");
    if (!code) {
      // #242: a logout that started on another screen lands here (/exec) — send it home
      if (!isLoggedIn() && returnToOrigin("", "logout")) return new Promise(() => {});
      return;
    }
    await exchangeCodeForToken(code);
    url.searchParams.delete("code"); url.searchParams.delete("state");
    let back = "";
    try { back = sessionStorage.getItem("onca_return") || ""; sessionStorage.removeItem("onca_return"); } catch (e) {}
    // #242: a login started on another screen finishes here: continue to it (navigation, so
    // this page stops booting — the pending promise keeps its caller from rendering)
    if (returnToOrigin(back, "login")) return new Promise(() => {});
    const clean = url.pathname + (back || ((url.search || "") + url.hash));
    // #259: in the store app, finish with a real load. The refresh cookie came from a fetch
    // AFTER this page loaded, and Android's WebView writes cookies to disk on a page load (with
    // the onca_app cookie above) or every ~30 s: an app killed right after sign-in came back
    // signed out.
    if (APP) { location.replace(clean); return new Promise(() => {}); }
    history.replaceState({}, "", clean);
  }
  // Header auth affordance: signed-in email + Sair, or Entrar.
  function renderAuthBox(elId, onChange) {
    const el = document.getElementById(elId); if (!el) return;
    if (isLoggedIn()) {
      const p = decodeJwt(getIdToken()) || {};
      el.innerHTML = `<span class="sub" title="${esc(p.email || "conta")}">${esc(p.email || "conta")}</span>
        <button class="btn btn--sm" id="__logoutBtn">Sair</button>`;
      document.getElementById("__logoutBtn").onclick = logout;
    } else {
      el.innerHTML = `<button class="btn btn--primary btn--sm" id="__loginBtn">Entrar</button>`;
      document.getElementById("__loginBtn").onclick = login;
    }
    if (onChange) onChange(isLoggedIn());
  }

  /* ======================================================================
     OWN SIGN-IN FORM (#277) — e-mail + password, the invited user's first password, and the
     forgotten-password reset, all against the session broker (/api/session/password |
     new-password | forgot | reset). Google and Apple go straight to the provider through
     login("Google" | "SignInWithApple"). No Cognito page is ever shown on the way in.
     The password lives only in its <input>: read once on submit, sent, never logged, never
     stored (not in a variable that outlives the handler, not in storage); the inputs are wiped
     on every step change and on success. Styled by the .si* block of app.css (tokens only).
     ====================================================================== */
  const SI_MIN_PW = 12;                       // the policy: 12 characters, no other rules
  const SI_PRIVACY = "/docs/privacy.html";
  const SI_LOGO = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-2 0 210 84" width="126" height="50" role="img" aria-label="Onça" focusable="false" class="si-logo"><path d="M23.9 64.8Q17.6 64.8 12.5 61.9Q7.5 59 4.6 53.7Q1.6 48.3 1.6 40.8Q1.6 33.1 4.6 27.8Q7.5 22.4 12.5 19.5Q17.6 16.7 23.9 16.7Q30.2 16.7 35.2 19.5Q40.3 22.4 43.2 27.8Q46.2 33.1 46.2 40.8Q46.2 48.3 43.2 53.7Q40.3 59.1 35.2 61.9Q30.2 64.8 23.9 64.8ZM23.9 54.9Q27.2 54.9 29.7 53.3Q32.2 51.6 33.5 48.4Q34.8 45.2 34.8 40.8Q34.8 36.2 33.5 33Q32.2 29.8 29.7 28.2Q27.2 26.5 23.9 26.5Q20.6 26.5 18.1 28.2Q15.7 29.8 14.3 33Q13 36.2 13 40.8Q13 45.2 14.3 48.4Q15.7 51.6 18.1 53.3Q20.6 54.9 23.9 54.9Z"/><path d="M56.8 64V17.4H68.4L81.6 38.6Q82.4 39.7 83.5 41.7Q84.6 43.6 85.8 45.8Q87 48.1 88.1 50.1L86.8 53.1Q86.6 50.8 86.5 47.8Q86.4 44.8 86.4 42Q86.4 39.3 86.4 37.6V17.4H97.6V64H85.9L73.8 44.6Q72.9 43.2 71.6 40.9Q70.2 38.6 68.7 35.8Q67.1 32.9 65.4 29.9L67.6 28.9Q67.8 32.3 67.9 35.4Q68 38.5 68 40.9Q68 43.2 68 44.6V64Z"/><path class="c" d="M130.6 64.8Q124.2 64.8 119.1 61.9Q114.1 59 111.1 53.7Q108.2 48.3 108.2 40.8Q108.2 33.1 111.1 27.8Q114.1 22.4 119.1 19.5Q124.2 16.7 130.6 16.7Q134.9 16.7 138.5 17.9Q142.1 19.2 144.9 21.5Q147.6 23.9 149.4 27.1Q151.1 30.4 151.6 34.4H140.3Q139.9 32.5 139.1 31.1Q138.3 29.6 137.1 28.6Q135.8 27.6 134.2 27Q132.7 26.5 130.8 26.5Q127.2 26.5 124.7 28.2Q122.2 29.9 120.9 33.1Q119.5 36.3 119.5 40.8Q119.5 45.2 120.9 48.3Q122.2 51.5 124.7 53.2Q127.2 54.9 130.8 54.9Q132.7 54.9 134.2 54.4Q135.8 53.9 137 52.9Q138.3 51.9 139.1 50.4Q139.9 48.9 140.3 47.1H151.6Q151.1 51.1 149.4 54.4Q147.6 57.6 144.8 59.9Q142.1 62.3 138.5 63.5Q134.9 64.8 130.6 64.8ZM125.9 76.9V72.8H129.6Q130.9 72.8 131.5 72.4Q132.2 71.9 132.2 71.1Q132.2 70.2 131.5 69.8Q130.9 69.3 129.6 69.3H127L128.2 62.5H132.2V63.9V66.3Q135 66.3 136.5 67.8Q138.1 69.2 138.1 71.5Q138.1 74.1 136.1 75.5Q134.1 76.9 130.5 76.9Z"/><path d="M159.3 64 175.3 17.4H190.1L206.2 64H193.7L187.3 43.5Q185.8 38.4 184.3 33.2Q182.8 28 181.2 21.9H184.3Q182.7 28 181.1 33.2Q179.6 38.4 178 43.5L171.5 64ZM170.3 55V46.2H195.2V55Z"/></svg>';
  const SI_ICON = {
    eye: '<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" focusable="false"><path fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>',
    eyeOff: '<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" focusable="false"><path fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" d="M3 3l18 18M10.6 5.2A10.6 10.6 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.2 4.2M6.6 6.6A17 17 0 0 0 2 12s3.6 7 10 7a10 10 0 0 0 4.4-1M9.9 9.9a3 3 0 0 0 4.2 4.2"/></svg>',
    close: '<svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" focusable="false"><path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" d="M5 5l14 14M19 5L5 19"/></svg>',
    warn: '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" focusable="false"><path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" d="M12 3l10 18H2L12 3zM12 10v5M12 18h.01"/></svg>',
    Google: '<svg viewBox="0 0 48 48" width="20" height="20" aria-hidden="true" focusable="false"><path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/><path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/><path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/><path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/></svg>',
    SignInWithApple: '<svg viewBox="0 0 17 20" width="18" height="20" aria-hidden="true" focusable="false"><path fill="currentColor" d="M14.1 10.6c0-2.6 2.1-3.8 2.2-3.9-1.2-1.8-3.1-2-3.7-2-1.6-.2-3.1.9-3.9.9-.8 0-2-.9-3.4-.9-1.7 0-3.3 1-4.2 2.6-1.8 3.1-.5 7.7 1.3 10.2.9 1.2 1.9 2.6 3.2 2.6 1.3-.1 1.8-.8 3.3-.8 1.6 0 2 .8 3.4.8 1.4 0 2.3-1.3 3.1-2.5 1-1.4 1.4-2.8 1.4-2.9-.1 0-2.7-1-2.7-4.1zM11.6 3c.7-.9 1.2-2 1-3.2-1 0-2.3.7-3 1.6-.7.8-1.2 2-1.1 3.1 1.1.1 2.3-.6 3.1-1.5z"/></svg>',
  };
  const SI_STEPS = {
    signin: { t: "Entrar", l: "Acesse o painel com o e-mail cadastrado pela sua empresa." },
    newpw: { t: "Defina sua senha", l: "Este é o seu primeiro acesso. Escolha uma senha com pelo menos 12 caracteres." },
    forgot: { t: "Esqueceu a senha?", l: "Informe o seu e-mail e enviaremos um código para criar uma nova senha." },
    reset: { t: "Criar nova senha", l: "Digite o código que recebeu e escolha uma senha com pelo menos 12 caracteres." },
  };
  const SI_TXT = {
    invalid_credentials: "E-mail ou senha incorretos.",
    too_many_attempts: "Muitas tentativas. Aguarde alguns minutos.",
    unsupported_challenge: "Esta conta precisa de uma etapa extra de acesso. Fale com o suporte: contato@onssa.org.",
    weak_password: "A senha precisa ter pelo menos 12 caracteres.",
    bad_code: "Código inválido ou expirado. Confira o código ou peça um novo.",
    offline: "Sem conexão. Verifique a internet e tente novamente.",
    server: "Não foi possível concluir agora. Tente novamente em instantes.",
    bad_request: "Confira os dados informados e tente novamente.",
    email: "Informe um e-mail válido.",
    password: "Informe a senha.",
    code: "Informe o código que enviamos por e-mail.",
    expired: "O tempo para definir a senha acabou. Entre de novo com a senha temporária.",
    sent: "Enviamos um código, se o e-mail estiver cadastrado.",
    resent: "Se o e-mail estiver cadastrado, enviamos um novo código.",
    reset_ok: "Senha redefinida. Entre com a nova senha.",
    idp: "Não foi possível abrir o acesso agora. Tente novamente.",
  };
  const SI_SERVER_CODES = ["invalid_credentials", "too_many_attempts", "unsupported_challenge", "weak_password", "bad_code"];
  let SI = null;   // the open sheet: { root, step, email, session, opener, busy }

  function siField(id, label, type, ac, attrs) {
    return `<div class="si__fld"><label for="${id}">${label}</label>
      <input id="${id}" name="${ac}" type="${type}" autocomplete="${ac}" ${attrs || ""}></div>`;
  }
  function siPwField(id, label, ac, hint) {
    return `<div class="si__fld"><label for="${id}">${label}</label>
      <div class="si__pw"><input id="${id}" name="${ac}" type="password" autocomplete="${ac}"
        autocapitalize="none" autocorrect="off" spellcheck="false" ${hint ? `aria-describedby="${id}-h"` : ""}>
        <button type="button" class="si__eye" data-si="eye" data-for="${id}" aria-label="Mostrar senha">${SI_ICON.eye}</button></div>
      ${hint ? `<p class="si__hint" id="${id}-h">${hint}</p>` : ""}</div>`;
  }
  const SI_EMAIL = 'inputmode="email" autocapitalize="none" autocorrect="off" spellcheck="false"';
  function siMsgs(step) {
    return `<div class="si__msg" id="si-msg-${step}" role="alert"></div><p class="si__note" id="si-note-${step}" role="status"></p>`;
  }
  function siHtml() {
    const idp = (p, label) => `<button type="button" class="si__btn si__idp si__idp--${p}" data-si="idp" data-idp="${p}">${SI_ICON[p]}<span>${label}</span></button>`;
    const back = '<button type="button" class="si__link" data-si="to" data-to="signin">Voltar para entrar</button>';
    return `<div class="si__card" role="dialog" aria-modal="true" aria-labelledby="__siTitle">
      <div class="si__brand">${SI_LOGO}</div>
      <h2 class="si__title" id="__siTitle" tabindex="-1"></h2>
      <p class="si__lead" id="__siLead"></p>
      <section data-step="signin">
        <form data-form="signin" novalidate>
          ${siField("si-email", "E-mail", "email", "username", SI_EMAIL + ' enterkeyhint="next"')}
          ${siPwField("si-pass", "Senha", "current-password")}
          ${siMsgs("signin")}
          <button type="submit" class="si__btn si__go" id="si-submit" data-label="Entrar">Entrar</button>
        </form>
        <button type="button" class="si__link" data-si="to" data-to="forgot">Esqueceu a senha?</button>
        <div class="si__or" aria-hidden="true"><span>ou</span></div>
        <div class="si__idps">${idp("Google", "Continuar com Google")}${idp("SignInWithApple", "Continuar com Apple")}</div>
      </section>
      <section data-step="newpw" hidden>
        <form data-form="newpw" novalidate>
          ${siPwField("si-newpw", "Nova senha", "new-password", "Mínimo de 12 caracteres.")}
          ${siMsgs("newpw")}
          <button type="submit" class="si__btn si__go" data-label="Salvar e entrar">Salvar e entrar</button>
        </form>
        ${back}
      </section>
      <section data-step="forgot" hidden>
        <form data-form="forgot" novalidate>
          ${siField("si-email-f", "E-mail", "email", "email", SI_EMAIL + ' enterkeyhint="go"')}
          ${siMsgs("forgot")}
          <button type="submit" class="si__btn si__go" data-label="Enviar código">Enviar código</button>
        </form>
        ${back}
      </section>
      <section data-step="reset" hidden>
        <form data-form="reset" novalidate>
          ${siField("si-code", "Código", "text", "one-time-code", 'inputmode="numeric" autocapitalize="none" autocorrect="off" spellcheck="false" enterkeyhint="next"')}
          ${siPwField("si-resetpw", "Nova senha", "new-password", "Mínimo de 12 caracteres.")}
          ${siMsgs("reset")}
          <button type="submit" class="si__btn si__go" data-label="Criar nova senha">Criar nova senha</button>
        </form>
        <button type="button" class="si__link" data-si="resend">Enviar outro código</button>
        ${back}
      </section>
      <a class="si__priv" href="${SI_PRIVACY}" target="_blank" rel="noopener">Política de privacidade</a>
      <button type="button" class="si__x" data-si="close" aria-label="Fechar">${SI_ICON.close}</button>
    </div>`;
  }
  const siQ = (sel) => SI.root.querySelector(sel);
  const siValueOf = (id) => { const i = siQ("#" + id); return i ? i.value : ""; };
  function siWipe(except) {   // passwords and codes never outlive their step
    SI.root.querySelectorAll('input[type="password"], input[autocomplete="one-time-code"]').forEach((i) => {
      if (!except || !except.contains(i)) i.value = "";
    });
    SI.root.querySelectorAll(".si__eye").forEach((b) => siEye(b, false));
  }
  function siEye(btn, show) {
    const input = SI.root.querySelector("#" + btn.dataset.for);
    if (!input) return;
    input.type = show ? "text" : "password";
    btn.setAttribute("aria-label", show ? "Ocultar senha" : "Mostrar senha");
    btn.innerHTML = show ? SI_ICON.eyeOff : SI_ICON.eye;
  }
  // kind "err" -> the assertive role=alert region (icon + text, never colour alone);
  // kind "note" -> the polite role=status region. Both live in the DOM before they are written.
  function siSay(text, kind) {
    const err = siQ("#si-msg-" + SI.step), note = siQ("#si-note-" + SI.step);
    if (err) err.textContent = "";
    if (note) note.textContent = "";
    if (!text) return;
    if (kind === "err" && err) {
      err.innerHTML = `<span class="si__ico">${SI_ICON.warn}</span><span class="si__txt"></span>`;
      err.querySelector(".si__txt").textContent = text;
    } else if (note) note.textContent = text;
  }
  function siFail(text, fieldId) {
    siSay(text, "err");
    const f = fieldId && siQ("#" + fieldId);
    if (!f) return;
    if (f.dataset.d === undefined) f.dataset.d = f.getAttribute("aria-describedby") || "";
    f.setAttribute("aria-invalid", "true");
    f.setAttribute("aria-describedby", (f.dataset.d + " si-msg-" + SI.step).trim());
    f.focus();
    if (f.select) f.select();
  }
  function siClearInvalid() {
    SI.root.querySelectorAll('[aria-invalid="true"]').forEach((f) => {
      f.removeAttribute("aria-invalid");
      if (f.dataset.d) f.setAttribute("aria-describedby", f.dataset.d); else f.removeAttribute("aria-describedby");
    });
  }
  function siBusy(on) {
    SI.busy = on;
    const b = siQ(`[data-step="${SI.step}"] .si__go`);
    if (!b) return;
    b.disabled = on;
    b.setAttribute("aria-busy", on ? "true" : "false");
    b.textContent = on ? "Aguarde…" : b.dataset.label;
  }
  function siFocusFirst(withKeyboard) {
    const sec = siQ(`[data-step="${SI.step}"]`);
    const first = sec && sec.querySelector("input");
    // opening on a touch screen: don't raise the keyboard over the provider buttons; read the title
    const touch = global.matchMedia && matchMedia("(pointer: coarse)").matches;
    if (first && (withKeyboard || !touch)) first.focus(); else siQ("#__siTitle").focus();
  }
  function siShow(step, note) {
    SI.step = step;
    const sec = siQ(`[data-step="${step}"]`);
    SI.root.querySelectorAll("[data-step]").forEach((s) => { s.hidden = s !== sec; });
    siWipe(sec);
    siClearInvalid();
    SI.root.querySelectorAll(".si__msg, .si__note").forEach((m) => { m.textContent = ""; });
    siQ("#__siTitle").textContent = SI_STEPS[step].t;
    siQ("#__siLead").textContent = SI_STEPS[step].l;
    ["si-email", "si-email-f"].forEach((id) => { const e = siQ("#" + id); if (e && SI.email) e.value = SI.email; });
    siQ(".si__card").scrollTop = 0;
    siFocusFirst(step === "newpw" || step === "reset" || step === "forgot");
    // the note is written once the step is visible, so the polite live region announces it
    if (note) setTimeout(() => { if (SI && SI.step === step) siSay(note, "note"); }, 60);
  }
  async function siCall(path, body) {
    let r;
    try { r = await sessionPost(path, body); } catch (e) { return { ok: false, status: 0, error: "offline" }; }
    const j = await r.json().catch(() => ({}));
    return Object.assign({}, j, { ok: r.ok, status: r.status });
  }
  function siErrText(r) {
    if (r.error === "offline" || r.status === 0) return SI_TXT.offline;
    if (r.status === 429) return SI_TXT.too_many_attempts;
    if (SI_SERVER_CODES.indexOf(r.error) !== -1) return SI_TXT[r.error];
    if (r.status === 401) return SI_TXT.invalid_credentials;
    if (r.status === 400) return SI_TXT.bad_request;
    return SI_TXT.server;   // 502 and anything unexpected: retry text
  }
  const siEmailOk = (e) => /^[^@\s]+@[^@\s]+$/.test(e);
  const siPwLen = (p) => Array.from(p).length;   // characters (code points), like the server
  async function siFinish(r) {
    try { await acceptSession(r); }
    catch (e) { siBusy(false); siFail(SI_TXT.server); return; }
    // We never left the page, so there is no redirect to come back from: drop any stale
    // deep-link / return path left by an abandoned provider trip, wipe the inputs, and reload
    // in place (same path, query and hash) so the screen boots signed in.
    try { sessionStorage.removeItem("onca_return"); sessionStorage.removeItem(RETURN_PATH_KEY); } catch (e) {}
    noteSignInMethod("password");
    siWipe();
    location.reload();
  }
  async function siSubmit(step) {
    if (SI.busy) return;
    siClearInvalid(); siSay("");
    let r;
    if (step === "signin") {
      const email = siValueOf("si-email").trim(), pw = siValueOf("si-pass");
      if (!siEmailOk(email)) return siFail(SI_TXT.email, "si-email");
      if (!pw) return siFail(SI_TXT.password, "si-pass");
      SI.email = email;
      siBusy(true);
      r = await siCall("password", { email, password: pw });
    } else if (step === "newpw") {
      const pw = siValueOf("si-newpw");
      if (siPwLen(pw) < SI_MIN_PW) return siFail(SI_TXT.weak_password, "si-newpw");
      siBusy(true);
      r = await siCall("new-password", { email: SI.email, session: SI.session, new_password: pw });
    } else if (step === "forgot") {
      const email = siValueOf("si-email-f").trim();
      if (!siEmailOk(email)) return siFail(SI_TXT.email, "si-email-f");
      SI.email = email;
      siBusy(true);
      r = await siCall("forgot", { email });
    } else {
      const code = siValueOf("si-code").trim(), pw = siValueOf("si-resetpw");
      if (!code) return siFail(SI_TXT.code, "si-code");
      if (siPwLen(pw) < SI_MIN_PW) return siFail(SI_TXT.weak_password, "si-resetpw");
      siBusy(true);
      r = await siCall("reset", { email: SI.email, code, new_password: pw });
    }
    if (!SI) return;   // closed while the request was in flight
    if (r.ok && r.id_token) { await siFinish(r); return; }
    siBusy(false);
    if (r.ok && r.challenge === "NEW_PASSWORD_REQUIRED" && r.session) { SI.session = r.session; siShow("newpw"); return; }
    if (r.ok && step === "forgot") { siShow("reset", SI_TXT.sent); return; }
    if (r.ok && step === "reset") { siShow("signin", SI_TXT.reset_ok); return; }
    if (!r.ok && step === "newpw" && r.status === 401) { SI.session = ""; siShow("signin", SI_TXT.expired); return; }
    const field = { signin: "si-pass", newpw: "si-newpw", forgot: "si-email-f", reset: "si-resetpw" }[step];
    siFail(r.ok ? SI_TXT.server : siErrText(r), r.error === "bad_code" ? "si-code" : field);
  }
  async function siResend() {
    if (SI.busy || !SI.email) return;
    SI.busy = true; siSay("");
    const r = await siCall("forgot", { email: SI.email });
    if (!SI) return;
    SI.busy = false;
    siSay(r.ok ? SI_TXT.resent : siErrText(r), r.ok ? "note" : "err");
  }
  function siIdp(btn) {
    if (btn.disabled) return;
    const arm = (on) => { if (SI) SI.root.querySelectorAll(".si__idp").forEach((b) => { b.disabled = !on; }); };
    arm(false);   // one tap = one hand-off (the shell would otherwise open the browser twice)
    setTimeout(() => arm(true), 2500);
    login(btn.dataset.idp).catch(() => { if (SI) { siSay(SI_TXT.idp, "err"); arm(true); } });
  }
  function siClose() {
    if (!SI) return;
    const { root, opener } = SI;
    siWipe();
    root.remove();
    document.documentElement.classList.remove("si-lock");
    SI = null;
    if (opener && opener.isConnected && opener.focus) opener.focus();
  }
  function siKeydown(ev) {
    if (ev.key === "Escape") { ev.preventDefault(); siClose(); return; }
    if (ev.key !== "Tab") return;
    const items = Array.from(SI.root.querySelectorAll("a[href], button:not([disabled]), input:not([disabled])"))
      .filter((n) => n.offsetParent !== null);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1], cur = document.activeElement;
    const title = siQ("#__siTitle");
    if (ev.shiftKey && (cur === first || cur === title || !SI.root.contains(cur))) { ev.preventDefault(); last.focus(); }
    else if (!ev.shiftKey && (cur === last || !SI.root.contains(cur))) { ev.preventDefault(); first.focus(); }
  }
  function openSignIn() {
    if (SI) { siFocusFirst(true); return; }
    const root = document.createElement("div");
    root.className = "si";
    root.id = "__signin";
    root.innerHTML = siHtml();
    document.body.appendChild(root);
    document.documentElement.classList.add("si-lock");
    SI = { root, step: "signin", email: "", session: "", busy: false, opener: document.activeElement };
    root.addEventListener("keydown", siKeydown);
    root.addEventListener("input", (ev) => {
      const t = ev.target;
      if (t.getAttribute && t.getAttribute("aria-invalid")) {
        t.removeAttribute("aria-invalid");
        if (t.dataset.d) t.setAttribute("aria-describedby", t.dataset.d); else t.removeAttribute("aria-describedby");
      }
    });
    root.addEventListener("submit", (ev) => { ev.preventDefault(); siSubmit(ev.target.dataset.form); });
    root.addEventListener("click", (ev) => {
      if (ev.target === root) { if (SI.step === "signin" || SI.step === "forgot") siClose(); return; }
      const t = ev.target.closest("[data-si]");
      if (!t) return;
      const act = t.dataset.si;
      if (act === "close") siClose();
      else if (act === "eye") siEye(t, siQ("#" + t.dataset.for).type === "password");
      else if (act === "to") {
        const em = (siValueOf("si-email") || siValueOf("si-email-f")).trim();
        if (em) SI.email = em;
        siShow(t.dataset.to);
      } else if (act === "resend") siResend();
      else if (act === "idp") siIdp(t);
    });
    siShow("signin");
  }

  /* ======================================================================
     SCOPED FEED LOADER (ADR 002: the client never filters a superset).
       - entry slice   -> static /feed.entry.json (operator-only since #237; screens use /api/feed)
       - SaaS screens  -> GET /api/feed with the Bearer token (server-scoped)
       - ?demo=1       -> co-located ./feed.json (harness only; a screen-local
                          synthetic SCOPED slice — never the root full feed, so
                          the demo path cannot leak cross-industry data either)
     Never falls back to the root feed.json on a SaaS screen — a 403 (operator/
     unprovisioned) yields an honest no-access state, not the full feed.
     ====================================================================== */
  async function fetchJson(url) {
    const r = await fetch(url, { cache: "no-store" });
    if (!r.ok) throw Object.assign(new Error("HTTP " + r.status), { status: r.status });
    return r.json();
  }
  async function loadScopedFeed(opts) {
    opts = opts || {};
    const demo = new URLSearchParams(location.search).get("demo");
    if (demo) {
      try { return { data: await fetchJson("./feed.json") }; }
      catch (e) { return { error: "demo feed indisponível (" + (e.status || e.message) + ")" }; }
    }
    if (opts.entry) {
      // static entry slice — operator-only since #237 (needs ?opkey at the edge); client
      // screens use the server-scoped path below.
      try { return { data: await fetchJson(opts.entryUrl || "/feed.entry.json") }; }
      catch (e) { return { error: "feed de entrada indisponível" }; }
    }
    // SaaS: server-authoritative per-tenant scoping.
    const st = await ensureSession();
    if (st === "ended") return { needAuth: true };
    if (st === "offline" && !isLoggedIn()) {
      const cached = await readUserFeed();
      return cached ? { data: cached.data, offline: true, cachedAt: cached.at } : { needAuth: true, offline: true };
    }
    try {
      // #285: revalidate (ETag → 304) instead of re-downloading the whole scoped feed each open
      const r = await fetch("/api/feed", { cache: "no-cache",
        headers: { authorization: `Bearer ${getIdToken()}` } });
      if (r.status === 401) { try { sessionStorage.removeItem(TOKEN_KEY); } catch (e) {} return { needAuth: true }; }
      if (r.status === 403) {
        const j = await r.json().catch(() => ({}));
        return { noAccess: true, billing: j.billing || null, upgrade: j.upgrade || null };
      }
      if (!r.ok) return { error: "feed indisponível (HTTP " + r.status + ")" };
      const data = await r.json();
      writeUserFeed(data);
      return { data };
    } catch (e) {
      // #162: offline / weak signal — the LAST feed this same user loaded, flagged as such
      const cached = await readUserFeed();
      if (cached) return { data: cached.data, offline: true, cachedAt: cached.at };
      return { error: "falha de rede ao carregar o feed" };
    }
  }

  /* ---- #162 per-user offline feed ---------------------------------------------
     One cache entry, keyed by the user's `sub`; writing it for user B deletes user A's.
     Read back only for the same `sub` — from the live token, or (installed app launched
     offline) from the device-session marker while it is inside its idle window. Wiped by
     clearUserData() on logout / server-ended session. The operator (?opkey) feed never
     comes through here. */
  function currentSub() {
    const p = decodeJwt(getIdToken() || "") || {};
    if (p.sub) return p.sub;
    try {
      const m = JSON.parse(localStorage.getItem(DEVICE_SESSION_KEY) || "{}");
      if (m.sub && m.last_active && Date.now() - m.last_active < (m.idle_days || 7) * 86400000) return m.sub;
    } catch (e) {}
    return null;
  }
  async function writeUserFeed(data) {
    const sub = currentSub();
    if (!sub || !global.caches) return;
    try {
      const c = await caches.open(USER_FEED_CACHE);
      for (const k of await c.keys()) { if (!k.url.endsWith("/__feed/" + sub)) await c.delete(k); }
      await c.put("/__feed/" + sub, new Response(JSON.stringify({ at: new Date().toISOString(), data }),
        { headers: { "content-type": "application/json" } }));
    } catch (e) { /* quota / private mode: offline copy is best-effort */ }
  }
  async function readUserFeed() {
    const sub = currentSub();
    if (!sub || !global.caches) return null;
    try {
      const c = await caches.open(USER_FEED_CACHE);
      const r = await c.match("/__feed/" + sub);
      return r ? await r.json() : null;
    } catch (e) { return null; }
  }

  // Mirrors tenant_config.ENTRY_INDUSTRIES (Python is the source of truth; the
  // server rejects anything outside this set regardless of what's picked here —
  // same duplication convention infra/app.py's _INDUSTRY_GROUPS already uses).
  const ENTRY_INDUSTRIES = ["agri-funds", "betting", "consorcio", "crypto", "real-estate-funds"];

  // Lazy Entry-tier self-registration (see docs/google-oauth-runbook.md) and #249 invite
  // redemption: the user-initiated writes that turn an authenticated-but-unprovisioned
  // Google/Apple login into a tenant member. After either succeeds the CURRENT id token still has
  // no custom:tenant claim (lambda_pretoken.py resolves it at the NEXT token issuance), so trade
  // the session cookie for a fresh token (/api/session/refresh re-runs the trigger) and reload.
  // Only if that fails, sign in again with the SAME provider (it used to be always Google, which
  // sent an Apple user to the wrong screen).
  async function postRegister(body) {
    const r = await fetch("/api/register", {
      method: "POST",
      headers: { authorization: `Bearer ${getIdToken()}`, "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const j = await r.json().catch(() => ({}));
      throw new Error(j.error || ("HTTP " + r.status));
    }
  }
  async function reissueToken() {
    const idp = idpName(decodeJwt(getIdToken() || "") || {});
    try { sessionStorage.removeItem(TOKEN_KEY); } catch (e) {}
    _noSession = false;
    if ((await ensureSession()) === "ok" && (decodeJwt(getIdToken() || "") || {})["custom:tenant"]) {
      location.reload();
      return;
    }
    await login(/apple/i.test(idp) ? "SignInWithApple" : "Google");
  }
  function idpName(claims) {
    try { return String((JSON.parse(claims.identities || "[]")[0] || {}).providerName || ""); }
    catch (e) { return String(((claims.identities || [])[0] || {}).providerName || ""); }
  }
  async function completeRegistration(industries) {
    await postRegister({ industries });
    await reissueToken();
  }
  async function redeemInvite(code) {
    await postRegister({ invite: code });
    await reissueToken();
  }

  /* ---- #187 upgrade path -------------------------------------------------------
     Entry is a paid plan with a 14-day trial; SaaS is sold per module (ADR 024 bands). A CTA
     links to the storefront ONLY when the server says the storefront can fulfil it
     (`upgrade.live`, ONCA_UPGRADE_LIVE on /api/feed) — before that a checkout can't attach to
     the tenant and the customer would pay for nothing, so the CTA is a contact e-mail instead.
     `ref` is the opaque tenant id from the token, never an e-mail. */
  const SAAS_BANDS = {
    saas_premium: ["banking", "investment-banking"],
    saas_mid: ["insurance", "asset-management", "wealth-management", "financial-data-analytics",
               "acquiring", "agri-funds"],
    saas_entry: ["fintech", "advisory", "betting", "crypto", "consorcio", "real-estate-funds"],
  };
  function bandOf(module) {
    return Object.keys(SAAS_BANDS).find((b) => SAAS_BANDS[b].indexOf(module) >= 0) || null;
  }
  function tenantRef() {
    const p = decodeJwt(getIdToken()) || {};
    return String(p["custom:tenant"] || "");
  }
  // Curated combos (ADR 024 amendment 2026-10-02) come from the server (`upgrade.combos`, built
  // from tenant_config.COMBOS) — the page keeps no copy. For tier "saas_combo", `module` is the
  // combo id and the link carries `combo=` instead of `module=`.
  function combosOf(upgrade) { return (upgrade && upgrade.combos) || {}; }
  function comboOf(module, upgrade) {
    const all = combosOf(upgrade);
    const id = Object.keys(all).find((c) => (all[c].modules || []).indexOf(module) >= 0);
    return id ? Object.assign({ id }, all[id]) : null;
  }
  function upgradeHref(tier, module, upgrade, ref) {
    ref = ref || tenantRef();
    const combo = tier === "saas_combo" ? combosOf(upgrade)[module] : null;
    const ok = upgrade && upgrade.live && /^[A-Za-z0-9_-]{1,64}$/.test(ref) && module
      && (tier === "saas_combo" ? !!combo
        : tier === "entry" ? ENTRY_INDUSTRIES.indexOf(module) >= 0 : (SAAS_BANDS[tier] || []).indexOf(module) >= 0);
    if (!ok) {
      const what = tier === "saas_combo" ? "Combo " + (combo ? combo.name : module)
        : (tier === "entry" ? "Entry" : "SaaS") + (module ? " · " + indLabel(module) : "");
      return "mailto:contato@onssa.org?subject=" + encodeURIComponent(`Assinar Onça — ${what}`);
    }
    const q = new URLSearchParams(Object.assign({ product: "onca", tier },
      tier === "saas_combo" ? { combo: module } : { module },
      { ref, return: location.origin + "/exec?upgraded=1" }));
    return String(upgrade.storefront || "https://signals-llc.store").replace(/\/$/, "") + "/?" + q;
  }
  // "Teste grátis: N dias restantes · Assinar" — only for a storefront-managed tenant in trial.
  function billingBannerHTML(data) {
    const b = (data && data.billing) || null;
    if (!b || b.state !== "trial" || !b.trial_until) return "";
    const days = Math.max(0, Math.ceil((new Date(b.trial_until) - Date.now()) / 86400000));
    const mod = (b.trial_modules || [])[0] || "";
    return `<div class="trialbar" role="status"><span>Teste grátis: <b>${days}</b> ${days === 1 ? "dia restante" : "dias restantes"}
      ${mod ? "· " + esc(indLabel(mod)) : ""}</span>
      ${APP ? `<span class="hd-note">${PLAN_NOTE}</span>`
        : `<a class="btn btn--primary btn--sm" data-upg="${esc(mod || "entry")}" href="${esc(upgradeHref("entry", mod, data.upgrade))}">Assinar Entry · R$ 490/mês</a>`}</div>`;
  }

  // A full-panel login/no-access gate (honest, never a silent empty grid).
  function gateHTML(kind, ctxLabel, res) {
    const ICO = (k) => (U.EMPTY_ICONS || {})[k] || k;
    if (kind === "needAuth") {
      return `<div class="empty gate gate--auth"><div class="em-ico" aria-hidden="true">${ICO("◐")}</div>
        <div class="em-t">Entre para ver ${esc(ctxLabel)}</div>
        <div class="em-d">Use o e-mail corporativo cadastrado pela sua empresa, ou sua conta Apple ou Google.
          Você verá só os setores licenciados para a sua conta.</div>
        <div style="margin-top:var(--s3)"><button class="btn btn--primary" id="__gateLogin">Entrar</button></div>
        <div class="em-d" style="margin-top:var(--s3)">Ainda não tem conta? <a href="/pricing.html">Ver planos</a> ·
          <a href="/sample/">Ver exemplo</a> · <a href="/docs/">Como funciona</a> · <a href="/">Início</a></div></div>`;
    }
    if (kind === "noAccess") {
      const bill = (res && res.billing) || null;
      if (bill && (bill.state === "trial_expired" || bill.state === "lapsed")) {
        const ended = bill.state === "trial_expired";
        const mods = ended ? (bill.trial_modules || []) : (bill.lapsed_modules || []);
        const combos = ended ? [] : (bill.lapsed_combos || []);
        const ctas = (mods.length || combos.length ? mods : [""]).map((m) => {
          const band = (bill.bands || {})[m];
          const tier = ended || !band ? "entry" : band;
          return `<a class="btn btn--primary" data-upg="${esc(m || tier)}" href="${esc(upgradeHref(tier, m, res.upgrade))}">Assinar${m ? " " + esc(indLabel(m)) : ""}</a>`;
        }).concat(combos.map((c) => {
          const co = combosOf(res.upgrade)[c];
          return `<a class="btn btn--primary" data-upg="${esc("combo:" + c)}" href="${esc(upgradeHref("saas_combo", c, res.upgrade))}">Assinar combo ${esc(co ? co.name : c)}</a>`;
        })).join(" ");
        return `<div class="empty gate"><div class="em-ico" aria-hidden="true">${ICO("◐")}</div>
          <div class="em-t">${ended ? "Seu teste grátis terminou" : "Sua assinatura não está ativa"}</div>
          <div class="em-d">${ended ? "Os 14 dias de teste acabaram." : "O pagamento da assinatura foi encerrado."}
            ${APP ? PLAN_NOTE : `Assine para voltar a ver ${esc(ctxLabel)}.`} Nada do seu histórico foi apagado.</div>
          ${APP ? "" : `<div style="margin-top:var(--s3)">${ctas}</div>
          <div class="em-d" style="margin-top:var(--s2)"><a href="/pricing.html">Ver planos</a></div>`}</div>`;
      }
      if (isFederated()) {
        // #248/#249: Apple or Google with no tenant. A Hide-My-Email relay address can never match
        // the corporate e-mail an operator mapped, so the ways IN to an existing organization come
        // first — (1) the company e-mail, (2) an invite code — and only then (3) a NEW individual
        // account, labelled as such. Nothing here is pre-selected or automatic.
        const claims = decodeJwt(getIdToken() || "") || {};
        const who = /apple/i.test(idpName(claims)) ? "Apple" : "Google";
        const relay = /@privaterelay\.appleid\.com$/i.test(String(claims.email || ""));
        return `<div class="empty gate gate--join"><div class="em-ico" aria-hidden="true">${ICO("◐")}</div>
          <div class="em-t">Sua conta ${who} ainda não está vinculada a uma organização</div>
          <ol class="join">
            <li class="join__step"><div class="join__h">Entre com o e-mail cadastrado pela sua empresa</div>
              <div class="em-d">${relay
                ? `<b>Você ocultou seu e-mail na Apple</b>, e com o e-mail oculto não encontramos a conta da sua
                   empresa. Saia e entre de novo escolhendo <b>Compartilhar meu e-mail</b> — ou use um código de convite.`
                : `Se a sua empresa já usa o Onça, saia e entre com o e-mail que ela cadastrou.`}</div>
              <button type="button" class="btn" id="__gateLogout">Entrar com outro e-mail</button></li>
            <li class="join__step"><div class="join__h">Tenho um código de convite</div>
              <form id="__invForm" class="join__inv" novalidate>
                <label class="em-d" for="__invCode">O código que o responsável pelo Onça na sua empresa enviou</label>
                <input id="__invCode" name="invite" autocomplete="one-time-code" autocapitalize="characters"
                  spellcheck="false" placeholder="XXXXX-XXXXX-XXXXX-XXXXX" maxlength="40">
                <div id="__invErr" class="badge badge--crit" role="alert" style="display:none"></div>
                <button type="submit" class="btn btn--primary">Entrar na organização</button>
              </form></li>
            <li class="join__step"><div class="join__h">Criar uma conta individual nova</div>
              <div class="em-d">Só se você <b>não</b> faz parte de uma organização que já usa o Onça: uma conta
                separada, só sua, com teste grátis de 14 dias no plano Entry${APP ? "" : " (R$ 490/mês depois do teste, um setor)"}.
                Não pedimos cartão agora.</div>
              <form id="__regForm" class="join__reg">
                ${ENTRY_INDUSTRIES.map((s) => `<label class="cvsub" style="display:block;margin:6px 0">
                  <input type="radio" name="ind" value="${esc(s)}"> ${esc(indLabel(s))}</label>`).join("")}
                <div id="__regErr" class="badge badge--crit" style="display:none;margin-top:var(--s2)"></div>
                <button type="submit" class="btn" style="margin-top:var(--s3)">Criar conta individual</button>
              </form></li>
          </ol></div>`;
      }
      // 403 "no entitlement": signed in, but the account maps to no sector at all. Say WHO is signed
      // in (the usual cause is a personal address instead of the corporate one the operator
      // mapped) and give two ways out. A support e-mail is not a purchase CTA (#258 holds in-app).
      const who = (decodeJwt(getIdToken() || "") || {}).email || "";
      return `<div class="empty gate gate--none"><div class="em-ico" aria-hidden="true">${ICO("⦸")}</div>
        <div class="em-t">Nenhum setor habilitado para esta conta</div>
        <div class="em-d">${who ? `Você entrou como <b>${esc(who)}</b>. ` : ""}Esta conta ainda não está vinculada a
          nenhum setor do Onça — por isso não há dados para mostrar aqui.</div>
        <div class="em-d">Se a sua empresa já usa o Onça, entre com o e-mail que ela cadastrou — ou peça ao
          responsável pelo Onça na empresa para incluir este e-mail.</div>
        <div class="gate-acts" style="margin-top:var(--s3)"><button type="button" class="btn btn--primary" id="__gateLogout">Entrar com outra conta</button>
          <a class="btn" href="mailto:contato@onssa.org?subject=${encodeURIComponent("Acesso ao Onça" + (who ? " — " + who : ""))}">Falar com o suporte</a></div></div>`;
    }
    return U.empty("Feed indisponível", kind || "Não foi possível carregar o feed.", "!");
  }
  function mountGate(el, kind, ctxLabel, res) {
    el.innerHTML = gateHTML(kind, ctxLabel, res);
    const b = el.querySelector("#__gateLogin");
    if (b) b.onclick = login;
    const lo = el.querySelector("#__gateLogout");
    if (lo) lo.onclick = logout;
    const f = el.querySelector("#__regForm");
    if (f) f.addEventListener("submit", async (e) => {
      e.preventDefault();
      const picked = Array.from(f.querySelectorAll('input[name="ind"]:checked')).map((i) => i.value);
      const err = f.querySelector("#__regErr");
      const btn = f.querySelector('button[type="submit"]');
      if (picked.length !== 1) { err.textContent = "Escolha um setor."; err.style.display = ""; return; }
      err.style.display = "none"; btn.disabled = true; btn.textContent = "Ativando…";
      try { await completeRegistration(picked); }
      catch (ex) {
        err.textContent = ex.message || "Falha ao registrar.";
        err.style.display = ""; btn.disabled = false; btn.textContent = "Criar conta individual";
      }
    });
    const inv = el.querySelector("#__invForm");
    if (inv) inv.addEventListener("submit", async (e) => {
      e.preventDefault();
      const code = inv.querySelector("#__invCode").value.trim();
      const err = inv.querySelector("#__invErr");
      const btn = inv.querySelector('button[type="submit"]');
      if (code.replace(/[\s-]/g, "").length < 20) { err.textContent = "Digite o código completo (20 letras e números)."; err.style.display = ""; return; }
      err.style.display = "none"; btn.disabled = true; btn.textContent = "Verificando…";
      try { await redeemInvite(code); }
      catch (ex) {
        err.textContent = ex.message || "Não foi possível usar o código.";
        err.style.display = ""; btn.disabled = false; btn.textContent = "Entrar na organização";
      }
    });
  }

  /* ======================================================================
     FEED-CARD SELECTORS (read the shape build_feed already produces).
     ====================================================================== */
  const feed = (D) => (D && D.feed) || [];
  const lensSet = (c) => new Set(c.lenses || []);
  const hasLens = (c, ...ls) => { const s = lensSet(c); return ls.some((l) => s.has(l)); };
  const hasTopic = (c, ...ts) => { const s = new Set(c.topics || []); return ts.some((t) => s.has(t)); };
  const byDateThreat = (a, b) => (b.date || "").localeCompare(a.date || "") || (b.threat_score - a.threat_score);

  /* ======================================================================
     CORE COMPONENT — a cited feed card (the drill-down unit).
     Same .exc idiom as the admin exceptions feed: tier badge (color+glyph+word),
     entity, date, linkified narrative, inference label when derived, and the
     clickable citation footer. Clicking opens the shared drawer.
     ====================================================================== */
  // Industry slug -> pt-BR label (screen-agnostic: the standalone screens don't load
  // industries.js, so the change panel carries its own labels).
  const INDUSTRY_LABELS = {
    acquiring: "Adquirência", fintech: "Fintechs", banking: "Bancos", insurance: "Seguros",
    "investment-banking": "Banco de investimento", consorcio: "Consórcios",
    "asset-management": "Gestão de ativos", "wealth-management": "Wealth",
    "real-estate-funds": "FIIs", "agri-funds": "FIAGRO", "private-markets": "Private markets",
    "financial-data-analytics": "Dados & analytics", advisory: "Advisory", crypto: "Cripto",
    betting: "Apostas", "closed-pension": "Previdência fechada", securitization: "Securitização",
  };
  const indLabel = (s) => INDUSTRY_LABELS[s] || s;

  /* ADR 009 §5 — "Mudança regulatória" panel: the change intelligence carried on a
     regulatory card (Phase A change list + §3 rated record). Blast radius + difficulty
     are color+glyph+WORD (never color alone) and labeled inference; the change text +
     effective date are sourced. Empty string for a card with no change intel. */
  function _blastBadge(b) {
    const m = { market: ["crit", "▲", "amplo"], sector: ["high", "◆", "setorial"],
                narrow: ["med", "●", "restrito"] };
    const [cls, g, word] = m[b.band] || ["low", "▬", b.band || "—"];
    return `<span class="badge badge--${cls}"><span class="g" aria-hidden="true">${g}</span>` +
      `alcance ${word}${b.n_entities != null ? " · " + b.n_entities + " entid." : ""}</span>`;
  }
  function _diffBadge(d) {
    const m = { high: ["crit", "▲", "alta"], medium: ["high", "◆", "média"], low: ["low", "▬", "baixa"] };
    const [cls, g, word] = m[d.band] || ["low", "▬", d.band || "—"];
    return `<span class="badge badge--${cls}"><span class="g" aria-hidden="true">${g}</span>dificuldade ${word}</span>`;
  }
  function hasChange(c) {
    return !!(c && (c.change_record || c.n_changes || (c.changes || []).length || c.consolidated));
  }
  /* #294: the regulator's consolidated text: its version, the latest amending acts with the
     articles each changed (BCB's own list, so sourced, not inference) and, when a new version
     was archived, the article-level diff against the previous one. */
  function consolidatedBlock(k) {
    if (!k) return "";
    const url = /^https:\/\/www\.bcb\.gov\.br\//.test(k.url || "") ? k.url : "";
    const head = `<div class="chg-line"><b>Texto consolidado</b> <span class="cvsub">(${esc(k.source || "BCB")}` +
      `${k.versao ? " · versão " + esc(k.versao) : ""})</span>` +
      `${url ? ` · <a href="${esc(url)}" target="_blank" rel="noopener">norma no BCB ↗</a>` : ""}</div>`;
    const revoked = k.revoked ? `<div class="chg-line"><span class="badge badge--crit">revogada ou cancelada</span></div>` : "";
    const am = (k.amendments || []).length
      ? `<ul class="chg-list">${k.amendments.map((a) => `<li>${esc(a.act || "")}` +
          `${a.effective ? ` <span class="cvsub">(a partir de ${esc(U.fmtDate(a.effective))})</span>` : ""}` +
          `: ${esc(a.detail || "")}</li>`).join("")}</ul>` : "";
    const diff = k.diff && k.diff.summary
      ? `<div class="chg-line"><b>Desde a versão anterior arquivada:</b> ${esc(k.diff.summary)}</div>` : "";
    return `<div class="chg-consol">${head}${revoked}${am}${diff}</div>`;
  }
  function changePanel(c) {
    if (!hasChange(c)) return "";
    const rec = c.change_record;
    const changes = c.changes || [];
    const list = changes.length
      ? `<ul class="chg-list">${changes.slice(0, 6).map((ch) =>
          `<li>${esc(ch.verb || "")} ${esc((ch.targets || []).map((t) => t.label).join(" e "))}` +
          `${(ch.articles || []).length ? ` <span class="cvsub">(${esc((ch.articles || []).join("; "))})</span>` : ""}</li>`).join("")}</ul>`
      : "";
    // Show the PRECISE affected cohort (#70) — `industries` is recall-first for scoping.
    const inds = (c.affected_industries && c.affected_industries.length ? c.affected_industries
      : (rec && rec.affected_industries)) || c.industries || [];
    const chips = inds.length
      ? `<div class="chiprow">${inds.map((s) => `<span class="chip">${esc(indLabel(s))}</span>`).join("")}</div>` : "";
    let rated = "";
    if (rec) {
      const eff = rec.effective_date ? `<span class="badge badge--ghost">vigência ${esc(U.fmtDate(rec.effective_date))}</span>`
        : (c.days_to_deadline != null ? `<span class="badge badge--ghost">${c.days_to_deadline}d p/ vigência</span>` : "");
      const drivers = (rec.difficulty && rec.difficulty.drivers || []).length
        ? `<div class="cvsub">Fatores: ${(rec.difficulty.drivers).map(esc).join(" · ")}</div>` : "";
      const surfaces = (rec.affected_surfaces || []).length
        ? `<div class="cvsub">Superfícies: ${rec.affected_surfaces.map(esc).join(" · ")}</div>` : "";
      rated = `<div class="chg-rated">
        <div class="chiprow">${_blastBadge(rec.blast_radius || {})} ${_diffBadge(rec.difficulty || {})} ${eff}
          <span class="badge badge--infer">inferência</span></div>
        ${rec.change ? `<div class="chg-line"><b>Mudança:</b> ${esc(rec.change)}</div>` : ""}
        ${rec.impact ? `<div class="chg-line"><b>Impacto:</b> ${esc(rec.impact)}</div>` : ""}
        ${rec.action_required ? `<div class="chg-line"><b>Ação:</b> ${esc(rec.action_required)}</div>` : ""}
        ${surfaces}${drivers}</div>`;
    }
    const n = c.n_changes || changes.length || 0;
    const count = n ? `${n} ${n === 1 ? "alteração" : "alterações"}` : "texto consolidado";
    return `<details class="fold chg"><summary><span class="tw" aria-hidden="true">▸</span> Mudança regulatória` +
      `<span class="demoted">— ${count}${rec ? " · impacto avaliado (inferência)" : ""}</span></summary>` +
      `<div class="chg-bd">${chips}${list}${consolidatedBlock(c.consolidated)}${rated}</div></details>`;
  }

  function cardHTML(c, i) {
    const model = U.citationModel(c);
    const infer = c.is_inference
      ? ' <span class="badge badge--infer">inferência</span>' : "";
    // #290: a derived indicator with nothing to cite (silence) is not an unsourced fact.
    const noSrc = model.entries.length ? "" : c.mode === "derived"
      ? ' <span class="badge badge--infer">indicador derivado</span>'
      : ' <span class="badge badge--crit"><span class="g" aria-hidden="true">⚠</span>sem fonte</span>';
    const footer = model.entries.length ? U.citationFooter(model)
      : `<div class="cites"><span class="cite-grp"><span class="src">Sem fonte pública clicável</span>
         — apenas id de sinal interno (${esc((c.source_ids || [])[0] || "—")})</span></div>`;
    return `<div class="exc" data-i="${i}" role="button" tabindex="0" aria-label="Abrir detalhe">
      <div class="exc__row1">
        ${U.tierBadge(c.threat_score)}
        <span class="exc__ent">${esc(c.entity_label || c.subject_label || c.entity || "—")}</span>
        <span class="exc__date">${esc(U.fmtDate(c.date))}</span>
        <span class="spacer" style="flex:1"></span>${infer}${noSrc}
      </div>
      <div class="exc__body">${U.linkifyNarrative(c.narrative, model)}</div>
      ${footer}
      ${changePanel(c)}
    </div>`;
  }
  // Render a list of cards into `el`, wiring the drawer. `empty` = honest empty state.
  function renderCards(el, cards, emptyState) {
    if (!cards.length) { el.innerHTML = U.empty(emptyState.t, emptyState.d, emptyState.ico || "○"); return; }
    el.innerHTML = cards.map((c, i) => cardHTML(c, i)).join("");
    const open = (i) => openCard(cards[i]);
    el.querySelectorAll(".exc[data-i]").forEach((row) => {
      const i = +row.dataset.i;
      row.addEventListener("click", (e) => {
        if (e.target.closest("a") || e.target.closest(".chg")) return;  // link / change panel
        open(i);
      });
      row.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(i); } });
    });
  }

  /* ---- shared drawer (card + entity drill-down) ------------------------ */
  let DATA_REF = {};
  function setData(d) { DATA_REF = d || {}; }
  function attrsOf(eid) { return ((DATA_REF.entity_attrs || {})[eid]) || {}; }
  function entityRec(eid) { return (DATA_REF.entities || []).find((e) => e.entity === eid) || null; }

  function openCard(c) {
    // #287: the page that hosts the board (/exec) counts the open — the card id only
    try { document.dispatchEvent(new CustomEvent("onca-card", { detail: { id: c.id || null } })); } catch (e) {}
    const a = attrsOf(c.entity);
    const model = U.citationModel(c);
    const rec = entityRec(c.entity);
    const spark = rec && rec.timeline && rec.timeline.length
      ? `<div class="chartcanvas" style="margin:var(--s2) 0">${U.sparkline(
          rec.timeline.map((t) => t.max_score), { w: 460, h: 40, stroke: "var(--cat-steel)", label: "ameaça no tempo" })}</div>` : "";
    const ms = rec && rec.market_share_pct != null
      ? `${rec.market_share_pct}% <span class="cvsub">(IF.data)</span>`
      : `<span class="badge badge--infer">sem IF.data</span>`;
    document.getElementById("drTitle").textContent = c.entity_label || c.subject_label || "Detalhe";
    document.getElementById("drBody").innerHTML = `
      <div class="exc__row1" style="gap:var(--s2)">${U.tierBadge(c.threat_score)}
        ${c.is_inference ? '<span class="badge badge--infer">inferência</span>' : ""}
        <span class="exc__date">${esc(U.fmtDate(c.date))}</span></div>
      <div class="callout" style="margin-top:var(--s3)">${U.linkifyNarrative(c.narrative, model)}
        ${model.entries.length ? U.citationFooter(model)
          : `<div class="cites"><span class="cite-grp"><span class="src">Sem fonte pública clicável</span></span></div>`}</div>
      ${changePanel(c)}
      ${spark}
      <dl class="kv">
        <dt>Entidade</dt><dd>${esc(a.display_name || c.entity_label || c.entity || "—")}</dd>
        <dt>Indústrias</dt><dd>${esc((a.industries || rec && rec.industries || []).join(", ") || "—")}</dd>
        <dt>Ticker</dt><dd>${esc(a.ticker || "—")}</dd>
        <dt>Controle</dt><dd>${esc(a.ownership || "—")}</dd>
        <dt>Market share</dt><dd>${ms}</dd>
        <dt>Momentum</dt><dd>${rec ? rec.momentum : 0} <span class="cvsub">(contagem ponderada de expansão)</span></dd>
        <dt>Lentes</dt><dd>${esc((c.lenses || []).join(", ") || "—")}</dd>
      </dl>`;
    openDrawer();
  }
  function openDrawer() {
    const d = document.getElementById("drawer"); if (!d) return;
    d.classList.add("open"); d.setAttribute("aria-hidden", "false");
    document.getElementById("scrim").classList.add("open");
  }
  function closeDrawer() {
    const d = document.getElementById("drawer"); if (!d) return;
    d.classList.remove("open"); d.setAttribute("aria-hidden", "true");
    document.getElementById("scrim").classList.remove("open");
  }
  function wireDrawer() {
    const c = document.getElementById("drClose"), s = document.getElementById("scrim");
    if (c) c.onclick = closeDrawer;
    if (s) s.onclick = closeDrawer;
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
  }

  /* ======================================================================
     PANEL — KPI tiles (slim). tiles = [[label, value], ...]
     ====================================================================== */
  function renderKpis(el, tiles) {
    el.innerHTML = tiles.map(([l, n]) =>
      `<div class="tile tile--slim"><div class="tile__n num">${n == null ? "—" : n}</div>
       <div class="tile__l">${esc(l)}</div></div>`).join("");
  }

  /* ======================================================================
     PANEL — Comparar (closed-roster multi-entity threat × momentum).
     Ideal for a bounded roster (acquirers, insurers, gestoras). One aligned row
     per entity: peak-threat tier (color+glyph+word), a threat-over-time sparkline,
     a momentum bar (weighted expansion COUNT — never a 0–1 index), and market
     share ONLY when a sourced IF.data figure exists (else an "sem IF.data" infer
     chip — never an invented %). Small-multiples, not an overlaid spaghetti line,
     so it degrades honestly when a series is sparse.
     ====================================================================== */
  function renderComparar(el, D, opts) {
    opts = opts || {};
    let ents = (D.entities || []).slice();
    if (opts.filter) ents = ents.filter(opts.filter);
    ents.sort((a, b) => (b.peak_score || 0) - (a.peak_score || 0) || (b.momentum || 0) - (a.momentum || 0));
    ents = ents.slice(0, opts.limit || 12);
    if (!ents.length) { el.innerHTML = U.empty("Sem roster", "Nenhuma entidade escopada neste contexto.", "○"); return; }
    const maxMom = Math.max(1, ...ents.map((e) => e.momentum || 0));
    el.innerHTML = `<div class="covstrip">` + ents.map((e) => {
      const t = U.tierOf(e.peak_score);
      const series = (e.timeline || []).map((d) => d.max_score);
      const momPct = Math.round(((e.momentum || 0) / maxMom) * 100);
      const ms = (e.market_share_pct == null)
        ? `<span class="badge badge--infer">sem IF.data</span>`
        : `<span class="cvsub num">${e.market_share_pct}%</span>`;
      return `<div class="covrow" data-ent="${esc(e.entity)}" role="button" tabindex="0"
          style="grid-template-columns:160px 1fr 96px 92px;cursor:pointer">
        <div><div class="cvname">${esc(e.label)}</div>
          <div class="cvsub">${e.total || 0} sinais · mom ${e.momentum || 0}</div></div>
        <div class="cvspark chartcanvas">${U.sparkline(series, { w: 240, h: 26,
          stroke: "var(--cat-steel)", label: e.label + " ameaça no tempo" })}</div>
        <div class="cvflag">${U.tierBadge(e.peak_score)}</div>
        <div style="min-width:0">
          <div style="height:8px;border-radius:999px;background:var(--surface-3);overflow:hidden">
            <span style="display:block;height:100%;width:${momPct}%;background:var(--cat-teal)"></span></div>
          <div class="cvsub" style="text-align:right">${ms}</div></div>
      </div>`;
    }).join("") + `</div>
      <div class="legend">
        <span class="sw"><span class="dot" style="background:var(--cat-steel)"></span>ameaça (pico) no tempo</span>
        <span class="sw"><span class="dot" style="background:var(--cat-teal)"></span>momentum de expansão (contagem)</span>
        <span class="sw">market share só quando há IF.data — nunca estimado</span>
      </div>`;
    // Row -> open the entity's most recent card (drill to source).
    el.querySelectorAll(".covrow[data-ent]").forEach((row) => {
      const ent = row.dataset.ent;
      const go = () => {
        const c = feed(D).filter((x) => x.entity === ent).sort(byDateThreat)[0];
        if (c) openCard(c);
      };
      row.addEventListener("click", go);
      row.addEventListener("keydown", (e) => { if (e.key === "Enter") go(); });
    });
  }

  /* ======================================================================
     PANEL — Regulatório (rules feed). Filters the scoped feed to regulatory
     cards (lens regulatory/dou or topic regulação). `sources` narrows to a lens
     subset (e.g. DOU-only for SUSEP/PREVIC/CADE). Optional thin-coverage caveat.
     ====================================================================== */
  function renderRegulatorio(el, D, opts) {
    opts = opts || {};
    const all = feed(D).filter((c) =>
      (opts.lenses ? hasLens(c, ...opts.lenses) : hasLens(c, "regulatory", "dou")) || (!opts.lenses && hasTopic(c, "regulacao")));
    all.sort(byDateThreat);
    const caveat = opts.caveat && all.length < (opts.caveatBelow || 4)
      ? `<div class="callout callout--warn" style="margin-bottom:var(--s3)">${esc(opts.caveat)}</div>` : "";
    if (!all.length) {
      el.innerHTML = caveat + U.empty("Sem sinais regulatórios", opts.emptyD || "Nenhum normativo no feed escopado nesta janela.", "○");
      return;
    }
    // ADR 009 §5 — "Regulatório / Mudanças" facet: pull just the cards carrying a
    // regulatory CHANGE (Phase A list or the §3 rated record). Off by default.
    const nChg = all.filter(hasChange).length;
    const bar = nChg ? `<div class="filterbar" style="margin-bottom:var(--s3)">
        <label class="cvsub"><input type="checkbox" id="__regChg"> só mudanças
          <span class="badge badge--ghost">${nChg}</span></label></div>` : "";
    const wrap = document.createElement("div");
    el.innerHTML = caveat + bar; el.appendChild(wrap);
    const draw = (only) => renderCards(wrap, only ? all.filter(hasChange) : all,
      { t: "Sem mudanças regulatórias", d: "Nenhum normativo com alteração enumerada na janela." });
    draw(false);
    const cb = el.querySelector("#__regChg");
    if (cb) cb.addEventListener("change", () => draw(cb.checked));
  }

  /* ======================================================================
     PANEL — Calendário regulatório (deadlines). Cards carrying a deadline /
     days_to_deadline, soonest first, with an urgency badge (color+glyph+word).
     Reg-lifecycle stage shown when present. Cited like every card.
     ====================================================================== */
  function urgency(days) {
    if (days == null) return { cls: "low", g: "▬", label: "sem prazo" };
    if (days <= 7) return { cls: "crit", g: "▲", label: `${days}d` };
    if (days <= 30) return { cls: "high", g: "◆", label: `${days}d` };
    if (days <= 90) return { cls: "med", g: "●", label: `${days}d` };
    return { cls: "low", g: "▬", label: `${days}d` };
  }
  function renderCalendar(el, D) {
    let cards = feed(D).filter((c) => c.deadline || c.days_to_deadline != null);
    cards.sort((a, b) => (a.days_to_deadline == null ? 1e9 : a.days_to_deadline) - (b.days_to_deadline == null ? 1e9 : b.days_to_deadline));
    if (!cards.length) { el.innerHTML = U.empty("Sem prazos abertos", "Nenhum normativo com prazo em vigor na janela.", "○"); return; }
    el.innerHTML = cards.map((c, i) => {
      const u = urgency(c.days_to_deadline);
      const model = U.citationModel(c);
      const stage = c.current_stage ? `<span class="badge badge--ghost">${esc(String(c.current_stage).replace(/_/g, " "))}</span>` : "";
      return `<div class="qrow" data-i="${i}" role="button" tabindex="0">
        <div class="qrow__type"><span class="badge badge--${u.cls}"><span class="g" aria-hidden="true">${u.g}</span>${u.label}</span></div>
        <div class="qrow__main">
          <div class="qrow__title">${esc(c.subject_label || c.entity_label || "Regulatório")}</div>
          <div class="qrow__meta">${stage}${c.deadline ? `<span>prazo ${esc(U.fmtDate(c.deadline))}</span>` : ""}
            ${model.entries.length ? "" : '<span class="badge badge--crit"><span class="g" aria-hidden="true">⚠</span>sem fonte</span>'}</div>
        </div>
        <div class="qrow__actions"><span class="cvsub">abrir →</span></div>
      </div>`;
    }).join("");
    el.querySelectorAll(".qrow[data-i]").forEach((row) => {
      const i = +row.dataset.i;
      row.addEventListener("click", () => openCard(cards[i]));
      row.addEventListener("keydown", (e) => { if (e.key === "Enter") openCard(cards[i]); });
    });
  }

  /* ======================================================================
     PANEL — Novos entrantes + formation-velocity funnel.
     The discovery moat: authorization/licensing (entrants), participation (pix),
     and public/securities offerings (ofertas). Funnel numbers are CITED COUNTS of
     real filings in the window — explicitly labelled "contagem citada", NEVER a
     market-size estimate (which we don't have and won't fabricate).
     ====================================================================== */
  function renderEntrantsFunnel(el, D) {
    const cnt = (ls) => feed(D).filter((c) => hasLens(c, ...ls)).length;
    const stages = [
      { l: "Autorização", n: cnt(["entrants"]), sub: "licenciamento (BCB)" },
      { l: "Participação", n: cnt(["pix"]), sub: "atividade Pix / DICT" },
      { l: "Oferta", n: cnt(["ofertas", "funds"]), sub: "oferta / registro CVM" },
    ];
    el.innerHTML = `<div style="display:flex;align-items:stretch;gap:var(--s2);flex-wrap:wrap">` +
      stages.map((s, i) => `
        <div class="tile" style="flex:1;min-width:120px">
          <div class="tile__n num">${s.n}</div>
          <div class="tile__l">${esc(s.l)}</div>
          <div class="cvsub" style="margin-top:2px">${esc(s.sub)}</div>
        </div>${i < stages.length - 1 ? '<div style="align-self:center;color:var(--muted);font-size:20px" aria-hidden="true">→</div>' : ""}`).join("") +
      `</div><div class="legend"><span class="sw"><span class="badge badge--infer">contagem citada</span>
        filings reais na janela — não é tamanho de mercado</span></div>`;
  }
  function renderEntrants(el, D) {
    let cards = feed(D).filter((c) => hasLens(c, "entrants", "ofertas", "funds"));
    cards.sort(byDateThreat);
    renderCards(el, cards, { t: "Sem novos entrantes", d: "Nenhuma autorização, oferta ou registro de fundo na janela.", ico: "○" });
  }

  /* ======================================================================
     PANEL — Risco (BCB complaints ranking + entity-tagged distress).
     Complaints ranking is an OFFICIAL cited BCB figure (rank + index). Distress
     carries its evidence grade (regulatory vs news rumor) explicitly — a rumor is
     labelled a rumor, never presented as a filed fact.
     ====================================================================== */
  function renderRisco(el, D) {
    const rep = (D.reputation || []).slice().sort((a, b) => (b.index || 0) - (a.index || 0));
    const dist = (D.distress || []).slice().sort((a, b) => (b.last_seen || "").localeCompare(a.last_seen || ""));
    if (!rep.length && !dist.length) {
      el.innerHTML = U.empty("Sem sinais de risco", "Sem ranking de reclamações ou eventos de estresse para o roster escopado.", "✓");
      return;
    }
    let html = "";
    if (rep.length) {
      html += `<div class="panel__hd" style="border-top:0"><h2>Reclamações · ranking BCB</h2>
        <span class="spacer"></span><span class="hd-note">pior índice primeiro · fonte oficial</span></div>`;
      html += rep.map((r) => `<div class="qrow">
        <div class="qrow__type"><span class="heat ${r.index >= 15 ? "t5" : r.index >= 10 ? "t4" : r.index >= 6 ? "t3" : "t2"}">#${esc(r.rank)}</span></div>
        <div class="qrow__main">
          <div class="qrow__title"><b>${esc(r.company || r.entity)}</b> — índice ${esc(r.index)}
            <span class="badge badge--ghost">${esc(r.category || "")}</span></div>
          <div class="qrow__meta">${esc(r.period || "")} · ${r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">BCB ↗</a>` : "sem link"}</div>
        </div></div>`).join("");
    }
    if (dist.length) {
      html += `<div class="panel__hd"><h2>Estresse corporativo</h2><span class="spacer"></span>
        <span class="hd-note">RJ / falência · grau de evidência explícito</span></div>`;
      html += dist.map((r) => {
        const graded = r.confidence === "regulatory";
        const badge = graded
          ? `<span class="badge badge--crit"><span class="g" aria-hidden="true">▲</span>fato (regulatório)</span>`
          : `<span class="badge badge--warn"><span class="g" aria-hidden="true">◷</span>rumor (notícias)</span>`;
        return `<div class="qrow">
          <div class="qrow__type">${badge}</div>
          <div class="qrow__main">
            <div class="qrow__title"><b>${esc(labelOf(r.entity))}</b> — ${esc(r.label || r.kind)}</div>
            <div class="qrow__meta">${esc(r.latest_title || "")} · ${esc(U.fmtDate(r.last_seen))} · ${r.mentions || 0} menções
              ${r.latest_url ? ` · <a href="${esc(r.latest_url)}" target="_blank" rel="noopener">fonte ↗</a>` : ""}</div>
          </div></div>`;
      }).join("");
    }
    el.innerHTML = html;
  }

  /* ======================================================================
     PANEL — Substituição por Pix. Pix-lens cards framed as substitution
     pressure on card/acquiring rails. Cited cards; honest empty state.
     ====================================================================== */
  function renderPix(el, D) {
    let cards = feed(D).filter((c) => hasLens(c, "pix") || hasTopic(c, "pagamentos"));
    cards.sort(byDateThreat);
    const note = cards.length
      ? `<div class="callout" style="margin-bottom:var(--s3)">Sinais de Pix (DICT, novas modalidades) lidos como
         <b>pressão de substituição</b> sobre trilhos de cartão. Cada cartão traz sua fonte.</div>` : "";
    if (!cards.length) { el.innerHTML = U.empty("Sem sinais de Pix", "Nenhuma atividade de Pix na janela escopada.", "○"); return; }
    const wrap = document.createElement("div");
    el.innerHTML = note; el.appendChild(wrap);
    renderCards(wrap, cards, { t: "Sem sinais de Pix", d: "" });
  }

  /* ======================================================================
     PANEL — Fundos (velocity). CVM class/fund registrations + informe diário +
     FII/FIAGRO + ofertas. Net-new class-registration COUNT is shown as a cited
     share-of-shelf PROXY (dashed infer label) — never an AUM estimate unless a
     sourced IF.data/informe figure exists.
     ====================================================================== */
  function renderFundos(el, D) {
    let cards = feed(D).filter((c) => hasLens(c, "funds", "inf_diario", "ofertas") || hasTopic(c, "fundos"));
    cards.sort(byDateThreat);
    const regCount = feed(D).filter((c) => hasLens(c, "funds")).length;
    const offCount = feed(D).filter((c) => hasLens(c, "ofertas")).length;
    const strip = `<div style="display:flex;gap:var(--s2);flex-wrap:wrap;margin-bottom:var(--s3)">
      <div class="tile" style="flex:1;min-width:150px"><div class="tile__n num">${regCount}</div>
        <div class="tile__l">Registros de classe/fundo</div>
        <div class="cvsub" style="margin-top:2px"><span class="badge badge--infer">proxy de share-of-shelf</span> contagem citada</div></div>
      <div class="tile" style="flex:1;min-width:150px"><div class="tile__n num">${offCount}</div>
        <div class="tile__l">Ofertas em pipeline (CVM)</div>
        <div class="cvsub" style="margin-top:2px">contagem citada</div></div>
    </div>`;
    if (!cards.length) { el.innerHTML = strip + U.empty("Sem movimentação de fundos", "Nenhum registro/oferta na janela.", "○"); return; }
    const wrap = document.createElement("div");
    el.innerHTML = strip; el.appendChild(wrap);
    renderCards(wrap, cards, { t: "Sem movimentação de fundos", d: "" });
  }

  /* ======================================================================
     PANEL — Crença / SWOT competitive thesis (per entity).
     Renders ONLY vetted/active beliefs from the scoped belief store (swot +
     tows/porter curated). Precision-first: nothing un-vetted shows as a fact.
     Slow-cadence contexts (insurers, wealth) reward this accumulated belief.
     ====================================================================== */
  const DIM_PT = { S: "Forças", W: "Fraquezas", O: "Oportunidades", T: "Ameaças" };
  function labelOf(eid) {
    const r = entityRec(eid); if (r) return r.label;
    const a = attrsOf(eid); return a.display_name || eid;
  }
  function renderSWOT(el, D, opts) {
    opts = opts || {};
    const swot = D.swot || {};
    const ents = Object.keys(swot);
    if (!ents.length) {
      el.innerHTML = U.empty("Sem tese acumulada", "Nenhuma crença vetada para o roster escopado ainda — cadência lenta, base em formação.", "○");
      return;
    }
    // entity selector
    const sel = opts.entity && swot[opts.entity] ? opts.entity : ents[0];
    const picker = `<div class="filterbar" style="margin-bottom:var(--s3)">
      <label class="cvsub" for="__swotEnt">Entidade</label>
      <select id="__swotEnt" class="field">${ents.map((e) =>
        `<option value="${esc(e)}" ${e === sel ? "selected" : ""}>${esc(swot[e].label || labelOf(e))}</option>`).join("")}</select></div>`;
    el.innerHTML = picker + `<div id="__swotBody"></div>`;
    const draw = (eid) => {
      const s = swot[eid] || {};
      const dims = s.dimensions || {};
      const counts = s.counts || {};
      const cols = ["S", "W", "O", "T"].map((k) => {
        const bullets = ((dims[k] || {}).bullets || dims[k] || []).filter ? (dims[k].bullets || dims[k] || []) : [];
        const active = (Array.isArray(bullets) ? bullets : []).filter((b) => (b.status || "active") === "active");
        const items = active.length
          ? active.map((b) => `<li>${esc(b.text)} ${b.confidence != null ? U.heat(b.confidence) : ""}</li>`).join("")
          : `<li class="cvsub">${counts[k] ? counts[k] + " crença(s) vetada(s) — detalhe no war room" : "sem crença vetada"}</li>`;
        return `<div class="panel" style="box-shadow:none">
          <div class="panel__hd"><h2>${DIM_PT[k]}</h2><span class="count ${counts[k] ? "" : "count--zero"}">${counts[k] || 0}</span></div>
          <div class="panel__bd"><ul style="margin:0;padding-left:18px;font-size:var(--fs-sm)">${items}</ul></div></div>`;
      }).join("");
      // TOWS/Porter thesis strip
      const tows = (D.tows || {})[eid] || [];
      const porter = (D.porter || {})[eid] || [];
      const thesis = (tows.length || porter.length)
        ? `<div class="callout" style="margin-top:var(--s3)"><b>Tese competitiva</b>
            <ul style="margin:6px 0 0;padding-left:18px;font-size:var(--fs-sm)">
            ${tows.map((b) => `<li><span class="badge badge--ghost">TOWS ${esc(b.dimension)}</span> ${esc(b.text)}</li>`).join("")}
            ${porter.map((b) => `<li><span class="badge badge--ghost">Porter ${esc(b.dimension)}</span> ${esc(b.text)}</li>`).join("")}</ul></div>`
        : "";
      document.getElementById("__swotBody").innerHTML =
        `<div class="grid" style="grid-template-columns:repeat(2,1fr)">${cols}</div>${thesis}`;
    };
    draw(sel);
    const selEl = document.getElementById("__swotEnt");
    if (selEl) selEl.onchange = () => draw(selEl.value);
  }

  /* ======================================================================
     PANEL — Mapa (buyer hero, honest). Ranked bar of entities by peak threat,
     tier-encoded (color+glyph+word). Not a degenerate scatter — a legible rank
     that stays informative when the roster is small.
     ====================================================================== */
  function renderMapa(el, D, opts) {
    opts = opts || {};
    let ents = (D.entities || []).slice().sort((a, b) => (b.peak_score || 0) - (a.peak_score || 0)).slice(0, opts.limit || 12);
    if (!ents.length) { el.innerHTML = U.empty("Sem entidades", "Nenhuma entidade no feed escopado.", "○"); return; }
    el.innerHTML = ents.map((e) => {
      const t = U.tierOf(e.peak_score);
      const pct = Math.round((e.peak_score || 0) * 100);
      const varname = t.key === "crit" ? "t-crit" : t.key === "high" ? "t-high" : t.key === "med" ? "t-med" : "t-low";
      const extra = opts.momentum
        ? `<span class="cvsub num">mom ${e.momentum || 0}</span>`
        : (e.market_share_pct == null ? `<span class="badge badge--infer">sem IF.data</span>` : `<span class="cvsub num">${e.market_share_pct}%</span>`);
      return `<div class="covrow" style="grid-template-columns:160px 1fr 96px">
        <div class="cvname">${esc(e.label)} ${U.tierBadge(e.peak_score)}</div>
        <div class="cvspark"><div style="height:8px;border-radius:999px;background:var(--surface-3);overflow:hidden">
          <span style="display:block;height:100%;width:${pct}%;background:var(--${varname})"></span></div></div>
        <div class="cvflag">${extra}</div>
      </div>`;
    }).join("");
  }

  /* ======================================================================
     PANEL — Mapa de posição competitiva (XY quadrant): AMEAÇA (pico, eixo Y)
     × SINAIS DE EXPANSÃO (momentum = contagem ponderada de movimentos, eixo X).
     The hero of a per-industry tab: one dot per scoped entity, tier-colored,
     placed on two axes we already compute honestly — peak threat (0..1) and the
     weighted expansion COUNT (never a market-size estimate). Four quadrants read
     the roster at a glance: Ofensivos (alta ameaça + expansão), Consolidados
     (ameaça sem movimento), Desafiantes (expansão sem ameaça ainda), Latentes.
     Degrades honestly: <1 entity -> empty state; a single dot still places.
     Clicking a dot drills to that entity's most recent cited card.
     ====================================================================== */
  // Data-sufficiency gate for the 2-D position map. A scatter is only legible when
  // BOTH axes disperse — enough plotted competitors, at least two showing expansion
  // (else the X axis collapses to a vertical strip at 0), and a threat SPAN (else Y
  // collapses to a horizontal line). This is the regression-validity precondition
  // (each marginal variance must be > 0) — NOT a correlation/R² test, which would
  // wrongly reject a good quadrant whose points spread into all four corners. When
  // it fails (typically thin early-corpus data), the hero is withdrawn rather than
  // shown as a misleading 1-D strip; it auto-returns as the data fills in.
  const QUAD_MIN_N = 3, QUAD_MIN_EXPANDERS = 2, QUAD_MIN_THREAT_RANGE = 0.12;
  function quadStats(pts) {
    const n = pts.length;
    const moms = pts.map((p) => p.mom), thrs = pts.map((p) => p.thr);
    const std = (a) => { if (!a.length) return 0;
      const m = a.reduce((s, x) => s + x, 0) / a.length;
      return Math.sqrt(a.reduce((s, x) => s + (x - m) * (x - m), 0) / a.length); };
    return {
      n, expanders: moms.filter((m) => m > 0).length,
      threatRange: n ? Math.max(...thrs) - Math.min(...thrs) : 0,
      momStd: std(moms), threatStd: std(thrs),
    };
  }
  function quadrantViable(pts) {
    const s = quadStats(pts);
    if (s.n < QUAD_MIN_N) return { ok: false, reason: "poucos concorrentes com sinal", stats: s };
    if (s.expanders < QUAD_MIN_EXPANDERS)
      return { ok: false, reason: "sem variação de expansão (eixo X colapsa)", stats: s };
    if (s.threatRange < QUAD_MIN_THREAT_RANGE)
      return { ok: false, reason: "sem dispersão de ameaça (eixo Y colapsa)", stats: s };
    return { ok: true, stats: s };
  }

  function renderQuadrant(el, D, opts) {
    opts = opts || {};
    let ents = (D.entities || []).slice()
      .map((e) => ({ e, mom: Number(e.momentum) || 0, thr: Number(e.peak_score) || 0,
        total: Number(e.total) || 0 }))
      // rank by relevance so a crowded roster keeps the signal-bearing dots.
      .sort((a, b) => (b.thr - a.thr) || (b.mom - a.mom))
      .slice(0, opts.limit || 16);
    // Withdraw the hero when the scatter would be degenerate. The entities still
    // appear in every panel below; only the position MAP is suppressed. Hiding the
    // whole band (not a stub) keeps the layout clean; it un-hides when data returns.
    const band = el.closest ? el.closest(".band") : null;
    if (ents.length && !quadrantViable(ents).ok) {
      if (band) { band.style.display = "none"; band.dataset.quadHidden = "1"; }
      el.innerHTML = "";
      return;
    }
    if (band && band.dataset.quadHidden) { band.style.display = ""; delete band.dataset.quadHidden; }
    if (!ents.length) {
      el.innerHTML = U.empty("Sem mapa de posição",
        "Nenhuma entidade escopada com sinal neste setor na janela.", "○");
      return;
    }
    const W = 820, H = 460, ML = 52, MR = 20, MT = 26, MB = 40;
    const pW = W - ML - MR, pH = H - MT - MB;
    const maxMom = Math.max(3, ...ents.map((p) => p.mom));
    const maxTot = Math.max(1, ...ents.map((p) => p.total));
    // split lines: threat at the MÉDIO/ALTO seam (0.5); expansion at the roster median.
    const moms = ents.map((p) => p.mom).sort((a, b) => a - b);
    const median = moms.length % 2 ? moms[(moms.length - 1) / 2]
      : (moms[moms.length / 2 - 1] + moms[moms.length / 2]) / 2;
    const xSplitV = Math.max(1, median);
    const ySplitV = 0.5;
    const X = (m) => ML + (m / maxMom) * pW;
    const Y = (t) => MT + (1 - t) * pH;
    const xS = X(xSplitV), yS = Y(ySplitV);
    const quadTxt = (x, y, anchor, txt) =>
      `<text x="${x}" y="${y}" text-anchor="${anchor}" fill="var(--muted)"
        font-size="11" font-weight="700" letter-spacing=".4" opacity=".72">${esc(txt)}</text>`;
    // axis ticks: threat 0/.25/.5/.75/1, expansion 0..maxMom in ~4 steps.
    let grid = "";
    [0, 0.25, 0.5, 0.75, 1].forEach((t) => {
      const y = Y(t);
      grid += `<line x1="${ML}" y1="${y.toFixed(1)}" x2="${ML + pW}" y2="${y.toFixed(1)}"
        stroke="var(--border)" stroke-width="1" opacity=".55"/>
        <text x="${ML - 8}" y="${(y + 3).toFixed(1)}" text-anchor="end" fill="var(--muted)"
          font-size="10">${t.toFixed(2)}</text>`;
    });
    const xTicks = Math.min(maxMom, 6);
    for (let i = 0; i <= xTicks; i++) {
      const v = Math.round((maxMom / xTicks) * i);
      const x = X(v);
      grid += `<text x="${x.toFixed(1)}" y="${MT + pH + 15}" text-anchor="middle"
        fill="var(--muted)" font-size="10">${v}</text>`;
    }
    // dots + labels; label anchors flip near the right edge to avoid clipping.
    // #232: labels used to sit beside every dot regardless of neighbours (15 overlapping pairs on
    // /v2/app). Greedy placement in relevance order (ents is pre-sorted): try a few vertical
    // offsets on the preferred side, then the other side; if none is free, omit the label (the
    // dot keeps its <title> tooltip); an offset label gets a thin leader to its dot. Finite candidate list — no open-ended loop (cf. #206).
    const boxOf = (lx, ly, anc, w) => ({ x0: anc === "end" ? lx - w - 2 : lx - 2,
      x1: anc === "end" ? lx + 2 : lx + w + 2, y0: ly - 11, y1: ly + 4 });
    // occupied space starts with the four quadrant corner labels (11px bold, letter-spaced)
    // and every dot, so a label never sits on a corner caption or another entity's marker.
    const placed = [["OFENSIVOS", ML + pW - 6, MT + 14, "end"], ["CONSOLIDADOS", ML + 6, MT + 14, "start"],
      ["DESAFIANTES", ML + pW - 6, MT + pH - 8, "end"], ["LATENTES", ML + 6, MT + pH - 8, "start"]]
      .map(([t, x, y, a]) => boxOf(x, y, a, t.length * 8.2));
    ents.forEach((p) => {
      const cx = X(p.mom), cy = Y(p.thr), r = 5 + Math.sqrt(p.total / maxTot) * 7;
      placed.push({ x0: cx - r, x1: cx + r, y0: cy - r, y1: cy + r });
    });
    const hits = (b) => placed.some((q) => b.x0 < q.x1 && q.x0 < b.x1 && b.y0 < q.y1 && q.y0 < b.y1);
    const inPlot = (b) => b.x0 >= ML && b.x1 <= ML + pW && b.y0 >= MT && b.y1 <= MT + pH;
    const labelPos = ents.map((p) => {
      const cx = X(p.mom), cy = Y(p.thr);
      const r = 5 + Math.sqrt(p.total / maxTot) * 7;
      const w = String(p.e.label || "").length * 7.2;  // 11px/600 ≈ 7px per glyph, rounded up
      const pref = cx > ML + pW * 0.8 ? "end" : "start";
      for (const anc of [pref, pref === "end" ? "start" : "end"]) {
        const lx = anc === "end" ? cx - r - 5 : cx + r + 5;
        for (const dy of [0, -13, 13, -26, 26, -39, 39]) {
          const ly = cy + 3.5 + dy, b = boxOf(lx, ly, anc, w);
          if (inPlot(b) && !hits(b)) { placed.push(b); return { lx, ly, anc, dy }; }
        }
      }
      return null;
    });
    const dots = ents.map((p, i) => {
      const t = U.tierOf(p.thr);
      const cx = X(p.mom), cy = Y(p.thr);
      const r = 5 + Math.sqrt(p.total / maxTot) * 7;
      const lp = labelPos[i];
      return `<g class="quad-pt" data-ent="${esc(p.e.entity)}" role="button" tabindex="0"
          aria-label="${esc(p.e.label)}: ameaça ${p.thr.toFixed(2)}, expansão ${p.mom}">
        <title>${esc(p.e.label)} — ameaça ${p.thr.toFixed(2)} · expansão ${p.mom} · ${p.total} sinais</title>
        <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${r.toFixed(1)}"
          fill="var(--t-${t.key}-fill)" stroke="var(--t-${t.key})" stroke-width="1.75"/>
        ${lp && lp.dy ? `<line x1="${(cx + (lp.anc === "end" ? -r : r) * 0.7).toFixed(1)}"
          y1="${(cy + Math.sign(lp.dy) * r * 0.7).toFixed(1)}" x2="${(lp.lx + (lp.anc === "end" ? 1 : -1)).toFixed(1)}"
          y2="${(lp.ly - 4).toFixed(1)}" stroke="var(--muted)" stroke-width="1" opacity=".6"/>` : ""}
        ${lp ? `<text x="${lp.lx.toFixed(1)}" y="${lp.ly.toFixed(1)}" text-anchor="${lp.anc}"
          fill="var(--ink-2)" font-size="11" font-weight="600">${esc(p.e.label)}</text>` : ""}
      </g>`;
    }).join("");
    el.innerHTML = `<div class="chartcanvas quadwrap">
      <svg viewBox="0 0 ${W} ${H}" role="img" width="100%"
        aria-label="Mapa de posição: ameaça (pico) por sinais de expansão (momentum)">
        <rect x="${ML}" y="${MT}" width="${pW}" height="${pH}" fill="none" stroke="var(--border-2)" stroke-width="1"/>
        ${grid}
        <line x1="${xS.toFixed(1)}" y1="${MT}" x2="${xS.toFixed(1)}" y2="${MT + pH}"
          stroke="var(--border-2)" stroke-width="1.25" stroke-dasharray="4 4"/>
        <line x1="${ML}" y1="${yS.toFixed(1)}" x2="${ML + pW}" y2="${yS.toFixed(1)}"
          stroke="var(--border-2)" stroke-width="1.25" stroke-dasharray="4 4"/>
        ${quadTxt(ML + pW - 6, MT + 14, "end", "OFENSIVOS")}
        ${quadTxt(ML + 6, MT + 14, "start", "CONSOLIDADOS")}
        ${quadTxt(ML + pW - 6, MT + pH - 8, "end", "DESAFIANTES")}
        ${quadTxt(ML + 6, MT + pH - 8, "start", "LATENTES")}
        <text x="${ML + pW / 2}" y="${H - 4}" text-anchor="middle" fill="var(--ink-2)"
          font-size="11" font-weight="700">SINAIS DE EXPANSÃO  (momentum — contagem ponderada) →</text>
        <text x="14" y="${MT + pH / 2}" text-anchor="middle" fill="var(--ink-2)" font-size="11"
          font-weight="700" transform="rotate(-90 14 ${MT + pH / 2})">AMEAÇA (pico) →</text>
        ${dots}
      </svg></div>
      <div class="legend">
        <span class="sw"><span class="dot" style="background:var(--t-crit)"></span>ameaça = pico no tempo (0–1)</span>
        <span class="sw"><span class="dot" style="background:var(--cat-teal)"></span>expansão = contagem ponderada de movimentos</span>
        <span class="sw">tamanho do ponto = total de sinais · clique para a fonte</span>
      </div>`;
    el.querySelectorAll(".quad-pt[data-ent]").forEach((g) => {
      const ent = g.dataset.ent;
      const go = () => {
        const c = feed(D).filter((x) => x.entity === ent).sort(byDateThreat)[0];
        if (c) openCard(c);
      };
      g.addEventListener("click", go);
      g.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } });
    });
  }

  /* ---- as-of stamp ----------------------------------------------------- */
  function setAsOf(D) {
    const el = document.getElementById("asof"); if (!el) return;
    const parts = [];
    if (D.as_of) parts.push(`dados de ${U.fmtDate(D.as_of)}`);
    if (D.feed) parts.push(`${D.feed.length} narrativas`);
    if (D.dates) parts.push(`janela de ${D.dates.length} dias`);
    if (D.scoped_modules) parts.push(`escopo: ${D.scoped_modules.join(", ")}`);
    if (D.tier === "entry") parts.push("tier entrada");
    el.textContent = parts.join(" · ");
  }

  /* ---- ADR 016/024 Entry plan on /exec -----------------------------------------
     An Entry tenant (paid Entry or its trial) is served the Entry slice by /api/feed: its one
     sector, shallow public-filing cards only, no officer dashboards. /exec is where Entry
     lands (pricing CTA, post-registration re-auth — the Cognito callback, and the one page
     outside the shared basic-auth), so it renders this Entry board instead of the officer
     suite, with the officer views stated as "Disponível no SaaS" + an assinar CTA. */
  function isEntryTier(D) { return !!D && D.tier === "entry"; }
  function mountEntryBoard(D) {
    const $ = (id) => document.getElementById(id);
    ["askPanel", "recsBand", "officerTabs", "viewTabs"].forEach((id) => { const el = $(id); if (el) el.hidden = true; });
    const sel = $("sectorSel");
    if (sel && sel.parentElement) sel.parentElement.hidden = true;
    const mods = D.scoped_modules || [];
    const sector = mods.map(indLabel).join(", ") || "—";
    if ($("pgTitle")) $("pgTitle").textContent = "Plano Entry — " + sector;
    if ($("pgLede")) $("pgLede").textContent = "Fatos públicos do seu setor — registros, normativos, "
      + "ofertas — cada um com a fonte clicável. Os painéis executivos fazem parte do plano SaaS.";
    const board = $("board");
    if (!board) return;
    const cards = feed(D).slice().sort(byDateThreat);
    const ctas = APP ? (mods.some((m) => bandOf(m)) ? `<span class="hd-note">${PLAN_NOTE}</span>` : "")
      : mods.filter((m) => bandOf(m)).map((m) =>
      `<a class="btn btn--primary" data-upg="${esc(m)}" href="${esc(upgradeHref(bandOf(m), m, D.upgrade))}">Assinar SaaS · ${esc(indLabel(m))}</a>`).join(" ");
    board.innerHTML = `<div class="tiles" id="entryKpis" style="margin-bottom:var(--s4)"></div>
      <section class="band"><div class="band-hd"><span class="overline">Sinais do setor · ${esc(sector)}</span>
        <span class="rule"></span><span class="badge badge--ghost">Entry</span></div>
        <div class="panel"><div class="panel__hd"><h2>Fatos públicos recentes</h2><span class="count">${cards.length}</span></div>
          <div class="panel__bd panel__bd--flush panel__bd--scroll" id="entryCards"></div></div></section>
      <section class="band" id="entrySaas"><div class="band-hd"><span class="overline">Painéis executivos</span>
        <span class="rule"></span><span class="badge badge--ghost">SaaS</span></div>
        <div class="panel"><div class="panel__bd"><div class="empty"><div class="em-ico" aria-hidden="true">${(U.EMPTY_ICONS || {})["◐"] || "◐"}</div>
          <div class="em-t">Disponível no SaaS</div>
          <div class="em-d">Painéis por diretoria (Estratégia, Risco, Compliance, Produto, Regulatório), estresse e recuperação judicial, movimentos
            de capital, reputação, demonstrações financeiras, frameworks por entidade e Pergunte à Onça fazem
            parte do plano SaaS, licenciado por setor.</div>
          <div style="margin-top:var(--s3)">${ctas}</div>
          <div class="em-d" style="margin-top:var(--s2)">${APP ? "" : `<a href="/pricing.html">Ver planos</a> · `}
            <a href="/docs/">Guia do plano Entry</a></div></div></div></div></section>`;
    const k = D.kpis || {};
    renderKpis($("entryKpis"), [["Sinais hoje", k.narratives_latest], ["Alertas hoje", k.alerts_latest],
      ["Entidades", k.entities_tracked], ["Fontes distintas", k.sources]]);
    setData(D);
    renderCards($("entryCards"), cards, { t: "Sem sinais na janela",
      d: "Nenhum fato público do seu setor na janela atual." });
  }

  /* ---- fixed segment pages (/fintech, /seguros, /adquirencia, /wealth) ----------
     Each page frames ONE industry. Unlicensed ⇒ say so, point to the tenant's own sectors, and
     offer that segment's subscription — never another sector's data under this framing. */
  function segmentGateHTML(D, acc) {
    const home = isEntryTier(D) ? "/exec" : "/app";
    const band = bandOf(acc.slug);
    const mine = (acc.licensed || []).map((s) =>
      `<a href="${home}#${esc(encodeURIComponent(s))}">${esc(indLabel(s))}</a>`).join(", ");
    return `<div class="empty"><div class="em-ico" aria-hidden="true">⦸</div>
      <div class="em-t">${esc(indLabel(acc.slug))} não está na sua licença</div>
      <div class="em-d">Esta página mostra apenas ${esc(indLabel(acc.slug))}; dados de outros setores não
        aparecem sob este enquadramento.${mine ? " Seus setores: " + mine + "." : ""}</div>
      <div style="margin-top:var(--s3)"><a class="btn" href="${home}">Abrir meus setores</a>
        ${band && !APP ? `<a class="btn btn--primary" data-upg="${esc(acc.slug)}" href="${esc(upgradeHref(band, acc.slug, D.upgrade))}">Assinar ${esc(indLabel(acc.slug))}</a>` : ""}</div>
      ${band && APP ? `<div class="em-d" style="margin-top:var(--s2)">${PLAN_NOTE}</div>` : ""}</div>`;
  }
  function mountSegmentGate(D, acc) {
    const main = document.querySelector("main") || document.body;
    const prev = document.getElementById("segmentGate"); if (prev) prev.remove();
    main.querySelectorAll("section.band, #kpis").forEach((el) => { el.style.display = "none"; });
    const box = document.createElement("div");
    box.className = "panel"; box.id = "segmentGate";
    box.innerHTML = `<div class="panel__bd">${segmentGateHTML(D, acc)}</div>`;
    const head = main.querySelector(".pagehead");
    if (head && head.nextSibling) main.insertBefore(box, head.nextSibling); else main.appendChild(box);
  }

  /* ======================================================================
     SHARED BOOT — a SaaS context screen. Handles theme, drawer, the Cognito
     redirect callback, the auth box, the scoped-feed load, and honest gating
     (login / no-access / error) BEFORE any panel renders. The screen supplies
     only { ctxLabel, render(D) } — its lead order lives in its own render().
     ====================================================================== */
  async function bootSaaS(cfg) {
    U.initTheme();
    wireDrawer();
    await handleAuthCallback();
    const themeBtn = document.getElementById("themeBtn");
    if (themeBtn) themeBtn.addEventListener("click", () => { U.toggleTheme(); if (global.DATA) cfg.render(global.DATA); });
    const leadEls = () => Array.from(document.querySelectorAll(".panel--lead .panel__bd"));
    // Every still-empty panel shows the loading Ç until the feed lands; whatever the render (or a
    // gate) didn't fill is cleared afterwards, so no panel is left "loading" forever.
    const LOADING_SLOTS = ".panel__bd, #kpis";
    async function load() {
      document.querySelectorAll(LOADING_SLOTS).forEach((el) => { if (!el.children.length) el.innerHTML = U.loading(); });
      try { await loadInto(); }
      finally { document.querySelectorAll(".panel__bd > .loading:only-child, #kpis > .loading:only-child").forEach((n) => n.remove()); }
    }
    async function loadInto() {
      await ensureSession();
      renderAuthBox("authBox");
      const first = leadEls()[0] || document.querySelector(".panel__bd");
      if (first) first.innerHTML = U.loading("Carregando seu painel…");
      const res = await loadScopedFeed({});
      if (res.needAuth) { if (first) mountGate(first, "needAuth", cfg.ctxLabel); return; }
      if (res.noAccess) { if (first) mountGate(first, "noAccess", cfg.ctxLabel, res); return; }
      if (res.error) { if (first) mountGate(first, res.error, cfg.ctxLabel); return; }
      let D = res.data;
      // cfg.segment: a fixed segment page — slice to that industry within the entitlement
      // (industries.js), or gate it when the tenant doesn't license it.
      const Ind = global.OncaIndustries;
      if (cfg.segment) {
        if (!Ind) { if (first) mountGate(first, "segmento indisponível", cfg.ctxLabel); return; }  // fail closed
        const acc = Ind.segmentAccess(D, cfg.segment);
        if (!acc.ok) { mountSegmentGate(D, acc); return; }
        D = Ind.sliceToIndustry(D, acc.slug);
      }
      global.DATA = D; setData(global.DATA); setAsOf(global.DATA);
      cfg.render(global.DATA);
    }
    // Re-render on login/logout without a full reload where possible.
    global.__oncaReload = load;
    await load();
  }

  global.OncaCtx = {
    // auth
    login, openSignIn, logout, isLoggedIn, getIdToken, renderAuthBox, handleAuthCallback, takeSignInMethod,
    ensureSession, clearUserData, decodeJwt, readCachedFeed: readUserFeed,
    bootSaaS,
    // feed
    loadScopedFeed, mountGate, setData, indLabel, upgradeHref, billingBannerHTML, bandOf, SAAS_BANDS, comboOf, combosOf,
    isEntryTier, mountEntryBoard, segmentGateHTML, ENTRY_INDUSTRIES, inApp, appBridge, PLAN_NOTE, shareViaShell, askShell, appLockMax,
    // drawer
    wireDrawer, openCard, closeDrawer,
    // panels
    renderKpis, renderComparar, renderRegulatorio, renderCalendar, changePanel,
    renderEntrants, renderEntrantsFunnel, renderRisco, renderPix,
    renderFundos, renderSWOT, renderMapa, renderQuadrant, quadrantViable, quadStats,
    // selectors / util
    feed, hasLens, hasTopic, setAsOf, labelOf,
  };
})(window);
