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
