# ADR 033: Two paths, one product (individual briefing and company decision record)

- **Status:** Accepted (owner, 2026-12-24). Nothing here is built yet. Epic #427.
- **Amends:** the #398 decision (2026-12-11), [ADR 021](2026-09-04-adr-executive-flow-officer-dashboards.md)
  §E and [ADR 029](2026-10-11-adr029-mobile-store-app.md) decision 7.
- **Relates to:** [ADR 024](2026-09-11-adr-launch-readiness.md) (launch order),
  [ADR 031](2026-11-05-adr031-board-brief-orchestrator.md) (board brief),
  [ADR 032](2026-11-12-adr032-five-boards-plain-names.md) (five boards).

## Context

The owner asked for the product to be judged against two ways a customer arrives:

1. **An individual** finds Onça in a channel, usually starts on the phone, and keeps it because it
   helps with the daily decisions of their position.
2. **A company** whose board adopts Onça after one member shows its value. It uses Onça for decision
   support and to document decisions.

**State on 2026-12-24.** 8 non-internal tenants exist, with 0 recorded sessions and 0 decisions
(24 internal decisions excluded). No usage supports or contradicts either path, so this ADR rests on
judgement and must be revisited with the first cohort.

| | Path 1: individual | Path 2: company |
|---|---|---|
| Built | Hoje, alerts, watchlist, Ask, installable web app, invite codes | Board brief, human decision step, rationale and outcome, journal, Sovereign package (never deployed) |
| Missing | A plan for one person, request and approval, first run, a per-person watchlist | Decisions in the client's own feed, a register, export, board roles, onboarding, retention |
| Blocked by a past decision | #398 (no public signup), ADR 029 (store waits for customer demand), ADR 021 (usage is vanity) | none |

Two problems affect both paths: cards restate filings without saying why they matter, and the public
sample shows offers under the wrong fund. The bridge is missing too: a shared card needs an account
with the same licence, so a member can't show the board what they saw.

## Decision

1. **One product, two doors.** The individual gets a **personal briefing**. The company buys the
   **decision record**. Same corpus, boards and code; the difference is scope and entitlement.
2. **Trust comes first.** No one is invited until the sample and the fund matching are right (#416)
   and cards say what happened, why it matters and what to consider (#417).
3. **#398 is amended, not reversed.** There is still no public signup. An individual may ask for
   access, a person at Onça approves each request, and an invitation creates the account (#420).
4. **The individual plan is free and small** (#419): one position, one sector, up to three
   competitors, Hoje, alerts and the weekly e-mail. No Ask and no board brief at first, because
   hosted AI cost is reserved for paying clients. Nothing is sold to the individual: Apple's
   guideline 3.1.3(c) requires in-app purchase for single-user sales.
5. **Weekly return is a goal for individuals only** (#422). For companies ADR 021 stands: the
   measure is decisions with outcomes, and return never enters the trust score.
6. **The store gate changes.** The demand condition in ADR 029 (a written customer requirement, or
   30% phone sessions plus an app request) is replaced by evidence that invited people come back
   weekly. Starting threshold, to be confirmed with the first cohort: at least 10 activated people
   and at least 40% returning in each of 4 consecutive weeks. A written customer requirement still
   opens the gate on its own. **The Apple organization account (#253) is still required.** Until
   then the phone experience is the installed web app and test builds (#316, #317).
7. **The bridge is a feature, not a side effect** (#423). "Levar ao conselho" turns a card into a
   one-page cited brief that opens without an account, expires, can be revoked, and holds only
   cited public facts and labelled inference.
8. **The company path is completed as a documentation process:** the client's own decisions in its
   feed (#424), a register with PDF export (#425), board roles (#426), onboarding (#387) and
   retention (#344).
9. **The first cohort is Estratégia or Regulatório in banking or fintech**, where coverage is
   strongest (ADR 024 readiness table).

## Order

1. **Trust:** #416, #417, #418.
2. **Individual:** #419, #420, #421, #422, then the first invitations.
3. **Bridge:** #423.
4. **Company:** #424 first (it is a bug and can start at once), then #425, #426, #387, #344.

## Consequences

- **People and companies are separate owners of data.** An individual's watchlist and decisions are
  theirs, and move to a company account only if they agree. `custom:tenant` can't change on an
  existing login, so #419 has to define that move.
- **Preferences become per person.** The watchlist is stored per tenant today.
- **Approving each request is manual work.** That is accepted while the cohort is small.
- **A free plan sits beside paid Entry (R$ 490).** Entry stays as published. If the free plan makes
  it redundant, that is a pricing decision for the owner, with data.
- **ADR 024's order holds:** design partners still come before volume. The individual path is meant
  to find them.

## Alternatives considered

- **Public signup.** Rejected: it reverses #398 and exposes content that isn't ready.
- **A paid individual plan.** Rejected for now: it needs in-app purchase, and there is no evidence
  yet that individuals return.
- **Company path only.** Rejected: it is nearer to done, but nothing would bring the first member.
- **A separate, simpler app for individuals.** Rejected: two products to maintain, and ADR 029's
  single UI already works on a phone.

## Open questions

- The weekly-return threshold, once the first cohort exists.
- Whether individuals ever get Ask, and with what cap.
- How long an approved individual keeps free access.

## Addendum 2026-12-25: how the individual plan is built (#419)

- **An individual account is a tenant of one person.** Its id is opaque (`ind-<16 hex>`) and the
  prefix is the plan: only `tenant_config.put_individual` writes such a row, and every other writer
  (operator provisioning, e-mail mapping, purchases) refuses it.
- **Deny by default.** `get_tenant_config` returns it with **empty `modules`** and its scope under
  `individual: {module, board}`. Ask, MCP/A2A, the API, Ibis, board briefs and own models refuse it
  without knowing the plan. Feed, alerts, weekly e-mail and watchlist opt in with
  `licensed_modules(cfg)`. `tests/test_individual_plan.py` fails when a new module reads an
  entitlement and nobody decided what the plan gets there.
- **The feed is an allow-list of sections** (`feed_builder.INDIVIDUAL_SECTIONS`): one sector, one
  board. A section added later stays out until someone names it. The sector's cards are all sent,
  because every board and Hoje cite them; the analysis of the other four boards is not.
- **A not-ready sector is refused when the account is created and on every read.** This plan has no override.
- **One seat.** The first person to redeem the invitation holds it; the row keeps only a hash of the login.
- **Preferences belong to a person, for companies too** (`OncaPersonPrefs`, key login + account).
  Values on the organisation's row are the default until a person saves their own.
- **From individual to company, two ways.** (1) A new login with the corporate e-mail: both accounts
  stay. (2) The same login redeems the company's invitation. The person must answer whether their
  decisions go along; neither answer is preselected. Only their own decisions in the company's
  sectors move. `custom:tenant` is never edited: the `sub#` link that the pre-token trigger reads is
  replaced. This works because individuals enter with Google or Apple, by invitation code only.
- **A client's decisions never enter the shared knowledge base.** The promotion step (never switched
  on) filtered by board and not by client; it now takes the operator's own decisions only.
- **One switch:** `PERSON_PREFS_LIVE` in `infra/app.py`. It goes on together with the privacy policy
  and terms that describe it. While it is off no individual can be invited.

## Addendum 2026-12-25: decision support when work moves to AI (user story #437)

- **Status:** Accepted (owner, 2026-12-27), with the answers below. Work starts with #425.

### Why

Boards are handing analysis work to AI agents. The person who used to choose the news, explain it
and remember why something was decided is often gone, or is now an agent. The board still answers
for each decision, so it needs to see which parts an agent wrote and which a person approved. It
also needs to know when the grounds for a past decision have changed.

Onça already holds most of what this needs. Each decision record (`decision_log`) keeps the
officer's recommendation, the verdict, rationale, actor, evidence, board adoption and outcome, and
every change is journaled with its source. What is missing:
- the decision isn't prepared before the meeting;
- nobody is told when its grounds move;
- a seat can't be handed to someone else.

### User story

> **As** a board member of a mid-sized bank or fintech whose analysis staff is partly being replaced
> by AI agents,
> **I want** Onça to prepare me for each decision, record what I and the agents did, and tell me when
> the grounds of a past decision change,
> **so that** I decide with the facts in front of me and can answer for every decision later, even
> after the people or agents who prepared it have moved on.

**Walk-through** (illustrative; no real institution):

1. **Catch up.** The member opens Onça two days before the meeting. *Since your last visit* lists, in
   order, new events on their watchlist, changes to cards they already saw, and open decisions
   whose evidence moved. It is built from the feed and makes no AI call.
2. **Pack for the meeting.** The company secretary entered the meeting dates. Three days before each
   meeting the board gets a brief for the period since the last one: the five boards' reading
   (ADR 031), open decisions with what changed, and what competitors did. A competitor that cut a
   share of its staff and moved customer service to an AI agent appears here as a cited card.
3. **Frame the decision.** From a card, *Decidir* opens a draft that holds:
   - the question and the options;
   - each board's position, including dissent;
   - the cited sources;
   - the **assumptions** the recommendation rests on. Each assumption points to something Onça can
     watch: a company, a rule or consultation, or an indicator.
4. **Record it.** In the meeting the decision is recorded with choice, rationale, who decided and
   board adoption. Every part is labelled **proposed by an agent** or **written by a person**, and
   the agents' recommendation stays visible next to the verdict **in Onça only**. The PDF for the
   minutes (#425) carries what the board recorded and its cited sources, not the agents'
   recommendation (owner, 2026-12-27).
5. **Watch it.** Later the consultation becomes a final rule, which touches one assumption. The
   decision's owner and the board get *the grounds of this decision changed*, with the new source.
   That asks for a review; it doesn't reopen the decision on its own. On the review date Onça asks
   for the outcome.
6. **Hand it over.** The member leaves the board, or an analysis task moves from a person to an
   agent. The next holder of the seat receives a handover containing:
   - the seat's open decisions with their reasons and assumptions;
   - its watched companies;
   - its pending reviews.
   The register shows the change of hands.

### Acceptance criteria

- [ ] *Since your last visit* per person (`OncaPersonPrefs` keeps the last visit), on both plans,
  with no AI call.
- [ ] Meeting dates per company account, and the brief generated before each one. Paid path only;
  individuals get no board brief (decision 4).
- [ ] A decision may hold `assumptions: [{text, watch: {kind: entity|rule|indicator, id}}]`, a
  `review_at` date and an `owner_seat`. `review_at` is set 90 days after the decision is recorded
  (owner, 2026-12-27). Existing decisions stay valid without these fields.
- [ ] Every agent-written field carries `proposed_by: agent` and the agent's id. Person-written
  fields carry the person's role, and the register in Onça shows the difference. This builds on the
  existing provenance stamps.
- [ ] The minutes PDF holds only what people recorded (choice, rationale, who decided, adoption,
  outcome) and the cited sources. A test proves that no agent-written field, including the agents'
  recommendation and dissent, reaches the PDF or the CSV.
- [ ] **No agent records a verdict, outcome or adoption.** Agents may only propose; tests prove that
  an agent actor is refused on those three fields (ADR 021's human decision step).
- [ ] *Grounds changed* alert: a new card or rule event that matches a watched assumption notifies
  the owner seat and the board once per decision and event. It is deterministic, matched by id and
  not by text.
- [ ] Review-date prompt for the outcome; an unanswered review shows in the register as overdue.
- [ ] Seat handover: moving a seat moves its open decisions, watchlist and pending reviews, and
  journals who handed over to whom. Only the company admin may do it (owner, 2026-12-27); roles
  come from #426.
- [ ] Tenant-scoped, with tests against cross-tenant reads. A client's decisions never enter the
  shared knowledge base. Retention follows #344.

### Measure

Decision 5 stands: for companies the measure is decisions with outcomes, not visits. This story adds
two figures: the share of *grounds changed* alerts that lead to a review, and the share of decisions
that still have an owner after a handover.

### Order

1. #425 (register and PDF), with the agent/person labels and the new fields from the start.
2. #426 (roles), with seat handover.
3. Assumption watch and review dates.
4. *Since your last visit*, which serves both doors.
5. Meeting-timed pack.

An *AI and workforce* market thread is a separate ticket. It would combine CVM filings attributed
by company number (#430), headcount from the FRE forms (ported from Onça Setorial) and trade press
already ingested, with no new Google News searches.

### Owner answers (2026-12-27)

- **The agents' recommendation stays in Onça only.** It is not in the minutes PDF or the CSV export.
- **Review at 90 days** after the decision is recorded.
- **The company admin hands a seat over.** A member can't hand over their own seat.

### How the roles are built (#426, 2026-12-27)

- **Roles switch on per company account** when its first administrador is set. Today only the
  Onça operator does that (`set_tenant_admin`, after the person has opened Onça once); onboarding
  (#387) will do it for new accounts. Until then the account works as before. Once on, roles stay on.
- **membro** reads, asks and proposes. **secretaria** records the decision, the board's adoption
  and the outcome. **administrador** does all of that and manages people, roles and seat handover.
  A role Onça does not know counts as membro, and a role that can't be read refuses the write.
- The act API enforces it, so the page and every MCP tool get the same answer. The page only
  hides what the API would refuse.
- Each decision keeps the role of whoever recorded it and its responsible seat; the register,
  the PDF and the CSV show both. Role changes and handovers are journaled with member codes.
- The last administrador can't be demoted or delete their account until someone else holds the role.
- A handover moves only the seat's open decisions. Watched companies move when the individual
  plan's preferences are on (#419).

### How the assumption watch is built (#447, 2026-12-27)

- A premise names one thing Onça already watches, by id: a company in the registry, a rule (its
  lifecycle card or a sector event) or an indicator (Selic, a Focus median). It must be inside the
  account's licence.
- When a premise is saved, Onça keeps a baseline of the evidence that exists that day. Only
  evidence that is new after that counts: a new alert or enforcement or distress record for the
  company; a new act on the rule, or a later act that amends or revokes it; a new Selic rate or a
  Focus median that moves 0.25 points. No text matching and no model call.
- The hourly push run sweeps every account's open decisions in that account's own scope. Each
  event is stored on the decision once and journaled, and the owner seat gets the usual
  content-free push. Decisões shows it to the account under *Pedem atenção*.
- A secretaria or administrador marks the change as reviewed; the decision is not reopened. After
  the review date, the decision asks for its outcome there too.
- Premises written by a person go into the PDF and the CSV; premises an agent proposed don't.

### How *since your last visit* is built (#437, 2026-12-27)

- The first section of Hoje, on both plans and every device. The server keeps each person's last
  visit, so the phone and the desk agree. It is built from the published feed and the account's
  own decisions, with no model call.
- In order: **new** cards (watched companies first, then alerts by threat); cards the person
  **already had that changed** (a newer dated fact, or a new stage, lifecycle, status or deadline);
  and **open decisions** whose grounds moved (#447) or whose review date passed since the visit.
  An event already told is not told again under another company's card.
- Where it lives: the person's row in the account's member list (`OncaTenantMembers`, #426), not
  `OncaPersonPrefs` as first planned. That table stays switched off until the #419 legal text is
  approved; the member row already exists and is deleted with the account. The row keeps the
  visit times and a snapshot of the cards the person had: hashed card ids, each with its fact date
  and a hash of its state. No titles, no card ids in clear.
- A visit is calls less than 30 minutes apart, so a reload keeps its baseline. The first visit
  shows the last 24 hours. Offline, or before the server answers, the section falls back to this
  device's own baseline. Agents can't call it (it is not an MCP tool) and it isn't journaled.

### How the meeting pack is built (#437, 2026-12-27)

- **Dates.** In Conselho, a secretaria or administrador enters the board's meeting dates (any
  member once roles are off). There can be up to 8 future dates, up to 400 days ahead. Past dates
  are kept, the last 12, so each pack knows where the previous meeting left off. The dates live
  on the tenant row and are journaled. Company accounts only: an individual has no board brief.
- **The brief.** A daily job runs at 11:30 UTC, after the feed is published. Three days before a
  meeting it starts the account's board brief (ADR 031) on its own institution, for the period
  since the previous meeting (30 days when there was none). It uses the same start and spend gate
  as a brief started by hand, and one idempotency key per meeting, so a meeting never gets two
  runs. A refused gate (no plan, no own model, no institution set) is noted on the meeting and
  tried again the next day of the window.
- **The rest of the pack** is read when a member opens the meeting, from the feed and the
  account's decisions, with no model call:
  - the open decisions whose grounds moved in the period (#447), or whose review falls due by
    the meeting day;
  - the period's moves, watched companies first, then alerts by threat, one row per event.
- Agents can't set the dates (they would start paid runs). The job is reached only by the fixed
  scheduled event: no Function URL or HTTP API request can produce it.
