# Data sources reference — BCB & CVM

Development reference for Onça ingesters. Every source here is free,
government-published, and legally clean (Tier 1 per CLAUDE.md). Ratings
reflect competitive-intelligence value for the payments/fintech and
financial-services buyer, not raw data richness.

**Access patterns:**
- **OData API** (`olinda.bcb.gov.br` / some CVM) — REST, JSON/CSV, paginated
- **Bulk CSV** (`dados.cvm.gov.br/dados/...`) — often ZIP-compressed, latin-1, `;`-delimited
- Prefer API over bulk where both exist; stream + filter bulk files, never load fully in memory

**Cadence caveat (BCB):** since 2025-03-26, daily historical-series
queries returning JSON/CSV are volume-limited. Pull monthly aggregates
and paginate rather than requesting long daily series in one call.

**Live schema note (2026-07-19):** Pix DICT keys and institution registries
below were verified against live Olinda responses from account/Lambda
smoke tests. Prefer those sections over older catalog guesses.

---

## Tier A — highest CI value (competitor behavior signals)

These reveal what a competitor is *actually doing*, not just what rules changed.

### BCB — Pix DICT keys (per-institution) *(in Lambda + local)*
- **What:** Monthly DICT Pix-key counts by institution (ISPB), broken down by
  key type × user nature (PF/PJ)
- **CI value:** ★★★★★ — closest **free per-ISPB** proxy to Pix footprint /
  traction. Monthly, fresher than IF.data quarterly. **Not** settlement TPV
  (BCB does not publish per-ISPB transaction value on this open service)
- **Access:** OData FunctionImport (requires `Data` date parameter)
  - Service: `olinda.bcb.gov.br/olinda/servico/Pix_DadosAbertos/versao/v1`
  - Call: `ChavesPix(Data=@d)?@d='YYYY-MM-01'&$top=10000&$format=json`
- **Live schema (ChavesPix row):**

  | Field | Type | Notes |
  |---|---|---|
  | `Data` | date | End-of-month as-of in response |
  | `ISPB` | string | Institution id (8 digits) |
  | `Nome` | string | Institution name |
  | `NaturezaUsuario` | string | PF / PJ |
  | `TipoChave` | string | e.g. Celular, CPF, CNPJ, Email, EVP |
  | `qtdChaves` | int | Key count for that slice |
  | `Segmento` | string | e.g. Instituição de Pagamento |

- **Normalized signal fields** (`src/ingest/bcb_pix.py`): `ispb`,
  `institution`, `segment`, `tx_count`/`tx_value` (= sum of `qtdChaves`),
  `anomes`
- **Diff:** `detect_moves` on `tx_value` by `ispb` (DynamoDB value state in Lambda)
- **Live volume (2026-06):** ~6.1k raw rows → **872** institutions after
  aggregation (top: NU PAGAMENTOS ~18.9% of keys)
- **Catalog:** dadosabertos.bcb.gov.br/dataset/pix
- **Implemented:** `src/ingest/bcb_pix.py` (`fetch_recent`, `by_institution`).
  Verify: `python -m src.ingest.bcb_pix inspect`

### BCB — SPI statistics (aggregate settlement; not per-ISPB)
- **What:** System-level Pix settlement series (quantity, total, primary/secondary channels) and PI-account remuneration
- **CI value:** ★★★☆☆ for market context — **no per-institution ISPB** on the open SPI service EntitySets verified live
- **Access:** OData — `olinda.bcb.gov.br/olinda/servico/SPI/versao/v1`
- **Live EntitySets (sample):** `PixLiquidadosAtual`, `PixRemuneracaoContaPI`,
  `PixLiquidadosIntradia`, `PixDisponibilidadeSPI`, `PixInterrupcaoSPI`
- **Live schema (`PixLiquidadosAtual`):** `Data`, `Quantidade`,
  `CanalPrimario`, `CanalSecundario`, `Total`, `Media`
- **Note:** CIP/Nuclea runs settlement plumbing but does not publish an open
  API; public SPI stats are via BCB. Do not expect per-competitor TPV here.
- **Implemented (CLI/inspect only):** `src/ingest/bcb_pix.py` (`fetch_spi`).
  Not wired into Lambda digest (no ISPB).

### BCB — Autorizações / institutions in operation *(in Lambda + local)*
- **What:** Registry of institutions currently in operation — proxy for
  “cleared authorization / active supervised entity.” BCB does **not**
  expose a clean pending-process feed
- **CI value:** ★★★★★ — **new-entrant early warning.** New CNPJ in the
  registry = competitor appearing
- **Access (live-verified primary path):**
  `Instituicoes_em_funcionamento` v1 EntitySets (no FunctionImport param):
  - `SedesBancoComMultCE` — banks + foreign branches
  - `SedesSociedades` — non-bank societies (incl. payment institutions)
  - `SedesCooperativas`
  - `SedesConsorcios`
  - URL pattern: `.../Instituicoes_em_funcionamento/versao/v1/odata/{EntitySet}?$top=10000&$format=json`
- **Live schema (common fields):**

  | Field | Notes |
  |---|---|
  | `CNPJ` | 8-digit root used as entity id |
  | `NOME_INSTITUICAO` | Legal name |
  | `SEGMENTO` | Present on banks/societies (entity type) |
  | `CLASSE` | Cooperatives (used when SEGMENTO absent) |
  | `UF`, `MUNICIPIO`, address/contact fields | Location enrichment |

- **Live volume:** ~**1,751** unique institutions across the four EntitySets
- **BcBase v2 fallback (currently broken live):**
  `EntidadesSupervisionadas` is a **FunctionImport(`dataBase`)** — not a
  plain EntitySet. Calls return HTTP 500 for known date forms as of
  2026-07-19. Richer cadastral fields exist in metadata
  (`codigoCNPJ14`, `nomeEntidadeInteresse`,
  `descricaoTipoEntidadeSupervisionada`, …) — revisit if BCB fixes the
  FunctionImport
- **Diff:** `detect_new` on `id=bcb-auth:{CNPJ}`; **first run seeds
  silently** (Lambda + local) so the full registry is not alerted as “new”
- **Implemented:** `src/ingest/bcb_autorizacoes.py`. Verify:
  `python -m src.ingest.bcb_autorizacoes inspect`

### BCB — SCR (aggregated credit operations)
- **What:** Monthly aggregated credit operations from the SCR credit information system
- **CI value:** ★★★★☆ — competitive lending picture: who's growing their loan book, which segments, how fast
- **Access:** monthly CSV, dadosabertos.bcb.gov.br
- **Signal:** competitor credit-portfolio growth rate + segment mix
- **Status:** not implemented

### BCB — Juros médios (average interest rates by institution) *(in Lambda + local)*
- **What:** Average interest rates charged per institution (Instrução Normativa nº 563, 2024-12-12)
- **CI value:** ★★★★☆ — competitor-level **pricing intelligence**, regulator-published. Feeds the radar "pricing aggressiveness" axis directly
- **Access:** OData taxaJuros **v2**
  - Service: `olinda.bcb.gov.br/olinda/servico/taxaJuros/versao/v2`
  - **Primary (daily):** `TaxasJurosDiariaPorInicioPeriodo?$filter=InicioPeriodo eq 'YYYY-MM-DD'`
  - Latest window: `ConsultaDatas?$filter=tipoModalidade eq 'D'&$orderby=inicioPeriodo desc`
  - Monthly (mostly real-estate modalities): `TaxasJurosMensalPorMes?$filter=anoMes eq 'YYYY-MM'`
- **Live schema (daily row):**

  | Field | Notes |
  |---|---|
  | `InicioPeriodo` / `FimPeriodo` | ~5 business-day window |
  | `Segmento` | PESSOA FÍSICA / PESSOA JURÍDICA |
  | `Modalidade` | Product (card revolving, personal credit, …) |
  | `InstituicaoFinanceira` | Name |
  | `cnpj8` | Institution id |
  | `TaxaJurosAoMes` / `TaxaJurosAoAno` | Average rates |
  | `Posicao` | Rank within modality |

- **Live volume (2026-06-29 window):** ~**799** rows, ~**173** institutions, **20** modalities
- **Signal:** relative % move in `TaxaJurosAoAno` per `cnpj8|Modalidade` (`detect_moves`)
- **Default modality focus:** card revolving, card installment, unsecured personal credit, overdraft
- **Implemented:** `src/ingest/bcb_juros.py`. Verify: `python -m src.ingest.bcb_juros inspect` — next greenfield build priority

### CVM — Ofertas de Distribuição (securities offerings) *(in Lambda + local)*
- **What:** Distribution offerings (shares, funds, debentures, CRI, FIDC, etc.) under ICVM 400 / RCVM 160 (and legacy restricted efforts)
- **CI value:** ★★★★☆ — competitor **capital-raising and product-launch** signal (issuer + lead coordinator)
- **Access:** ZIP CSV (latin-1, `;`)
  - Package: `dados.cvm.gov.br/dataset/oferta-distrib`
  - ZIP: `dados.cvm.gov.br/dados/OFERTA/DISTRIB/DADOS/oferta_distribuicao.zip`
  - **Primary live file:** `oferta_resolucao_160.csv` (~14k rows; recent activity)
  - Legacy: `oferta_distribuicao.csv` (~49k; almost no last-30d rows)
- **Live schema (RCVM 160 — key fields):**

  | Field | Notes |
  |---|---|
  | `Numero_Requerimento` | Stable id |
  | `Data_Registro` / `Data_requerimento` | Event dates for lookback |
  | `Nome_Emissor` / `CNPJ_Emissor` | Issuer |
  | `Nome_Lider` / `CNPJ_Lider` | Lead coordinator |
  | `Valor_Mobiliario` | Security type (Debêntures, Cotas de FIDC, …) |
  | `Valor_Total_Registrado` | Registered amount |
  | `Status_Requerimento`, `Tipo_Oferta`, `Rito_Requerimento` | Context |

- **Live volume:** ~**359** offerings in last 30d (RCVM 160); watchlist (ITAU/BTG/XP/…) hits common as leader
- **Signal:** `detect_new` on `cvm-oferta:r160:{Numero_Requerimento}`; first run seeds silently
- **Config:** `ofertas_lookback_days` (default 30), `ofertas_watchlist` / reuse competitors
- **Implemented:** `src/ingest/cvm_ofertas.py`. Verify: `python -m src.ingest.cvm_ofertas inspect`

### CVM — fund registry / launches *(in Lambda + local)*
- **What:** Live RCVM 175 cadastral data — fundos + classes (admin, gestor, registration dates)
- **CI value:** ★★★★☆ — new fund/class for a watchlisted admin = competitor product launch
- **Access:** ZIP `dados.cvm.gov.br/dados/FI/CAD/DADOS/registro_fundo_classe.zip`
  - `registro_fundo.csv` — fund-level admin/gestor
  - `registro_classe.csv` — class CNPJ (joins Informe Diário)
- **Legacy:** `cad_fi.csv` is non-adapted / mostly CANCELADA — **not** used for active watchlists
- **Signal:** `detect_new` on `cvm:fund:{cnpj}` / `cvm:class:{cnpj}`
- **Implemented:** `src/ingest/cvm_fundos.py`. Verify: `python -m src.ingest.cvm_fundos inspect`

### SEC EDGAR — US-listed Brazilian fintechs *(in Lambda + local)*
- **What:** Filings for Brazilian fintechs listed in the US — Stone (STNE),
  PagSeguro (PAGS), Nu Holdings (NU), Inter&Co (INTR), XP (XP). Foreign
  private issuers file annual 20-F + interim/material 6-K; richest source
  of revenue, TPV, take rate, active-client counts for these players
- **CI value:** ★★★★☆ — the only clean disclosure path for US-listed
  acquirers/fintechs (their CVM footprint is thin or absent). Complements
  Cielo, whose equivalent data is CVM-only. Rede/GetNet stay invisible
  (consolidated inside Itaú/Santander)
- **Access:** free EDGAR APIs — company_tickers.json (ticker→CIK) +
  data.sec.gov/submissions. Requires a descriptive User-Agent w/ contact;
  polite pause between CIK requests
- **User-Agent:** `ONCA_SEC_USER_AGENT` env or `sec_user_agent` in watchlist
  (must include contact email)
- **Lookback:** `sec_lookback_days` (default 365) + `max_per_ticker` 40
- **Signal:** `detect_new` on `sec:{CIK}:{accession}`; first run seeds
- **Relevance gate:** empty `sec_tickers` skips SEC entirely
- **Implemented:** `src/ingest/sec_filings.py`. Verify:
  `python -m src.ingest.sec_filings inspect`

---

## Tier B — market share & sizing

### BCB — IF.data (institution financials) *(in Lambda + local)*
- **What:** Quarterly institution-level assets, credit portfolio, deposits, equity
- **CI value:** ★★★★☆ — the sourced **market-share** axis. Quarterly, ~60 days lag (90 for Q4)
- **Access:** OData — `olinda.bcb.gov.br/olinda/servico/IFDATA/versao/v1`
- **Implemented:** `src/ingest/bcb_ifdata.py`

### CVM — Informe Diário de Fundos (daily fund reports) *(in Lambda + local)*
- **What:** Per-class daily: portfolio total, PL (`VL_PATRIM_LIQ`), quota, captação, resgate, cotistas
- **CI value:** ★★★★☆ — competitor fund **AUM and flows** = product traction + investor sentiment
- **Access:** monthly ZIP CSVs — `dados.cvm.gov.br/dataset/fi-doc-inf_diario`
  - ZIP: `.../FI/DOC/INF_DIARIO/DADOS/inf_diario_fi_YYYYMM.zip` (~300k rows/month)
  - Registry join (RCVM 175): `registro_fundo_classe.zip` (`registro_fundo` + `registro_classe`)
  - **Not** legacy `cad_fi.csv` (mostly cancelled / non-adapted funds)
- **Live schema (inf_diario):** `TP_FUNDO_CLASSE`, `CNPJ_FUNDO_CLASSE`, `ID_SUBCLASSE`,
  `DT_COMPTC`, `VL_TOTAL`, `VL_QUOTA`, `VL_PATRIM_LIQ`, `CAPTC_DIA`, `RESG_DIA`, `NR_COTST`
- **Watchlist:** admin/gestor substrings on `registro_fundo` → class CNPJs
- **As-of date:** most recent competency date with ≥50% of peak daily volume
  (avoids sparse late-filer days)
- **Signal:** `detect_moves` on PL by `move_key=cnpj`; first run seeds
- **Implemented:** `src/ingest/cvm_inf_diario.py`. Verify:
  `python -m src.ingest.cvm_inf_diario inspect`

### CVM — Companhias Abertas: DFP / ITR (financial statements)
- **What:** Standardized annual (DFP) + quarterly (ITR) financial statements of listed companies; now include "Dados da Empresa / Composição do Capital" and Pareceres e Declarações sections
- **CI value:** ★★★☆☆ — deep financials for *listed* competitors only (misses private fintechs)
- **Access:** bulk CSV per year, dados.cvm.gov.br/group/companhias
- **Signal:** listed-competitor revenue/margin/capital structure

---

## Tier C — market context (not per-competitor)

| Source | What | CI value | Access |
|---|---|---|---|
| BCB — Expectativas de mercado (Focus) | Daily market rate/inflation expectations | ★★★☆☆ macro backdrop | OData |
| BCB — Meios de pagamento / active cards | Active credit cards (12-mo activity), monthly +17d | ★★★☆☆ segment sizing | OData |
| BCB — Inadimplência (default rate) | % of SFN credit >90 days overdue | ★★★☆☆ risk environment | OData |
| CVM — Recompra de ações (buybacks) | Share buyback programs, daily update | ★★☆☆☆ listed-competitor signal | CSV daily |
| CVM — Cias Abertas cadastral | CNPJ, registration date/status of listed cos | ★★☆☆☆ entity resolution | CSV |
| CVM — Fundos Imobiliários / FIDC / FIAGRO informes | Real-estate / receivables / agri fund reports | ★★★☆☆ if vertical-relevant | monthly CSV |

---

## Tier D — infrastructure (low CI value; ignore unless a specific question needs it)

BCB Selic operations, STR/SPI settlement flows, títulos públicos auction
results, cédulas/moedas em circulação. Market-plumbing data, not
competitive signal.

---

## Intermediary/participant registries (entity resolution support)

CVM publishes cadastral data (refreshed last business day) for regulated
participants — useful for resolving who a competitor *is* and their role:
- Participantes Intermediários (brokers, banks, distributors)
- Coordenadores de Ofertas, Auditores Independentes, Agentes Fiduciários
- Consultores de Valores Mobiliários (incl. PLDFT/Compliance officers named)
- Plataformas de Crowdfunding: Informações Cadastrais

Use these to map a competitor's advisors, auditors, and offering
coordinators — relationship-graph enrichment, not a standalone signal.

---

## Source coverage (regenerated 2026-09-19)

48 ingester modules live in `src/ingest/`. They no longer all run in one place, so
"Lambda digest" is no longer a yes/no question — the column below is **which pipeline
actually invokes the module**. Generated by inspecting imports, the CDK handlers in
`infra/`, and the deployed Lambda environment, not by hand.

**Gate column:** `on` / `off` is the *effective* state in the deployed ingest Lambda —
the env var when set, otherwise the module's own default. A source that is `off` produces
no rows; do not describe it as a live source in the product or in docs.

### Ingest Lambda — structured branch (`lambda_port`, `mode=structured`)

| Source | Module | Gate (effective) | Notes |
|---|---|---|---|
| BCB normativos | `bcb_normativos.py` | on | rule changes; `detect_new` |
| BCB Pix DICT keys | `bcb_pix.py` | on | `detect_moves`; also holds `fetch_spi` (CLI) |
| BCB autorizações / institutions | `bcb_autorizacoes.py` | on | `detect_new` (seeded) |
| BCB juros médios | `bcb_juros.py` | on | `detect_moves` |
| BCB IF.data | `bcb_ifdata.py` | on | snapshot; market share + system asset base (#75) |
| BCB reclamações | `bcb_reclamacoes.py` | on | **the reputation store** (#31) |
| BCB macro (Selic / Focus) | `bcb_macro.py` | on | `ONCA_MACRO` default-on; macro strip + Copom anchor |
| BCB soundness (capital) | `bcb_soundness.py` | on | also has its own monthly Lambda — see below |
| CVM funds (RCVM 175) | `cvm_fundos.py` | on | `detect_new` |
| CVM ofertas distribuição | `cvm_ofertas.py` | on | `detect_new` (seeded) |
| CGIBS (IBS committee) | `cgibs.py` | on | resolutions + notices; `detect_new` (seeded), #434 |
| CVM Informe Diário | `cvm_inf_diario.py` | on | `detect_moves` (PL) |
| CVM FIAGRO | `cvm_fiagro.py` | on | agri-funds vertical |
| CVM FII | `cvm_fii.py` | on | real-estate funds |
| CVM IPE / fatos relevantes | `cvm_ipe.py` | on | structured identity for listed issuers |
| CVM financials (DFP + ITR) | `cvm_financials.py` | moved | #145: now `CvmStatementsTask` on the **monthly** `OncaFinancialsPipeline`, not this handler. See the monthly table below |
| CVM participantes | `cvm_participantes.py` | **off** | `ONCA_INGEST_CVM_PARTICIPANTES` default-off |
| SEC EDGAR | `sec_filings.py` | on | US-listed BR fintechs; `detect_new` (seeded) |
| DOU (Diário Oficial) | `dou.py` | on | prose body; free-text entity resolution |
| SUSEP entidades | `susep_entidades.py` | on | `ONCA_INGEST_SUSEP=true` |
| PREVIC EFPC | `previc_efpc.py` | on | `ONCA_INGEST_PREVIC=true` |
| SPA apostas | `spa_apostas.py` | on | `ONCA_INGEST_SPA=true` |
| CEIS / CNEP sanctions | `ceis_cnep.py` | on | registry `default_on=True` (#60) |
| CADE antitrust | `cade.py` | on | registry `default_on=True` (#61) |
| PNCP contracts | `pncp_contratos.py` | **off** | registry `default_on=False` (#62) |
| DataJud | `datajud.py` | on | RJ/falência signal |
| Receita CNPJ enrich | `receita_cnpj.py` | on | `ONCA_RECEITA_ENRICH=true` |
| Receita bulk | `receita_bulk.py` | **off** | `ONCA_INGEST_RECEITA_BULK=false` (#104) |
| consumidor.gov.br | `consumidor_gov.py` | **off** | default-off **and source host is dead** (#63) |
| Reclame Aqui | `reclame_aqui.py` | **off** | built but parked — no authorized feed |
| Search expansion | `search_expansion.py` | on | `ONCA_SEARCH_EXPANSION=true` |

**Tax and accounting sources (#434).** Terms and robots.txt read on 2026-12-25, before connecting.
The industry `tax-accounting-tech` is ingested but not offered (`NOT_READY_INDUSTRIES`), and its items
take only the slots other industries leave free (`registry.NOT_OFFERED`).

| Source | Decision | Why |
|---|---|---|
| CGIBS (`cgibs.gov.br`) | **on** — `cgibs.py`, resolutions page + RSS | robots.txt `Allow: /`; its terms put no limit on access or reuse. Its own resolutions are published only there |
| Diário Oficial | **on** — `dou.py`, 4 phrases (`registry.INDUSTRY_TOPICS`) | same reader. Carries the RFB/CGIBS joint acts, CONFAZ, CGSN and CFC rules |
| Google News | **on** — 2 topic searches + one term per company | same reader |
| CONFAZ site | not connected | no terms of its own; its acts run in the Diário Oficial |
| CFC site | not connected | robots.txt allows, but its terms page was unavailable; its rules run in the Diário Oficial |
| JOTA | **denied** | terms forbid robots monitoring or copying content, and AI use; licence is non-commercial |
| Receita Federal (`www.gov.br`) | **denied** | the portal's terms forbid robots |
| Portal Contábeis | **denied** | robots.txt restricts AI crawlers |

### Ingest Lambda — news branch (`lambda_port`, `mode=news`)

| Source | Module | Gate (effective) | Notes |
|---|---|---|---|
| Trade press | `trade_press.py` | on | 19 outlet RSS feeds + Google News; 162 watchlist terms |

Word-boundary matching and per-entity `news_exclude` vetoes apply here (#135).

### `OncaFinancialsPipeline` — monthly, separate from the daily pipeline (ADR 022)

| Source | Module | Entry point | Notes |
|---|---|---|---|
| BCB soundness (Basileia) | `bcb_soundness.py` | `OncaFinancials` Lambda | prudential ingestion |
| BCB balancete (COSIF) | `bcb_balancete.py` | `OncaBalancete` Lambda | trajectory |
| BCB fundamentals | `bcb_fundamentals.py` | via `bcb_soundness` | ROE/ROA/efficiency |
| BCB inadimplência | `bcb_inadimplencia.py` | via `bcb_soundness` | NPL |
| BCB KM1 | `bcb_km1.py` | via `bcb_soundness` | LCR/NSFR from Pilar 3 KM1 |
| BCB resultados | `bcb_resultados.py` | via `bcb_balancete` | results releases |
| CVM statements (DFP + ITR) | `cvm_financials.py` | `OncaCvmStatements` Lambda | #145 — annual balance sheet + DRE, plus the latest quarter as an `interim` block |

The monthly COSIF file both modules read carries **doc 4010 and 4016**, and only 4010 has
the result accounts (groups 7 receitas / 8 despesas) — they are downloaded and currently
discarded. It also carries 169 institutions against 69 resolved. See ADR 028, #146, #149.

| Pilar 3 | `pilar3.py` | via `financial_tone` | risk-report text corpus |

`src/synth/financial_tone.py` (`OncaFinancialTone`) scores that corpus with
**FinBERT-PT-BR** on a SageMaker **serverless** endpoint (`onca-finbert-ptbr`). Tone is
`corpus="pilar3"` only where real risk-report text exists; otherwise
`corpus="solvency_facts"`, a deterministic paraphrase of the stored numbers — the UI
distinguishes the two and must keep doing so.

### `OncaGdeltBridgeStack` — daily 07:00 UTC, its own Lambdas

| Source | Module | Entry point | Notes |
|---|---|---|---|
| GDELT macro themes | `gdelt_macro.py` | `gdelt_macro_handler.handler` | Fed/rates/forex/funds backdrop (#137) |
| GDELT WIF bridge | `gdelt_bridge.py` | `gdelt_bridge.handler` | AWS→GCP BigQuery smoke test (#136) |

Entity-less by design: the macro slice is a **backdrop** lens, never an entity attribution.

### Invoked outside the ingest Lambda

| Source | Module | Invoked by | Notes |
|---|---|---|---|
| Watchlist QSA | `watchlist_qsa.py` | own Lambda + `synth/operatives` | person-graph / control network; also persists `capital_social` (#143) |
| Capital social | `capital_social.py` | `watchlist_qsa`, `feed_builder` | diff + materiality over the registry's capital field; no fetch of its own (#143) |
| BCB consórcio | `bcb_consorcio.py` | `reg_coverage`, `entity_discovery`, `executive` | 93 entities (#46) |
| ESG / ISE B3 | `esg_ise_b3.py` | `entity_registry`, `product_intel` | ESG attrs (#30) |
| Reg coverage map | `reg_coverage.py` | `feed_builder`, `entity_discovery`, `executive` | CVM/BCB segment roster (#2) |
| Reg documents | `reg_documents.py` | `synth/regulatory`, `synth/reg_diff` | reg_change parsing (#28) |

These are **not** ingest-Lambda sources; they are libraries the synth/feed-build side calls.
They appear in `src/ingest/` for historical reasons, which is why a naive module count
overstates how many sources the daily pipeline actually pulls.

### Removed

`bcb_spi.py` was deleted 2026-09-19 (#141). It was imported by nothing, had no tests, and
was built against `MovimentacoesContaPI` — an EntitySet the SPI OData service does not
have (`HTTP 400: Cannot find EntitySet ... with name 'MovimentacoesContaPI'`). Its
`by_institution()` / `watchlist_ispb` premise described a per-ISPB breakdown BCB has never
published, so it could not have been wired up. The live SPI path is `bcb_pix.fetch_spi`
(aggregate, CLI/inspect only), and the Tier A note above — "aggregate settlement; **not
per-ISPB**" — was correct all along.

### Local `run.py`

`run.py` predates most of the above and exercises only 8 of them — `bcb_normativos`,
`bcb_pix`, `bcb_autorizacoes`, `bcb_juros`, `cvm_fundos`, `cvm_ofertas`, `cvm_inf_diario`,
`sec_filings`.
It is a local smoke-runner, **not** a mirror of the deployed pipeline — do not read it as
a coverage statement.

Ingest Lambda env (from `config/watchlist.yaml` via CDK):
`ONCA_LOOKBACK_DAYS`, `ONCA_COMPETITORS`, `ONCA_COMPETITOR_ISPB`,
`ONCA_PIX_MOVE_THRESHOLD_PCT` (default 15), `ONCA_JUROS_COMPETITORS`,
`ONCA_JUROS_MODALITIES`, `ONCA_JUROS_USE_DEFAULT_MODALITIES`,
`ONCA_JUROS_MOVE_THRESHOLD_PCT` (default 10), plus the per-source gates above and
state/digest/raw/KB ids.

---

## Build priority (recommended order)

1. ~~**Pix statistics**~~ — DONE + **live-aligned** (`ChavesPix` DICT keys).
2. ~~**Autorizações**~~ — DONE + **live-aligned**
   (`Instituicoes_em_funcionamento`; first-run seed).
3. ~~**Juros médios**~~ — DONE + **live-aligned** (`TaxasJurosDiariaPorInicioPeriodo`).
4. ~~**CVM Ofertas de Distribuição**~~ — DONE + **live-aligned** (`oferta_resolucao_160.csv`).
5. ~~**CVM Informe Diário**~~ — DONE (`registro_fundo_classe` join + PL moves).
6. ~~**SEC on Lambda**~~ — DONE (real User-Agent + seed; tickers in watchlist).

Already implemented: IF.data (market share), cad_fi (fund launches),
BCB normativos (rule changes).

## Implementation notes

- Prefer live `inspect` over catalog docs — several catalog resource names
  (`TransacoesPix`, plain `EntidadesSupervisionadas`) do not work as
  plain EntitySets.
- Olinda **FunctionImports** need typed parameters (e.g. `ChavesPix(Data=)`);
  calling them as EntitySets returns `400 The URI is malformed`.
- CVM bulk files: latin-1 encoding, `;` delimiter, many ZIP-compressed.
- Respect the BCB daily-series volume limit — prefer monthly aggregates.
- Every ingested record keeps a source URL for the citation trail where the
  upstream provides one.
- Surface data-as-of dates in the product rather than implying freshness a
  quarterly/monthly feed lacks.
