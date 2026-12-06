# #397 M4: the early-warning band on the Risk board (2026-12-03)

**Owner sign-off:** "M4", 2026-12-03, after M3 ([`2026-11-29-early-warning-m3.md`](2026-11-29-early-warning-m3.md)).
The first tenants are the internal `qa-internal-admin` and the owner's own `operator` login (added
2026-12-06). **Each client tenant needs the owner's own go.**

## Where it shows

| | |
|---|---|
| Board | Risk (`risk`, "Risco"), band "Alerta antecipado", after "Risco operacional". This is not `cro`, which is the regulatory board. |
| Rows | Tracked institutions **in the tenant's own scope** in the `elevated` (top 5%) and `watch` (5–15%) bands, best rank first. `baseline` is counted, never listed. |
| Per row | Band, the tracked entity's own label, the calibrated 12-month modelled probability, and the top 3 model drivers (in Portuguese). |
| Header | Base month, number scored, model version, and the out-of-time evaluation for 2016–25 (events, top-5% event recall with 95% CI). |
| Count | `by_industry.*.n_ew_elevated` is a separate count. It is never added to the "Sinais graves" hero count. |

## Why it never enters `feed.json`

`feed.json` is the source of the **public** `feed.entry.json` and `feed.sample.json`, the MCP
server, push and the board pack. All of those copy unknown top-level keys through. So the scores
stay in the private digests bucket (`risk/early_warning/latest.json`, written by the scoring job
after the base-month file). `GET /api/feed` (`src/dashboard/feed_api.py`) attaches the panel to
one authenticated tenant's **already-scoped** feed, and only when all of these hold:

1. `ONCA_EARLY_WARNING_LIVE` is on (the kill switch on the `OncaFeedApi` Lambda);
2. the tenant id is in `ONCA_EARLY_WARNING_TENANTS` (the allowlist in `infra/app.py`);
3. the tier is not `entry`. A Cognito-group user without a tenant row qualifies only when its
   own tenant claim is on the allowlist: since 2026-12-06 that is the owner's `operator` login;
4. a scored institution is inside the tenant's scope.

The ETag includes the scores object, so a new base month is never hidden behind a 304. If the
scores are missing or unreadable, the board shows no panel and the feed itself still loads. The
test `test_no_shared_feed_path_ever_reads_the_scores` fails if the feed builder, MCP, push, the
board pack, the executive synth or the Q&A agent ever read the scores.

## Wording (defamation guard)

- The panel is always titled "faixa estatística de risco". Its fixed text says the band is
  computed by a model from public BCB data, ranks institutions by the modelled probability of a
  BCB resolution regime in 12 months, and "Não é uma afirmação sobre nenhuma instituição"
  ("it is not a statement about any institution").
- The model's own English note is carried as `model_note`.
- No CNPJ and no raw BCB register name leave the server.
- The Q&A agent has no access to the band.

## Turning it on for a tenant, or off

- **Add a tenant** to `ONCA_EARLY_WARNING_TENANTS` in `infra/app.py`, with the owner's go, then
  deploy `OncaPrototypeStack`.
- **Kill switch:** set `ONCA_EARLY_WARNING_LIVE` to `"false"`.

## Live status

The panel appears once the first scoring run succeeds. Until then, `latest.json` doesn't exist and
the board simply has no band. IF.data has returned HTTP 500 for every query since 2026-11-30, and
the next scheduled run is 2026-12-07 07:00 UTC.
