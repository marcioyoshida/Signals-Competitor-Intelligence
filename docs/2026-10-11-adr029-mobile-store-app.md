# ADR 029 — Onça in the App Store and Google Play: an Expo shell around the PWA, Sign in with Apple, and store compliance

- Status: **Partly built (2026-11-01, #257/#258 closed)** — the M2/M3 engineering is in code. What remains is
  mostly owner actions, device testing and the gated store release.
  - **Built and closed:** #248 Sign in with Apple (`49f2f84`, `cd761b7`), #249 invite codes
    (`ebb5e50`), #251 account deletion (`9478a36`), #252 privacy inventory (`1377f56`),
    #254/#255 spike and shell (`297fe27`, `d65bf8d`; app in `mobile/apps/onca`), #259 app QA
    (Maestro CI on the Android emulator plus WebKit app-mode Layer 1).
    - #257 app lock and privacy cover (`ec9dc69`), closed 2026-11-01 after `5e902b6`:
      - a tenant ceiling, `app_lock_minutes`;
      - sign-out when the device lock is removed;
      - Android 13+ app-switcher privacy through a config plugin.
    - #258 app mode (`e67e995`), closed 2026-11-01 after `5e902b6` and `cc345ee`:
      `/v2/app-guard.js` removes purchase links on every page the app can reach.
    - Both were verified live and on mobile QA run 41320611994. Their real-device rows stay
      in #200.
  - **Built in code, issue still open:**
    - #256 native push (`ec9dc69`, `src/dashboard/push.py`). Android delivery waits on the
      owner's Firebase project and FCM key; `google-services.json` is not in the app yet.
      It also needs the device pass (#200).
  - **Universal links (#289):** the iOS card-only AASA and the `/c/<id>` share path are live
    (`4aa7fde`, `1eb822c`). Android `assetlinks.json` waits on Play App Signing (#253). This
    replaces the "not built yet" note in *Spike result* row 5.
  - **Left, owner or external:**
    - #253 organization enrolment. The D-U-N-S for Smart Signals LLC was requested on
      2026-11-01 through D&B's free route, which allows up to 30 business days. Wyoming approved
      the name amendment, so the rename no longer blocks it. When the number arrives, the Apple
      team converts to an organization and one Google Play organization account is opened for the
      company. The number belongs to the company, so every fork's app publishes through those two
      accounts.
    - #250 registering `onssa.org` in Apple's Private Email Relay. The SES side (custom MAIL
      FROM, SPF/DKIM) was done on 2026-10-20.
    - #200 real-device rows: Google/Apple sign-in, share, push, lock, all iPhone rows.
    - #260 store release (gated).
    - The EAS free-plan iOS build quota reset on 2026-11-01, so new iOS builds are no longer
      held by it.
  - **Left, engineering:** `assetlinks.json` once #253 provides the signing certificate.

  Prior status: **Proposed** — 2026-10-11. Spike #254: **go** for the WebView (2026-10-20, see *Spike result*). Owner-requested: *"Fill the ADR for mobile, raise the stories
  for it. Apple auth and so."*
- **Amended 2026-12-24 by [ADR 033](2026-12-24-adr033-two-paths-one-product.md):** in decision 7, the
  demand gate for public store release is now evidence that invited people return weekly (#422), or a
  customer's written requirement. The Apple organization account (#253) is still required.
- Builds on epic **#172** (Onça on the phone, PWA-first): M0 + M1 shipped (#161–#170), and the
  real-device pass is #200. The store app was a single gated story, **#171**.
- Revisits **#171's Capacitor choice**. Precedent is fleet **ADR 0023** (Bluefin,
  `Signals-Creator-Radar/docs/adr/0023-react-native-mobile-apps.md`), which said "React Native for
  Bluefin/Tyto; **Capacitor wrap or nothing** for the BR analyst forks".
- Does **not** propose a native rewrite. The UI stays the `/exec` PWA. What changes is the *wrapper
  technology* and the work the stores require around it.

## Context

### What already exists (verified 2026-10-11)

| Piece | Where | State |
| --- | --- | --- |
| Officer suite on the phone | `/exec` (v3), Hoje view, drawer, offline feed, content-free web push | **Live.** Phone QA gate 73/73 in WebKit. 44px touch targets (#245). |
| Session | Cognito Hosted UI + PKCE. Refresh token held only in the `onca_rt` HttpOnly cookie (`/api/session`, `session_api.py`). | Live. Callback/logout URLs registered: `/` and `/exec` only (#242 routes other screens through `/exec`). |
| Federated login | Google IdP on the pool. An operator maps a corporate email to a tenant (`tenant_config.map_federated_email`); an unmapped Google login may self-register an **Entry** tenant (`/api/register`). | Live. |
| Push | VAPID web push, payload-free (`webpush.py`), `OncaPushNotifier` hourly 10–23 UTC. | Live. **No APNs/FCM.** |
| Account deletion | Privacy page says "write to contato@onssa.org; deleted within 30 days". | **Manual only.** |
| Fleet mobile stack | `Signals-Creator-Radar/mobile`: `@signals/mobile-shell` (ForkConfig, system-browser PKCE with `<scheme>://auth` and `identity_provider`, API client, device registration, purchase-route contract, view states) + the Expo app `apps/bluefin`. | Live for Bluefin: Expo SDK 57, EAS builds, iOS push works, TestFlight build 21. The shell was designed for a second fork (SCR #97) and is boundary-tested against Bluefin nouns. |
| Apple developer account | Team `AWSP6DBQ68`. | **Individual** ("Pessoa física"). Sign in with Apple is live for Bluefin (Services ID `com.bluefin-app.signin`). Conversion to an organization waits on the entity rename (Signals, LLC → Smart Signals LLC) and a D-U-N-S number. |

### Why #171's Capacitor plan doesn't survive contact with this environment

1. **iOS can't be built here.** This is WSL on Windows with no Mac. ADR 0023's decisive finding was
   that Expo **EAS Build** solves this (hosted macOS, free tier 15 iOS + 15 Android builds a month).
   Capacitor has no first-party equivalent. The options are Ionic Appflow (paid), Codemagic, or GitHub
   macOS runners (10× minute multiplier on a private repo). Each is a second build pipeline the fleet
   doesn't have.
2. **The fleet already paid for the hard parts once.** That covers push registration, PKCE in the
   system browser, device registration, crash reporting, the purchase-route contract and the
   TestFlight/EAS release runbooks (`Signals-Creator-Radar/docs/runbooks/`). A Capacitor app re-does
   all of it in a different stack.
3. **"Wrap" was the point, not "Capacitor".** ADR 0023 ruled out a native UI for the analyst forks.
   It didn't rule out a native *shell*. An Expo app whose main screen is a `WebView` of `/exec` is
   still a wrap: one UI codebase, the PWA.

### What the stores will ask for, and Onça doesn't have yet

| Requirement | Rule | Onça today |
| --- | --- | --- |
| Offer Sign in with Apple when Google sign-in is offered | App Store Review Guideline **4.8** | Google only |
| Let users start account deletion **inside the app** (and, for Play, from a web URL) | Guideline **5.1.1(v)**; Play User Data policy | Email request only |
| More than a repackaged website | Guideline **4.2** (minimum functionality) | Push, offline and share exist on the web; nothing native |
| No purchase buttons or links outside IAP (US/BR link-out rules aside) | Guideline **3.1.1 / 3.1.3** | `/exec` shows "Assinar" / upgrade CTAs to the Stripe storefront |
| A working demo account for App Review | App Review notes | QA personas are internal and excluded from usage metrics; not suitable as a reviewer login |
| Privacy nutrition labels; Play Data safety form | App Store Connect / Play Console | Privacy policy exists; no store-format inventory |
| Seller of record | App Store / Play listing | The Apple team is individual, so the listing would show a person, not the company |

### Two traps specific to Onça's identity model

- **Hide My Email breaks operator mapping.** Apple may give Onça
  `xyz@privaterelay.appleid.com` instead of the user's corporate address. `map_federated_email` maps
  a *corporate* email to a tenant, so an invited officer who hides their email doesn't match. Today
  they would land on the Entry **self-registration** form and could create a separate, tiny tenant
  instead of joining their organization. That is a silent mis-provisioning, not just a login error.
- **Relay addresses only receive mail from registered senders.** The weekly brief and alert emails
  go out through SES. Mail to `@privaterelay.appleid.com` is dropped unless the sending domain is
  registered with Apple's Private Email Relay Service and passes SPF/DKIM. Bluefin hit and solved
  this (custom MAIL FROM, SCR #124).

### WebView-specific risks (to settle in a spike, not assume)

- **Embedded-browser OAuth is blocked by Google** (`disallowed_useragent`), and Apple discourages it.
  Sign-in must run in the system browser (ASWebAuthenticationSession / Custom Tabs). The shell already
  does this. The result then has to be handed to the WebView.
- **Service workers in WKWebView** need App-Bound Domains (`WKAppBoundDomains`, iOS 14+). Without
  them `/exec-sw.js` doesn't run, and offline (#162) silently degrades in the app.
- **Cookies.** The `onca_rt` refresh cookie must live in the WebView's cookie store, because that is
  where `/api/session/refresh` runs.

## Decision

1. **Store app = the fleet Expo shell hosting `/exec` in a WebView.** It is a new
   `ForkConfig("onca")` on `@signals/mobile-shell` plus a thin `apps/onca` Expo app. There is no
   native screen beyond the shell's own states (sign-in, offline, error, update). This **supersedes
   #171's Capacitor choice**. If the spike (story 7) finds a blocker the WebView can't clear, the
   fallback is Capacitor plus a hosted macOS builder, decided in that spike and recorded here.
2. **Sign in with Apple ships on the web first, through Cognito.** Add a `SignInWithApple` identity
   provider on the existing pool, with its own Onça App ID, Services ID and key under team
   `AWSP6DBQ68`. Don't group it under Bluefin's App ID, because grouped apps share the user identifier
   and the consent branding. The Hosted UI gets "Continuar com a Apple". The app uses the same IdP
   through the shell's `identity_provider=SignInWithApple`, which satisfies 4.8. It is useful on the
   web regardless of the store.
3. **Federated identity never auto-provisions an invited user.** A sign-in whose email is an Apple
   relay address must not create a new Entry tenant silently. The no-access gate says what happened,
   and the user either (a) signs in with the email their organization registered, or (b) enters an
   **invite code** that an operator issues per user, which links the federated identity to the tenant.
   Self-registration stays available for genuine individual Entry sign-ups, and the gate states
   explicitly that it creates a new account.
4. **Account deletion becomes self-service everywhere.** A "Excluir minha conta" action (in `/exec`'s
   account menu, therefore also in the app) goes through `/api/me/act`. It deletes the Cognito user,
   revokes sessions, and deletes that user's push subscriptions, decisions and engagement within the
   privacy policy's 30 days. Organization data stays with the contract. A public web page gives Play
   its deletion URL. The privacy page is updated to match.
5. **The app is a reader for paid features.** Inside the app, every purchase and upgrade CTA is
   hidden, and the app shows no link to the storefront. A user manages their plan on the web. The
   shell's purchase-route contract is the switch. IAP and the US link-out entitlement are out of scope
   until a customer buys in-app (revisit with the 3.1.3 / link-out economics in ADR 0023).
6. **Native value is deliberate, for 4.2 and for InfoSec buyers.** The app adds:
   - APNs/FCM push under the **same content-free policy** as web push: "Novo alerta no seu painel
     Onça" + a count, never a finding;
   - an optional biometric app lock and a privacy screen in the app switcher;
   - native share sheet for #170 card links;
   - universal links for `onssa.org/exec`.
7. **Gates.**
   - Everything up to an **internal TestFlight / Play internal-testing build** is **ungated**. It
     de-risks the shell and most of it improves the web product anyway.
   - **Public store release** keeps #171's demand gate: at least 1 paying or signed customer requires
     store/MDM distribution in writing, OR at least 30% of officer sessions on phones for 4 consecutive
     weeks (QA/operator excluded, per the 2026-09-29 fix) plus at least 1 app request.
   - Public release also requires the Apple team to be an **organization** (Smart Signals LLC,
     D-U-N-S), so the seller of record is the company.

## Spike result (#254) and where the shell lives (#255) — 2026-10-20

**Verdict: go for the WebView.** No blocker the WebView can't clear was found, so the Capacitor
fallback is not needed. The device checks still open are acceptance checks, and #200 tracks them.
None of them has an answer that only Capacitor could give.

| #254 question | Result |
|---|---|
| 1. Auth handoff | **Option (a), built.** `/exec` posts the Hosted UI URL to the shell. The shell opens it in the system browser (ASWebAuthenticationSession / Custom Tabs) and returns on `onca://auth`. It then loads `/exec?code=…` in the same WebView, where the PKCE verifier is still in `sessionStorage`. `/exec`'s own exchange puts `onca_rt` in the WebView's cookie jar. Since #277, password sign-in is Onça's own form inside `/exec` (`POST /api/session/password`, same cookie), so only Google and Apple take the round trip. Device evidence: iOS TestFlight builds 3 and 4 opened the sheet and returned to the app. The failure seen on 2026-10-12 (`user.email: Attribute cannot be updated`) was Cognito, not the WebView (#262), and the V2 pool cutover fixed it on 2026-10-13. Still to observe on a device (#200, #262): a full Google/Apple sign-in and a silent refresh after 1 h. |
| 2. Google blocks embedded OAuth | **Holds by construction.** The WebView never loads a host other than `onssa.org`/`www.onssa.org`; any other navigation goes to the system browser (`App.tsx`, `onShouldStartLoadWithRequest`). Google and Apple run only in the system auth session. |
| 3. Service worker and offline | iOS sets `WKAppBoundDomains = [onssa.org, www.onssa.org]` so `/exec-sw.js` can register. Layer 1 (`scripts/e2e_app.sh`, app mode in WebKit) covers the offline last-feed view; Maestro `login.yaml` covers the Android offline relaunch in CI. Still to observe on a device (#200): the service worker in WKWebView. |
| 4. Session isolation | `/exec`'s sign-out (`context.js` `logout()`) removes this device's push subscription and revokes the refresh token server-side (`/api/session/logout`). It then clears the session token, the chat transcript, per-user `localStorage`, the offline feed cache and the per-user IndexedDB. Finally it hands the Hosted UI logout to the shell, which runs it in an ephemeral system session and reloads `/exec`. Layer 1 and Maestro check sign-out. Still to observe on a device (#200): a second user on the same phone sees nothing. |
| 5. External links | **Built.** `http(s)`/`mailto`/`tel` links that leave `onssa.org` open in the system browser, and purchase URLs are blocked there too (#258). **Universal links are not built yet**: no `apple-app-site-association`, `assetlinks.json` or associated-domains entitlement. A follow-up issue tracks them. |

**The spike code was not thrown away. It became the app** (`mobile/apps/onca`, Expo SDK 57), and
#256–#259 were built on it. As the exit required, nothing was merged into the fleet shell.

**Where the shell lives (#255): Onça owns its own thin shell, and there is no `ForkConfig` on
`@signals/mobile-shell`.**
- **What the shell is:** `App.tsx` plus `bridge.ts`, roughly the size of the `ForkConfig` it
  replaces. It holds the WebView, the system-browser auth handoff, native push registration, the
  app lock, the link and purchase-route rules, and the sign-in beacon.
- **Why not reuse the fleet shell:**
  - The fleet shell's API client, view states and device-registration flow serve Bluefin's native
    screens. A WebView of `/exec` needs none of them.
  - The fleet shell lives in a fork repo (tickets only), so every change Onça needed would have been
    a cross-repo ticket.
- **What Onça doesn't need in the app:** the Cognito domain and client ID. `/exec` builds the Hosted
  UI URL, and the shell accepts only `auth.onssa.org` (and the legacy prefix domain) as an auth target.
- **What the app does hold:** the `onca` scheme and the API base `https://onssa.org`, both in
  `bridge.ts`.
- **Option 1 stays open:** if SCR #113 extracts the shell later, Onça can adopt it then.

## Consequences

- **Fleet coupling.** Onça's app depends on `@signals/mobile-shell`, which lives in the **Bluefin**
  repo. Under the tickets-only rule for fork repos, shell changes Onça needs are filed as
  `Signals-Creator-Radar` tickets, not committed from this repo. Two remedies: the planned extraction
  of the shell to its own repo (SCR #113), or vendoring a pinned copy into this repo. Story 8 decides.
- **One EAS free tier for two apps.** The fleet now shares 15 iOS + 15 Android builds a month. That
  is enough for internal builds. If it isn't, EAS Production is a cost decision for the owner.
- **Cognito changes are owner-assisted.** Creating the App ID, Services ID and key in the Apple
  portal needs the owner's interactive 2FA login. Committing their IDs to `infra/cdk.json` context
  (never `-c` flags: the 2026-09-15 Google IdP incident) is Claude's.
- **New callback URL.** The app's `onca://auth` redirect is added to the app client's callback and
  logout URLs. It is not a web URL, so it doesn't widen the web attack surface.
- **The privacy policy, the terms and `/docs/celular-seguranca.html` change**: deletion,
  Apple relay, and app data (device token, crash reports).
- Web users gain Apple sign-in, invite codes and self-service deletion **whether or not the app ever
  ships**.

## Rejected alternatives

- **Capacitor + a hosted macOS builder** (the #171 plan). It's viable, but it's a second mobile
  stack and a second build pipeline, and it duplicates push, auth and release work the fleet already
  has. It stays only as the spike's fallback.
- **React Native screens for Onça.** This is what ADR 0023 rejected for the analyst forks: two UIs
  to keep in sync for a small, senior audience whose product is dense tables and drawers.
- **No app, PWA only.** That remains the default *until the gate*. It is rejected as the end state
  only because some regulated buyers allow only store- or MDM-distributed apps on corporate phones
  (#171's user story).
- **Native Sign in with Apple in-app via `expo-apple-authentication`, exchanging the identity token
  ourselves.** Cognito user pools don't accept a raw Apple identity token for federation, so this
  would mean a custom token-exchange Lambda and a second trust path. The Hosted UI in the system
  browser through the shell meets 4.8 and keeps one path.
- **Grouping Onça under Bluefin's Apple App ID** to reuse its key: it shares user identifiers and
  consent branding across two unrelated products.

## Stories

Raised 2026-10-11 as GitHub issues **#248–#260** under epic **#172**, label `mobile`:
- Milestone **Mobile M2 — Store readiness** covers stories 1–6. They are ungated and also improve
  the web.
- Milestone **Mobile M3 — App shell & internal builds** covers stories 7–12. They are ungated and
  end in internal testing.
- Milestone **Mobile M4 — Store release (gated)** covers story 13.

1. **#248** — Sign in with Apple on the web through Cognito (Apple App ID, Services ID and key; IdP in CDK).
2. **#249** — Hide My Email: invite codes link a federated identity to a tenant; no silent Entry self-registration for invited users.
3. **#250** — Apple Private Email Relay: register the sending domain so digests and alerts reach relay addresses.
4. **#251** — Self-service account deletion (in-app and web), plus a public deletion page for Play.
5. **#252** — Store privacy inventory: App Store nutrition labels and the Play Data safety form.
6. **#253** — Organization enrolment: Apple team individual → organization (D-U-N-S), Google Play organization account. Owner-run. The rename is approved and the D-U-N-S was requested on 2026-11-01.
7. **#254** — Spike: `/exec` in the fleet Expo shell's WebView. Covers the auth handoff, cookies, App-Bound Domains for the service worker, and offline; a go/no-go decision with the Capacitor fallback.
8. **#255** — Onça ForkConfig + `apps/onca` Expo skeleton (bundle ID, EAS project, icons, `onca://auth`, universal links + AASA); decide shell extraction vs vendoring.
9. **#256** — Native push (APNs/FCM) with device registration on Onça's API; `OncaPushNotifier` sends web push and native push, both content-free.
10. **#257** — App lock (biometric) and app-switcher privacy screen.
11. **#258** — App mode: hide purchase/upgrade CTAs, open external links in the system browser, native share sheet for card links.
12. **#259** — App QA: Android emulator flows in CI, plus a TestFlight/internal-track device checklist extending #200.
13. **#260** — Store release (gated): listings, screenshots, review notes, a reviewer demo tenant, and the 4.2 justification. Supersedes #171.

## Production-app roadmap (2026-11-03): milestone *Mobile M5 — Production app*

After M3 (shell + TestFlight/internal builds), the gap to a supported production app is split
into stories. #260 stays the gated go/no-go for public store publication.

| Story | What it adds | Gate / dependency |
|---|---|---|
| #311 | Release pipeline: semver + remote build numbers, EAS `production`/`preview` channels, `expo-updates` OTA with `runtimeVersion: appVersion`, manual-dispatch workflow that checks the EAS free-plan quota first | none |
| #312 | Observability: native crash reporting, `/exec` app-mode error beacon (status/route only), crash-free alarm into ADR 030, app-mode canary check | none |
| #313 | Store reviewer tenant + login (taken out of #260): internal-excluded, password only in SSM, in the canary and `scripts/auth_smoke.py` | none |
| #314 | Listings PT-BR/EN, scripted screenshots from the reviewer tenant, URLs, rating; assets versioned in `mobile/apps/onca/store/` | #313 |
| #315 | App Privacy / Data safety from `docs/store-privacy-inventory.md`, export compliance, content rating, LGPD; a test pins permissions/SDKs to the inventory | #312 (new data flows) |
| #316 | Android: FCM, Play App Signing, `assetlinks.json` (#289), testing tracks, device pass | owner Firebase, #253 |
| #317 | iOS external TestFlight beta with real-iPhone sign-off (#200, #256, #289, #250 rows), 2 weeks clean | #311 |
| #318 | Minimum supported app version: soft banner / hard block, unknown version never hard | none |
| #319 | Release and incident runbook: phased release, rollback (halt, OTA republish), review-reply templates, support, credential inventory (names only) | none |
| #320 | Private MDM distribution (Apple Business Manager custom app, Managed Google Play) | gated like #260; #253 |

Publication (#260) starts when its gate is met **and** #311–#317 are done.

**Status 2026-11-03 (d527b10, deployed):**
- **Done and closed:** #312, #314, #315, #318, #319.
- **Built, owner steps left:** #311 (`EXPO_TOKEN` secret and a dry run), #313 (create the reviewer
  login), #316 (Firebase/FCM, Play organization).
- **#317 blocked:** the iOS provisioning profile predates the Associated Domains entitlement, so
  build 0.2.0 (5) failed at signing. An interactive `eas build` with an Apple sign-in syncs the
  capability.
- Bridge 4: the shell passes `version` and `build`. `/api/session/app` carries health events and
  the minimum-version policy.

