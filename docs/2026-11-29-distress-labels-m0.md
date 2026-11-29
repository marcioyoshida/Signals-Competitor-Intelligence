# #397 M0: distress positives for an early-warning model (go/no-go)

Built 2026-11-29 by `scripts/build_distress_labels.py` (`src/ingest/distress_labels.py`).
Every row of [the table](2026-11-29-distress-labels-m0.json) cites the decree act and the BCB
register page. The register's people (controllers, former administrators, liquidators) are
dropped when it is parsed.

**Scope (owner, 2026-11-29): all lenders.** That is banks, non-bank credit institutions
(financeiras, SCD, SCM, hipotecárias, SCI) and credit cooperatives. A bank-only count was a
no-go (below). The owner widened the scope on that result.

## Sources

- **Labels:** the BCB resolution-regime register, all 827 regimes (800 closed, 27
  active).
  - Positives are liquidação extrajudicial, intervenção and RAET.
  - Regimes on one CNPJ within 24 months (an intervention, then the liquidation) are one event.
- **Registry exits are not labels.** An exit carries no cause, and the ones seen were
  cooperative mergers (#361). A unit test keeps them out.
- **RJ and falência add nothing.** Lei 11.101/2005 art. 2 excludes financial institutions from
  judicial recovery and bankruptcy; they are resolved under Lei 6.024/1974, which is the register
  above. The live distress store (`distress/index.json`) starts in 2026-10, and its financial
  groups are already in the register.
- **Balance-sheet (COSIF) history:** an event counts only if the institution filed a balancete in
  the 12 months before it. Three sources were checked:
  - the bank bulk file, `cosif/Bancos/{YYYYMM}BANCOS.ZIP` up to 2022-11 and `.csv.zip` after,
    going back to 1995;
  - the non-bank bulk file, `cosif/Sociedades/…SOCIEDADES…`;
  - for events missed by both, the **per-institution file**
    `www4.bcb.gov.br/fis/cosif/cont/balan/individualizados/{YYYYMM}/4010/{YYYYMM}-4010-{CNPJ}.ZIP`.
    It is the only source that covers credit cooperatives: no bulk file does. 11 of the 13
    failed cooperatives have one.

## Counts (events since 2010-01-01)

| Scope | Institution events | Independent episodes |
|---|---|---|
| All register events | 117 | — |
| Any balance-sheet history, every institution type | 97 | 85 |
| **Lenders: banks, non-bank credit institutions, credit cooperatives** | **40** | **34** |
| Banks and non-bank credit institutions | 29 | 23 |
| Banks in the bank file (the original #397 scope) | 16 | 10 |

**Independent episodes:**
- Decrees on the same name root within 24 months count once. Generic words such as
  "cooperativa", "crédito" and "rural" don't make a group.
- Same-day decrees on several banks also count once. Rural's four banks were liquidated on
  2013-08-02. Banco Master, Master de Investimento and Letsbank were decreed on 2025-11-18, and
  Master Múltiplo followed on 2026-03-17.
- Unrelated non-banks decreed in the same batch stay separate.
- Two of the 34 may still be tied to a group: Will Financeira (2026-01-21, a Master-group
  company) and Banco Pleno (2026-02-18). Even if both are folded in, the count is 32.

**Lender episodes:** 10 banks, 13 non-bank credit institutions and 11 cooperatives. Every year
from 2010 to 2025 has at least one, except 2010, 2019, 2022 and 2024. Eight episodes fall in
2025–26.

## Decision: GO for the lenders scope, NO-GO for banks alone

- **Lenders: GO.** 34 independent episodes, or 32 at worst, clear the bar of at least 30.
  - A measured recall of 0.5 in the top 5% has a 95% interval of 0.34–0.66.
  - That is wide, but the M2 bars can at least be told apart from chance.
- **Banks alone: NO-GO.** There are 10 episodes, so the same recall has an interval of 0.24–0.76, and
  9 of the 16 years from 2010 to 2025 have no bank failure.

**What M1 changes under this scope:**
- Cooperatives have no bulk file. Their history means one per-institution download per
  cooperative per month, against one bulk file per month for banks. That should be sampled
  (quarterly) and paced, as this count was.
- Bulk files before 2010-12 use the header `DATA;CNPJ;NOME INSTITUICAO;…`. Bulk files before
  2022-12 are `.ZIP`, and their account codes have 8 digits, against 10 in the pinned map of
  `bcb_balancete`.
- The model has to carry the institution type as a feature. A cooperative, a financeira and a
  multiple bank fail at very different base rates and sizes.

## Lender episodes

| Episode | Date | Institutions (segment) | Balance sheet | First regime and act |
|---|---|---|---|---|
| 1 | 2011-04-28 | BANCO MORADA S.A (Banco Múltiplo) | bank file | Intervenção: [Ato do Presidente Nº 1185, de 28/04/2011](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=1900) |
| 2 | 2011-09-15 | OBOE CREDITO, FINANCIAMENTO E INVESTIMENTO S.A. (Sociedade de Crédito, Financiamento e Investimento) | non-bank file | Intervenção: [Ato do Presidente Nº 1201, de 15/09/2011](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=1963) |
| 3 | 2011-12-02 | RÓTULA S/A CRÉDITO, FINANCIAMENTO E INVESTIMENTOS (Sociedade de Crédito, Financiamento e Investimento) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1210, de 02/12/2011](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2001) |
| 4 | 2012-03-15 | COOPERATIVA DE CRÉDITO RURAL DE RIO BONITO LTDA. (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1215, de 15/03/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2040) |
| 5 | 2012-06-04 | BANCO CRUZEIRO DO SUL S.A. (Banco Múltiplo) | bank file | RAET: [Ato do Presidente Nº 1217, de 04/06/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2060) |
| 6 | 2012-09-14 | BANCO PROSPER S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1235, de 14/09/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2082) |
| 7 | 2012-09-27 | COOPERATIVA DE ECONOMIA E CRÉDITO MÚTUO DOS TRABALHADORES METRO-FERROVIÁRIOS E AEROVIÁRIOS DE PORTO ALEGRE E REGIÃO (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1236, de 27/09/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2105) |
| 8 | 2012-10-19 | BANCO BVA S.A. (Banco Múltiplo) | bank file | Intervenção: [Ato do Presidente Nº 1238, de 19/10/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2120) |
| 9 | 2012-12-06 | COOPERATIVA DE CRÉDITO RURAL DO LITORAL VALE DO ITAJAÍ E NORTE CATARINENSE - CREDIALVES (Cooperativa de Crédito) | per-institution | Intervenção: [Ato do Presidente Nº 1240, de 06/12/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2140) |
| 10 | 2013-01-17 | TERRA CIA DE CREDITO IMOBILIARIO (Sociedade de Crédito Imobiliário - Repassadora) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1241, de 17/01/2013](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2141) |
| 11 | 2013-03-08 | UNÂNIME - COOPERATIVA DE ECONOMIA E CRÉDITO MÚTUO DOS SERVIDORES PÚBLICOS DO PODER EXECUTIVO DO ESTADO DO CEARÁ, NA REGIÃO METROPOLITANA DE FORTALEZA LTDA. (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1244, de 08/03/2013](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2180) |
| 12 | 2013-08-02 | BANCO SIMPLES S.A. (Banco Múltiplo); BANCO RURAL DE INVESTIMENTOS S/A (Banco de Investimento); BANCO MAIS S.A. (Banco Múltiplo); BANCO RURAL S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1259, de 02/08/2013](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2203) |
| 13 | 2013-10-24 | UNIVERSICRED COOPERATIVA DE ECONOMIA E CREDITO MUTUO DOS EMPREGADOS DA ASOEC - ASSOCIACAO SALGADO DE OLIVEIRA (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1262, de 24/10/2013](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2220) |
| 14 | 2014-07-25 | AJB CRED SOCIEDADE DE CRÉDITO AO MICROEMPREENDEDOR E À EMPRESA DE PEQUENO PORTE LTDA. (Sociedade de Crédito ao Microempreendedor) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1274, de 25/07/2014](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100040) |
| 15 | 2015-08-13 | BANCO BRJ S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1296, de 13/08/2015](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100100) |
| 16 | 2016-01-08 | BANCO AZTECA DO BRASIL S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1319, de 08/01/2016](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100146) |
| 17 | 2017-03-24 | COOPERATIVA DE CREDITO RURAL HORIZONTES NOVOS DE NOVO SARANDI-CREHNOR SARANDI (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1330, de 24/03/2017](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100180) |
| 18 | 2018-01-18 | COOPERATIVA DE CRÉDITO MÚTUO DOS SERVIDORES PÚBLICOS MUNICIPAIS DO MUNICÍPIO DE BAURU - CREDISERV (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1335, de 18/01/2018](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100240) |
| 19 | 2018-05-04 | BANCO NEON S.A. (Banco Comercial) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1336, de 04/05/2018](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100260) |
| 20 | 2018-05-22 | DOMUS COMPANHIA HIPOTECÁRIA (Companhia Hipotecária) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1338, de 22/05/2018](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100262) |
| 21 | 2018-09-05 | COOPERATIVA DE CRÉDITO RURAL CAZOLA - SICOOB CREDICAZOLA (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1339, de 05/09/2018](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100284) |
| 22 | 2020-02-13 | DACASA FINANCEIRA S/A - SOCIEDADE DE CRÉDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1349, de 13/02/2020](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100360) |
| 23 | 2021-03-11 | CHB - COMPANHIA HIPOTECARIA BRASILEIRA (Companhia Hipotecária) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1354, de 11/03/2021](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100400) |
| 24 | 2023-02-15 | PORTOCRED S.A. - CREDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1360, de 15/02/2023](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100446) |
| 25 | 2023-02-15 | COOPERATIVA DE ECONOMIA E CRÉDITO MÚTUO DOS SERVIDORES DA ADMINISTRAÇÃO PÚBLICA MUNICIPAL DE PORTO ALEGRE - MUNICRED (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1361, de 15/02/2023](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100447) |
| 26 | 2023-02-15 | BRK S.A. CRÉDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1359, de 15/02/2023](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100445) |
| 27 | 2025-11-18 | BANCO MASTER DE INVESTIMENTO S.A. (Banco de Investimento); BANCO MASTER S/A (Banco Comercial); BANCO LETSBANK S.A. (Banco Múltiplo); BANCO MASTER MÚLTIPLO S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1.371, de 18/11/2025](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100541) |
| 28 | 2026-01-21 | WILL FINANCEIRA S.A. CRÉDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1376, de 21/01/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100562) |
| 29 | 2026-02-18 | BANCO PLENO S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1377, de 18/02/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100580) |
| 30 | 2026-03-11 | DANK SOCIEDADE DE CRÉDITO DIRETO S.A. (Sociedade de Crédito Direto) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1379, de 11/03/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100600) |
| 31 | 2026-03-27 | OCTA SOCIEDADE DE CRÉDITO DIRETO S.A. (Sociedade de Crédito Direto) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1.383, de 27/03/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100622) |
| 32 | 2026-04-16 | COOPERATIVA DE CRÉDITO, POUPANÇA E SERVIÇOS FINANCEIROS (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1384, de 16/04/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100623) |
| 33 | 2026-08-14 | SIMPALA S.A. CRÉDITO, FINANCIAMENTO E INVESTIMENTO (Sociedade de Crédito, Financiamento e Investimento) | non-bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1.388, de 14/08/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100661) |
| 34 | 2026-10-16 | COOPERATIVA DE CRÉDITO MÚTUO DOS EMPREGADOS DO CENTRO UNIVERSITÁRIO NEWTON PAIVA LTDA. - CREDIPAIVA (Cooperativa de Crédito) | per-institution | Liquidação extrajudicial: [Ato do Presidente Nº 1391, de 16/10/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100664) |

## Bank episodes (original scope)

| Episode | Date | Institutions (segment) | Balance sheet | First regime and act |
|---|---|---|---|---|
| 1 | 2011-04-28 | BANCO MORADA S.A (Banco Múltiplo) | bank file | Intervenção: [Ato do Presidente Nº 1185, de 28/04/2011](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=1900) |
| 2 | 2012-06-04 | BANCO CRUZEIRO DO SUL S.A. (Banco Múltiplo) | bank file | RAET: [Ato do Presidente Nº 1217, de 04/06/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2060) |
| 3 | 2012-09-14 | BANCO PROSPER S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1235, de 14/09/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2082) |
| 4 | 2012-10-19 | BANCO BVA S.A. (Banco Múltiplo) | bank file | Intervenção: [Ato do Presidente Nº 1238, de 19/10/2012](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2120) |
| 5 | 2013-08-02 | BANCO SIMPLES S.A. (Banco Múltiplo); BANCO RURAL DE INVESTIMENTOS S/A (Banco de Investimento); BANCO MAIS S.A. (Banco Múltiplo); BANCO RURAL S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1259, de 02/08/2013](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=2203) |
| 6 | 2015-08-13 | BANCO BRJ S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1296, de 13/08/2015](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100100) |
| 7 | 2016-01-08 | BANCO AZTECA DO BRASIL S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1319, de 08/01/2016](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100146) |
| 8 | 2018-05-04 | BANCO NEON S.A. (Banco Comercial) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1336, de 04/05/2018](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100260) |
| 9 | 2025-11-18 | BANCO MASTER DE INVESTIMENTO S.A. (Banco de Investimento); BANCO MASTER S/A (Banco Comercial); BANCO LETSBANK S.A. (Banco Múltiplo); BANCO MASTER MÚLTIPLO S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1.371, de 18/11/2025](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100541) |
| 10 | 2026-02-18 | BANCO PLENO S.A. (Banco Múltiplo) | bank file | Liquidação extrajudicial: [Ato do Presidente Nº 1377, de 18/02/2026](https://www.bcb.gov.br/api/servico/sitebcb/Regesp_Internet/Detalhamento?identificador=100580) |
