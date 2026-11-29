# AO-INV-10: Public link + unit price (task 833da485)

Branch: `agent/corporal-qwen/833da485` (base `main` @ `70cdf6d`)

## Commits

| SHA | Subject |
|-----|---------|
| `8cb72e5` | AO-INV-10a: detail response carries the live public /pay link |
| `98ae1ab` | AO-INV-10b: stage_invoice_email reports failed staging as error |
| `fc6701e` | AO-INV-10c: print unit prices with sub-cent precision |

## Changes

### AO-INV-10a: live `public_url` in detail route
- `app/ar/invoicing.py`: added `live_public_token()` helper that derives the
  public token for a non-draft, non-paid, non-void invoice.
- `app/api/invoices.py`: `get_invoice_detail` now includes a live `public_url`
  field for invoices that have one, so the UI always points at the current
  `/pay` link.
- `web/lib/invoices.ts`: type documentation updated for `public_url`.
- `tests/smoke/test_invoice_detail_public_url.py`: 5 new offline tests covering
  draft/paid/void/sent states and the token round-trip.

### AO-INV-10b: `stage_invoice_email` reports failed staging as `error`
- `app/ar/invoice_brand/email_draft.py`: `stage_invoice_email` now returns
  `"error"` when the HTTP staging call returns >= 400 or the transport fails,
  instead of swallowing the failure.
- `web/lib/invoice-email-status.ts`: comments updated to reflect the new
  `"error"` status.
- `web/tests/invoice-issue.smoke.ts`: smoke test updated for the new status.
- `tests/smoke/test_invoice_brand_unit.py`: 2 new tests for the error path.

### AO-INV-10c: unit price with sub-cent precision
- `app/ar/invoice_brand/template.py`: added `_unit_price()` helper that prints
  unit prices with up to 4 decimals (no trailing zeros beyond 2). Template
  rendering now uses `_unit_price` for line item unit prices so that
  qty x unit matches the stored line amount without silent rounding.
- `tests/smoke/test_invoice_brand_unit.py`: 3 new tests:
  - `test_unit_price_keeps_sub_cent_precision_without_trailing_zeros`
  - `test_invoice_html_unit_price_prints_3_x_03333_without_rounding`
  - `test_invoice_html_printed_lines_add_up_to_the_printed_total`

## Verification

- `pytest tests/smoke/test_invoice_detail_public_url.py tests/smoke/test_invoice_brand_unit.py` : 28 passed
- `ruff check` on all touched files: clean
- `tsx web/tests/invoice-issue.smoke.ts` : OK
- `tsc --noEmit -p web/tsconfig.json` : clean
- `make test-fast`: all non-IRS-form tests pass; 55 pre-existing failures in
  `tests/smoke/test_f*_fill.py` are caused by missing `data/irs_forms/*.pdf`
  files and are unrelated to this change.

## Files changed

```
app/api/invoices.py                           |  65 ++++++--
app/ar/invoice_brand/email_draft.py           |  12 +-
app/ar/invoice_brand/template.py              |  29 +++-
app/ar/invoicing.py                           |  37 +++++
tests/smoke/test_invoice_brand_unit.py        | 171 ++++++++++++++++++-
tests/smoke/test_invoice_detail_public_url.py | 227 ++++++++++++++++++++++++++
web/lib/invoice-email-status.ts               |  16 +-
web/lib/invoices.ts                           |   3 +
web/tests/invoice-issue.smoke.ts              |  13 +-
```
