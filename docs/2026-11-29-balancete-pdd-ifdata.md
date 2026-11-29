# Balancete PDD: the new COSIF chart has no provision stock (2026-11-29)

Found while building #397 M1. Fix in `src/ingest/bcb_balancete.py`.

## Finding

Under the old chart (up to 2024-12), the live store read `pdd` from account 16900008,
"(-) provisões para operações de crédito" (BB: R$ 58.7 bn in 2024-12). The CMN Res. 4.966
chart (from 2025-01) has no such stock at any level that BCB publishes:

- **Bulk files.** In 2025-01 and 2026-06, none of the 169–174 banks reports a 169… account.
  Group 16 sums sub-accounts that are already net. BB 2026-06: `1600000007` = 885.14 bn =
  IF.data gross 981.55 − expected loss 96.41.
- **Per-institution files** (`individualizados/{ym}/4010/…`). BB 202506 has 663 rows and no
  provision under group 16 either.
- **The accounts we were reading.** `1899600005` + `1899900004` are provisions on *other
  receivables* (payment transactions + outros créditos): BB 2026-06 = R$ 6.65 bn. This is what the
  live `pdd` line had held since 2025.
- **IF.data does carry the stock.** Relatório 2 (Ativo), `TipoInstituicao=3` (individual,
  CodInst = CNPJ root):
  - "Operações de Crédito → Perda Esperada (e2)" is the sum of deep 10-digit sub-accounts
    (`1611001404` …) that the balancete files don't publish.
  - Up to 2024-12 the same report has "Provisão sobre Operações de Crédito (d2)" = `[16900008]`.

| R$ bn | 2024-12 (d2) | 2025-03 (e2) | 2025-06 | 2025-12 | 2026-06 |
|---|---|---|---|---|---|
| BB | 58.74 | 74.35 | 80.70 | 90.08 | 96.41 |
| Caixa | 48.91 | 51.86 | 54.66 | 61.14 | 67.54 |
| Itaú | 23.32 | 21.67 | 21.41 | 22.46 | 24.31 |
| Bradesco | 39.52 | 39.19 | 39.20 | 37.83 | 37.67 |

The 2024-12 → 2025-03 move (BB +27%) is the switch from incurred to expected loss, so it is a
**series break**, not deterioration.

## Fix

- The monthly point keeps the other-receivables sum under its own name, `pdd_outros_creditos`.
- `pdd` is now the IF.data quarterly stock, in `records[eid].pdd_stock[]`
  (`quarter, pdd, carteira_bruta, def`), keyed on the record's `cnpj`. `def` is
  `cosif_16900008` or `res4966_perda_esperada`.
- `trajectory()` computes the change only between consecutive quarters with the same `def`:
  - `pdd_qoq_pct` is the published change;
  - `pdd_mom_pct` is its compounded monthly equivalent, so the CRO's 5%/month threshold keeps
    its meaning;
  - across the break it sets `pdd_break`.
- A materiality guard sets `pdd_guarded` with one of these reasons:
  - `sem_carteira` (no gross credit book);
  - `cobertura_implausivel` (coverage > 100%);
  - `carteira_pequena` (gross book < R$ 1 bn);
  - `base_pequena` (previous stock < R$ 10 mn).

  The dry run showed +1,098% on a R$ 30 mn book.
- The run is a no-op only when neither a new month nor a new IF.data quarter is out.
- `prudential_history.parse_cosif` (board episodes) no longer splices the new-chart 1899…
  accounts onto 16900008.

## Correcting the stored points (append-only store)

The Lambda event `{"repair_pdd": {"quarters": [...], "apply": false}}` is a dry run unless
`apply` is literally `true`. On apply, it backs up the index once to
`backups/balancete/pdd-ifdata-397/index.json` (never overwritten), then publishes. It is
idempotent.

The local dry run on 2026-11-29 (quarters 202412–202606) proposed 1,282 changes:

- 115 renames, one per stored `pdd` point;
- 147 CNPJs set. Today's resolver gives the CNPJ first; otherwise the latest month's institution
  whose name exactly matches the stored name;
- 1,020 quarter points added.

Effect on the CRO board: the live "XP: PDD +6.5% no mês" warning (other receivables) goes away.
XP's credit stock is +1.0% q/q. One material warning remains: Digio, R$ 0.97 → 1.34 bn on a
R$ 19 bn book, +38% q/q.

Unrelated, seen while checking the dry run: the stored 2026-06 points for `bb` and `c6` hold
another institution's lines (BB's point carries UBS BB BI's equity). That is the pre-#149 name
spray, and this fix does not repair it.
