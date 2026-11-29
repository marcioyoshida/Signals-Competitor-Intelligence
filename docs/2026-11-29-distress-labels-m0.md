# #397 M0: distress positives for an early-warning model (go/no-go)

Built 2026-11-29 by `scripts/build_distress_labels.py` (`src/ingest/distress_labels.py`).
Every row of [the table](2026-11-29-distress-labels-m0.json) cites the decree act and the BCB
register page. The register's people (controllers, former administrators, liquidators) are
dropped when it is parsed.

## Sources

- **Labels:** the BCB resolution-regime register, all 827 regimes (800 closed, 27
  active). Each regime's detail gives the type, the start date, the CNPJ and the decree act.
  - Positives are liquidação extrajudicial, intervenção and RAET.
  - Regimes on one CNPJ within 24 months (an intervention, then the liquidation) are one event.
- **Registry exits are not labels.** An exit carries no cause, and the ones seen were
  cooperative mergers (#361). A unit test keeps them out.
- **RJ and falência add nothing.** Lei 11.101/2005 art. 2 excludes financial institutions from
  judicial recovery and bankruptcy; they are resolved under Lei 6.024/1974, which is the register
  above. The live distress store (`distress/index.json`) starts in 2026-10, and its financial
  groups (Master, Will) are already in the register.
- **COSIF history:** an event counts only if its CNPJ files a monthly balancete in the 12 months
  before it. This was checked on the June and December bulk files, 2009 to 2026.
  - The bank file is `cosif/Bancos/{YYYYMM}BANCOS.ZIP` up to 2022-11 and `.csv.zip` after.
    Files go back to 1995.
  - The non-bank file is `cosif/Sociedades/…SOCIEDADES…`.
  - Cooperatives and consortium administrators are in neither file.

## Counts (events since 2010-01-01)

| Scope | Institution events | Independent episodes |
|---|---|---|
| All register events | 117 | — |
| Any COSIF history (bank or non-bank file) | 70 | 44 |
| Credit institutions with COSIF (banks, financeiras, SCD, SCM, hipotecárias, SCI) | 29 | 22 |
| **Banks in the bank file (the #397 M1 scope)** | **16** | **10** |

**Independent episodes.** Same-day decrees, and decrees on the same name root within 24 months,
count once.
- Rural's four banks were liquidated together on 2013-08-02.
- Banco Master, Master de Investimento and Letsbank were decreed on 2025-11-18. Master Múltiplo
  followed on 2026-03-17.
- A model would see each group as one failure.

**The rest of the 117:**
- 47 have no COSIF history: 23 consortium administrators, 13 credit cooperatives, 8 "outras
  empresas" and 3 brokers.
- 41 have COSIF history but no loan book: brokers, securities dealers, FX houses and payment
  institutions. Their failures are mostly fraud and operational, not credit.

## Decision: NO-GO for the bank model as specified

The go rule is **at least 30 positive institution-events with COSIF history**.
- Read literally across every file, it passes: 70 events, 44 episodes.
- That pass depends on brokers, securities dealers, FX houses and payment firms, which have no
  loan book.
- In the scope the ticket builds (banks, the bank file) there are **16 events and 10 independent
  episodes**.
- Widening to every credit institution gives 29 events and 22 episodes. That is still under 30, and 6 of
  those episodes fall in 2025–26.

**Why the M2 bar can't be measured.**
- Recall in the top 5% on held-out years, with 10 bank episodes: a measured 0.5 has a 95% Wilson
  interval of 0.24–0.76.
- With 22 credit-institution episodes it is 0.31–0.69.
- A leave-years-out split leaves most test years with zero or one positive. Banks have no
  episode in 9 of the 16 years from 2010 to 2025 (2010, 2014, 2017 and 2019–2024).
  Credit institutions have none in 2010, 2017, 2019, 2022 or 2024.
- So PR-AUC ≥ 3× the base rate and the Basileia-only comparison cannot be told apart from noise.

**What would change the answer:**
- Add pre-2010 history. The bank file reaches 1995, and the register lists 58 bank events (38
  episodes) from 1994 to 2002, the years of the Real plan, PROER and the regional state banks. But the COSIF plan,
  the prudential rules and the business models differ, so that is a different model.
- Re-measure when the 2025–26 wave has 12 months of aftermath, or count non-bank credit
  institutions and cooperatives once their balancete family is found.

## Bank episodes (bank file)

| Episode | Date | Institutions (segment) | First regime and act |
|---|---|---|---|
| 1 | 2011-04-28 | BANCO MORADA S.A (Banco Múltiplo) | Intervenção: [Ato do Presidente Nº 1185, de 28/04/2011](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=1900) |
| 2 | 2012-06-04 | BANCO CRUZEIRO DO SUL S.A. (Banco Múltiplo) | RAET: [Ato do Presidente Nº 1217, de 04/06/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2060) |
| 3 | 2012-09-14 | BANCO PROSPER S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1235, de 14/09/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2082) |
| 4 | 2012-10-19 | BANCO BVA S.A. (Banco Múltiplo) | Intervenção: [Ato do Presidente Nº 1238, de 19/10/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2120) |
| 5 | 2013-08-02 | BANCO SIMPLES S.A. (Banco Múltiplo); BANCO RURAL DE INVESTIMENTOS S/A (Banco de Investimento); BANCO MAIS S.A. (Banco Múltiplo); BANCO RURAL S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1259, de 02/08/2013](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2203) |
| 6 | 2015-08-13 | BANCO BRJ S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1296, de 13/08/2015](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100100) |
| 7 | 2016-01-08 | BANCO AZTECA DO BRASIL S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1319, de 08/01/2016](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100146) |
| 8 | 2018-05-04 | BANCO NEON S.A. (Banco Comercial) | Liquidação extrajudicial: [Ato do Presidente Nº 1336, de 04/05/2018](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100260) |
| 9 | 2025-11-18 | BANCO MASTER DE INVESTIMENTO S.A. (Banco de Investimento); BANCO MASTER S/A (Banco Comercial); BANCO LETSBANK S.A. (Banco Múltiplo); BANCO MASTER MÚLTIPLO S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1.371, de 18/11/2025](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100541) |
| 10 | 2026-02-18 | BANCO PLENO S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1377, de 18/02/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100580) |

## Credit-institution episodes (bank or non-bank file)

| Episode | Date | Institutions (segment) | First regime and act |
|---|---|---|---|
| 1 | 2011-04-28 | BANCO MORADA S.A (Banco Múltiplo) | Intervenção: [Ato do Presidente Nº 1185, de 28/04/2011](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=1900) |
| 2 | 2011-09-15 | OBOE CREDITO, FINANCIAMENTO E INVESTIMENTO S.A. (Sociedade de Crédito, Financiamento e Investimento) | Intervenção: [Ato do Presidente Nº 1201, de 15/09/2011](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=1963) |
| 3 | 2011-12-02 | RÓTULA S/A CRÉDITO, FINANCIAMENTO E INVESTIMENTOS (Sociedade de Crédito, Financiamento e Investimento) | Liquidação extrajudicial: [Ato do Presidente Nº 1210, de 02/12/2011](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2001) |
| 4 | 2012-06-04 | BANCO CRUZEIRO DO SUL S.A. (Banco Múltiplo) | RAET: [Ato do Presidente Nº 1217, de 04/06/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2060) |
| 5 | 2012-09-14 | BANCO PROSPER S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1235, de 14/09/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2082) |
| 6 | 2012-10-19 | BANCO BVA S.A. (Banco Múltiplo) | Intervenção: [Ato do Presidente Nº 1238, de 19/10/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2120) |
| 7 | 2013-01-17 | TERRA CIA DE CREDITO IMOBILIARIO (Sociedade de Crédito Imobiliário - Repassadora) | Liquidação extrajudicial: [Ato do Presidente Nº 1241, de 17/01/2013](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2141) |
| 8 | 2013-08-02 | BANCO SIMPLES S.A. (Banco Múltiplo); BANCO RURAL DE INVESTIMENTOS S/A (Banco de Investimento); BANCO MAIS S.A. (Banco Múltiplo); BANCO RURAL S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1259, de 02/08/2013](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2203) |
| 9 | 2014-07-25 | AJB CRED SOCIEDADE DE CRÉDITO AO MICROEMPREENDEDOR E À EMPRESA DE PEQUENO PORTE LTDA. (Sociedade de Crédito ao Microempreendedor) | Liquidação extrajudicial: [Ato do Presidente Nº 1274, de 25/07/2014](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100040) |
| 10 | 2015-08-13 | BANCO BRJ S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1296, de 13/08/2015](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100100) |
| 11 | 2016-01-08 | BANCO AZTECA DO BRASIL S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1319, de 08/01/2016](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100146) |
| 12 | 2018-05-04 | BANCO NEON S.A. (Banco Comercial) | Liquidação extrajudicial: [Ato do Presidente Nº 1336, de 04/05/2018](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100260) |
| 13 | 2018-05-22 | DOMUS COMPANHIA HIPOTECÁRIA (Companhia Hipotecária) | Liquidação extrajudicial: [Ato do Presidente Nº 1338, de 22/05/2018](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100262) |
| 14 | 2020-02-13 | DACASA FINANCEIRA S/A - SOCIEDADE DE CRÉDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | Liquidação extrajudicial: [Ato do Presidente Nº 1349, de 13/02/2020](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100360) |
| 15 | 2021-03-11 | CHB - COMPANHIA HIPOTECARIA BRASILEIRA (Companhia Hipotecária) | Liquidação extrajudicial: [Ato do Presidente Nº 1354, de 11/03/2021](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100400) |
| 16 | 2023-02-15 | PORTOCRED S.A. - CREDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento); BRK S.A. CRÉDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | Liquidação extrajudicial: [Ato do Presidente Nº 1360, de 15/02/2023](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100446) |
| 17 | 2025-11-18 | BANCO MASTER DE INVESTIMENTO S.A. (Banco de Investimento); BANCO MASTER S/A (Banco Comercial); BANCO LETSBANK S.A. (Banco Múltiplo); BANCO MASTER MÚLTIPLO S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1.371, de 18/11/2025](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100541) |
| 18 | 2026-01-21 | WILL FINANCEIRA S.A. CRÉDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | Liquidação extrajudicial: [Ato do Presidente Nº 1376, de 21/01/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100562) |
| 19 | 2026-02-18 | BANCO PLENO S.A. (Banco Múltiplo) | Liquidação extrajudicial: [Ato do Presidente Nº 1377, de 18/02/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100580) |
| 20 | 2026-03-11 | DANK SOCIEDADE DE CRÉDITO DIRETO S.A. (Sociedade de Crédito Direto) | Liquidação extrajudicial: [Ato do Presidente Nº 1379, de 11/03/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100600) |
| 21 | 2026-03-27 | OCTA SOCIEDADE DE CRÉDITO DIRETO S.A. (Sociedade de Crédito Direto) | Liquidação extrajudicial: [Ato do Presidente Nº 1.383, de 27/03/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100622) |
| 22 | 2026-08-14 | SIMPALA S.A. CRÉDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | Liquidação extrajudicial: [Ato do Presidente Nº 1.388, de 14/08/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100661) |
