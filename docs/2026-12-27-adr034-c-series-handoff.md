# ADR 034: C-series handoff (the C-suite tasks Onça leads)

- **Status:** Proposed (2026-12-27). Roadmap only; nothing here is built.
- Origin: the owner's C-suite completeness pass, 2026-12-27. Source: the Sheet *C-suite roles and AI handoff* (https://claude.ai/artifact/UwxF2Gsn2F6siaurbbZsjv), Tasks and Completeness tabs.
- Relates to: [ADR 021](2026-09-04-adr-executive-flow-officer-dashboards.md) (officer dashboards), [ADR 031](2026-11-05-adr031-board-brief-orchestrator.md) (board brief), [ADR 033](2026-12-24-adr033-two-paths-one-product.md) (two paths).

## Context

The owner asked whether the C-suite task list was complete. Each role's tasks were checked against job postings, executive-search role specs and templates built from postings. Of 139 responsibility themes found, 67 (48%) had a task row. 60 tasks were added so that every theme has one, and each got a lead fork and supporting forks.

"C-series" names these C-suite handoff tasks. This repo **leads 8** of the new tasks and **supports 11**. *Perform* means our agents do the task and a person reviews it; *Assist* means they gather and propose, and a person decides.

## Decision

### 1. Tasks this repo leads (8)

| Sheet row | Role | Task | AI handoff | Agents | Today | After the build | What to build | Issue |
|---|---|---|---|---|---|---|---|---|
| 9 | CEO | Business performance reviews and operating cadence (P&L) | Medium | Assist | Partial | Partial | ERP and BI exports into the Onça corpus | [#439](https://github.com/marcioyoshida/Signals-Competitor-Intelligence/issues/439) |
| 20 | CFO | Enterprise risk, hedging and insurance | Medium | Assist | Partial | Partial | Exposure ingestion plus market-rate feeds | [#440](https://github.com/marcioyoshida/Signals-Competitor-Intelligence/issues/440) |
| 22 | CFO | Business-unit partnering and capital-investment reviews | Medium | Assist | Partial | Partial | Capex tracker linked to Onça peer data | [#441](https://github.com/marcioyoshida/Signals-Competitor-Intelligence/issues/441) |
| 61 | Chief Strategy Officer | Annual strategic planning process, strategy communication and team | Medium | Assist | Partial | Partial | Plan template combining Onça signals and BU inputs | [#442](https://github.com/marcioyoshida/Signals-Competitor-Intelligence/issues/442) |
| 62 | Chief Strategy Officer | Partnerships, joint ventures, divestitures and corporate venture | Medium | Assist | Partial | Partial | Counterparty profiles from Establishment Monitor | [#443](https://github.com/marcioyoshida/Signals-Competitor-Intelligence/issues/443) |
| 80 | CHRO | Executive compensation and the compensation committee | Medium | Perform | Partial | Covered | Executive-pay extractor from filings | [#444](https://github.com/marcioyoshida/Signals-Competitor-Intelligence/issues/444) |
| 108 | Chief Regulatory Officer | Regulatory strategy for products and markets | Medium | Assist | Partial | Partial | Pathway map joining Onça and License Intelligence | [#445](https://github.com/marcioyoshida/Signals-Competitor-Intelligence/issues/445) |
| 118 | Chief Product Officer | Pricing and packaging | Medium | Assist | Partial | Partial | Competitor price monitor in Onça | [#446](https://github.com/marcioyoshida/Signals-Competitor-Intelligence/issues/446) |

What to ingest, per task:

- **Business performance reviews and operating cadence (P&L)** (row 9, fit Strong): Ingest BU plans and monthly results; flag variances against peer moves. Today: Onça gives peer benchmarks; internal P&L not ingested.
- **Enterprise risk, hedging and insurance** (row 20, fit Moderate): Ingest exposures and policies; alert on threshold breaches. Today: Onça surfaces rate and regulatory moves; no position ingestion.
- **Business-unit partnering and capital-investment reviews** (row 22, fit Strong): Ingest capex requests; score ROI and flag overruns. Today: Onça benchmarks peer capex; internal requests not ingested.
- **Annual strategic planning process, strategy communication and team** (row 61, fit Strong): Ingest BU plans and past strategy documents beside Onça signals. Today: Onça supplies the external view.
- **Partnerships, joint ventures, divestitures and corporate venture** (row 62, fit Moderate): Ingest the deal pipeline; enrich with entity signals. Today: Onça and Establishment Monitor profile counterparties.
- **Executive compensation and the compensation committee** (row 80, fit Strong): Ingest plan documents; benchmark against peer filings. Today: Onça reads peer proxies and reference forms.
- **Regulatory strategy for products and markets** (row 108, fit Moderate): Ingest product plans and map each to its regulatory pathway. Today: Onça maps rules; License Intelligence maps licensing regimes.
- **Pricing and packaging** (row 118, fit Moderate): Ingest revenue by plan beside Onça price signals. Today: Onça tracks competitor pricing and plan changes.

### 2. Tasks this repo supports (11)

This repo supplies peer, market and regulatory signals with primary-source links to the lead fork. It builds no surface of its own for these.

| Sheet row | Role | Task | Lead fork | Issue |
|---|---|---|---|---|
| 11 | CEO | Risk and compliance oversight (tone at the top) | Weaver | [Signals-Compliance-Intelligence#20](https://github.com/marcioyoshida/Signals-Compliance-Intelligence/issues/20) |
| 17 | CFO | Treasury, cash and working capital | New: Open Finance reconciliation | none (no repo yet) |
| 18 | CFO | Tax planning, provisions and compliance | Signals Legal | [Signals-Legal-Intelligence#172](https://github.com/marcioyoshida/Signals-Legal-Intelligence/issues/172) |
| 19 | CFO | ESG and sustainability reporting | Weaver | [Signals-Compliance-Intelligence#21](https://github.com/marcioyoshida/Signals-Compliance-Intelligence/issues/21) |
| 29 | COO | Procurement and supplier management | Establishment Monitor | [Establishment-Monitor-Intelligence#271](https://github.com/marcioyoshida/Establishment-Monitor-Intelligence/issues/271) |
| 35 | CTO | Innovation, R&D and emerging-technology scouting | CORAX 5W | [Signals-Press-Intelligence#28](https://github.com/marcioyoshida/Signals-Press-Intelligence/issues/28) |
| 71 | General Counsel / CLO | Securities disclosure and filings (10-K, proxy, CVM forms) | Signals Legal | [Signals-Legal-Intelligence#174](https://github.com/marcioyoshida/Signals-Legal-Intelligence/issues/174) |
| 90 | CMO | Customer and market insight, segmentation and competitive research | Creator Radar | [Signals-Creator-Radar#209](https://github.com/marcioyoshida/Signals-Creator-Radar/issues/209) |
| 98 | Chief Compliance Officer | Compliance program design and annual risk assessment | Weaver | [Signals-Compliance-Intelligence#23](https://github.com/marcioyoshida/Signals-Compliance-Intelligence/issues/23) |
| 100 | Chief Compliance Officer | Third-party due diligence (anti-bribery, sanctions) | Establishment Monitor | [Establishment-Monitor-Intelligence#272](https://github.com/marcioyoshida/Establishment-Monitor-Intelligence/issues/272) |
| 109 | Chief Regulatory Officer | Regulatory risk register and board reporting | Weaver | [Signals-Compliance-Intelligence#26](https://github.com/marcioyoshida/Signals-Compliance-Intelligence/issues/26) |

### Milestones

Each milestone has a gate with thresholds fixed before work starts. A failed gate is recorded as a result.

| Milestone | Tasks | Gate |
|---|---|---|
| C1 — tasks that can reach Covered | 80 | One design-partner tenant with the internal data; each new connector verified against a live call |
| C2 — tasks that stay Assist | 9, 20, 22, 61, 62, 108, 118 | C1 met, or the owner moves a task forward |
| C3 — feeds to lead forks | 11, 17, 18, 19, 29, 35, 71, 90, 98, 100, 109 | The lead fork's milestone for that task has started |

### Rules this repo keeps

- Every signal shown to an officer keeps its primary-source `url`; a number without one is labelled estimated.
- The deterministic tools stay deterministic. `ask` is the only model step, and its answer cites or refuses.
- Internal data a tenant uploads (BU plans, capex requests, revenue by plan) stays in that tenant's partition and never feeds another tenant's view (the #DEC7 precedent rule).

## Consequences

- The roadmap grows by 8 lead tasks and 11 feeds. No code changes until a milestone's gate is met.
- The Sheet is the source for these rows. When a row changes there, this ADR is updated, not the other way round.
- Coverage values are as of the Sheet on this date. *Today* and *After the build* are this repo's statuses, not a promise of a date.

## Open questions (owner)

- Which officer board gets the first C-series card: CFO (capex, hedging) or Chief Strategy Officer (planning, partnerships)?
- Is internal-data upload (BU plans, revenue by plan) part of Path 2 only (ADR 033), or open to individuals too?
