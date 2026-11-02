# Reading documents

Supplier invoices, marketplace fee and rate cards and BOM sheets arrive as PDFs, Word files, Excel files and
scans. `workforce/documents.py` turns them into **candidate rows**. A candidate is not data: nothing it holds is
used until a person has confirmed or corrected it. This keeps the platform's core rule: the AI is never the
source of truth.

## How a document flows

```
inbox ──► extract(path, fields, call=...) ──► quarantine, status pending_confirmation ──► person confirms or corrects ──► used
              │                                     (integrator's table and screen)
              ├─ tables first: docx, xlsx, PDF column alignment, OCR     code parses every value
              └─ only if no table has the expected headings: AI copies   code checks every value is printed in the document
```

1. **Inbox.** The file is stored; `file_hash(path)` (also in the summary as `file_hash`) lets the integrator refuse
   a document that was already processed.
2. **Extract.** `extract` returns `(candidates, summary)`, or raises `DocumentError`, whose message is safe to show
   to the person who uploaded the file.
3. **Pending confirmation.** Each candidate is stored with `values`, `raw`, `page`, `method`, `source`, `table`, `row`
   and `problems` (`dataclasses.asdict(candidate)` gives JSON-ready data). `summary["problems"]` holds
   document-level notes and must be shown too: total rows that were skipped, totals that disagree with the items,
   rows the AI invented, pages that could not be read.
4. **Confirm.** The screen shows the document page beside `raw` and `values`, with `problems` next to each row. A
   `None` value means "not read" and the person types it; it never means zero.
5. **Used.** Only confirmed rows reach the trusted tables. `documents.py` writes nothing to the database.

## What each method can and cannot do

| Source | Read with | Good at | Cannot do |
|---|---|---|---|
| **DOCX** (`source: docx`) | stdlib zipfile + XML | Real `<w:tbl>` tables, including merged cells and tables nested in a layout table; paragraphs, headers and footers as text | Text boxes, pictures of tables, tracked-change history, old `.doc` files |
| **XLSX** (`source: xlsx`) | stdlib zipfile + XML | Every sheet as a table (one "page" per sheet); shared strings; date-formatted cells become ISO dates | Formulas that were never calculated and saved (no cached value means a blank cell); pictures; old `.xls`; cell values appear unformatted, so `raw` may show `4500` where Excel displays `4,500.00` |
| **PDF with a text layer** (`source: pdf-layout`) | `pdftotext -layout`, then column alignment | Tables with clear gaps between columns, right-aligned numbers, blank cells, wrapped descriptions, tables continuing on the next page | Columns only one space apart (they join into one cell, which then fails to parse and is flagged); text wrapped *above* its row; rotated pages |
| **Scan or PDF page with no text layer** (`source: ocr`) | `tesseract` word boxes (pages rendered by `pdftoppm` at 300 dpi), then the same column alignment | Clean, straight, printed English tables | Handwriting, stamps across figures, skewed or dark photos, Hindi (needs the `tesseract-ocr-hin` language pack and code changes). A digit can be misread as another valid digit, so low-confidence words are flagged, but **a confident misread is not detectable: a person must compare OCR numbers with the scan** |
| **AI** (`method: "ai"`, `source: ai`) | `call` you supply, only when no table matches | Documents with no table: letters, fee schedules written as sentences, odd layouts | Trusted values. It may only copy; see below |

### Table rules (`match_tables`)

- A heading row names at least two requested fields (one if only one is asked for). Names match ignoring case,
  spacing, punctuation and units: `Rate (₹)`, `rate`, `Rate (in Rs.)` are the same; so are `Invoice No.`,
  `Invoice Number` and `Invoice #`. Matching is exact on those words, so `Amount` does not match `Amount before tax`:
  list each spelling a supplier uses in `aliases`.
- If the request has numeric fields, at least one must be a column, so a key-value box (`Invoice No | X | Supplier | Y`)
  is not mistaken for line items. Two-line headings (`Unit` over `Price`) are understood.
- Numbers: `1,23,456.50`, `₹ 4,500`, `Rs. 4,500/-`, `(12)` (negative), `-12`, `18%` (gives 18). European `1.234,50` and
  `12 pcs` are refused: the value becomes `None` with a problem, and `raw` keeps the text.
- Dates are **day-first** (`01/04/2026` is 1 April), also `01-04-26`, `01-Apr-2026`, `1 April 2026`, ISO. Set `format` on a
  field for anything else. The result is an ISO date string.
- Rows starting with a total word (total, sub total, grand total, CGST/SGST/IGST, GST, round off, net amount, amount in
  words, add:, less:, carried forward...) are skipped and listed in `summary["problems"]`. An item really named
  `GST-free cotton` would be skipped too, and shows up in that list. If a total row disagrees with the sum of the items
  above it, that is reported as well.
- A later page's table with no headings but the same columns continues the table, with a problem on each row.
- Fields printed once for the document (`Invoice No: INV-7`, `Dated: 12-Apr-2026`) that have no column are filled from
  the text when the label starts a cell, with a problem saying so. Add the label as an alias: `Tax Invoice No` is not
  found through the alias `Invoice No`, deliberately, so that `Date` does not pick up `Due Date`.

### AI rules (`ai_extract`)

The AI returns text; code parses it. Each value is checked against the page text:

| Value | Check | If not found |
|---|---|---|
| Number | Same value printed as a standalone number (`4500`, `4,500.00` and `₹ 4,500` are equal). Digits inside codes and dates do not count: `2024` in `INV-2024-001` proves nothing | Value is `None`, problem recorded |
| Date | The same calendar date is printed, in any supported format | Value is `None`, problem recorded |
| Text containing digits (codes) | Printed, ignoring case and spaces | Value is `None`, problem recorded |
| Text without digits (names) | Printed, ignoring case and spaces | Kept, problem recorded (wording and OCR vary) |
| Yes/no | Cannot be checked | Kept, problem recorded |

A row is dropped, and listed in `summary["problems"]`, when none of its required fields is in the document, when none
of its values is, or when it gives numbers and none of them is. A number being printed somewhere in the document does not prove
it belongs to that row or that column; that is what the person confirming is for. Document text is sent to the AI
provider, including anything sensitive printed in it; `sensitive` fields are only left out of what is requested.

## Field specs

`fields` maps a field name to a spec. `tenancy.FieldSpec` objects are also accepted.

| Key | Meaning |
|---|---|
| `type` | `string` (default), `integer`, `number`, `date`, `boolean`. Values come back as `str`, `int`, `float`, ISO date `str`, `bool` |
| `column` | Header text in the document, as in tenant packs |
| `aliases` | Other header texts and labels: `Qty`, `Rate`, `Amount` |
| `required` | A missing or empty value is a problem on the row, and the AI's rows are judged on these fields |
| `format` | `strptime` format for a date that is not day-first |
| `sensitive` | Never requested from the AI |
| `description` | Optional hint for the AI |

### Supplier invoice

```python
INVOICE = {
    "voucher_id":     {"type": "string", "aliases": ["Voucher", "Voucher No"]},
    "invoice_number": {"type": "string", "required": True, "aliases": ["Invoice No", "Tax Invoice No", "Inv No", "Bill No"]},
    "supplier":       {"type": "string", "required": True, "aliases": ["Vendor", "Party", "Party Name", "Sold By"]},
    "po_number":      {"type": "string", "aliases": ["PO No", "P.O. No", "Purchase Order", "Buyer's Order No"]},
    "material_code":  {"type": "string", "required": True, "aliases": ["Item Code", "Material", "SKU", "Description of Goods"]},
    "quantity":       {"type": "number", "required": True, "aliases": ["Qty", "Qty."]},
    "unit_price":     {"type": "number", "required": True, "aliases": ["Rate", "Price"]},
    "total_amount":   {"type": "number", "aliases": ["Amount", "Line Total", "Value"]},
    "invoice_date":   {"type": "date",   "aliases": ["Date", "Dated", "Bill Date"]},
}
```

### Marketplace fee card

```python
FEE_CARD = {
    "channel":        {"type": "string", "required": True, "aliases": ["Marketplace", "Platform"]},
    "category":       {"type": "string", "required": True, "aliases": ["Product Category", "Sub Category"]},
    "fee_percent":    {"type": "number", "required": True, "aliases": ["Commission %", "Commission", "Referral Fee %"]},
    "fixed_fee":      {"type": "number", "aliases": ["Closing Fee", "Fixed Closing Fee"]},
    "effective_from": {"type": "date",   "aliases": ["Valid From", "Effective Date", "From"]},
}
```

## Calling it

```python
from workforce import documents
from workforce.llm import LLM

llm = LLM.load(db, cfg)
call = None if llm.unavailable_reason(db, "strong") else documents.llm_call(db, llm, work_id=None, employee="accounts")
try:
    candidates, summary = documents.extract(path, INVOICE, call=call)
except documents.DocumentError as e:
    ...  # show str(e) to the uploader
```

`llm_call` commits the session before the model call and sends `documents.AI_SYSTEM` and `documents.ai_schema(fields)`.
Errors from the model (`LLMRetryable`, `LLMRefused`, `LLMUnavailable`) are not caught by `extract`; handle them as the
caller's retry policy requires. Pass `tier` directly: `AiConfig.tier_for` does not know the `document` task.

## Safety

- File type comes from the file's first bytes, never its name. Nothing in a document is executed: Office macros
  are ignored, XML with a DTD or entity declaration is refused, external tools run with no shell, no stdin, absolute
  paths, a timeout and without the application's secrets in their environment.
- Limits: 25 MB (`WORKFORCE_DOCUMENT_MAX_MB`), 50 pages or sheets (`WORKFORCE_DOCUMENT_MAX_PAGES`), 120 seconds per
  tool run (`WORKFORCE_DOCUMENT_TOOL_TIMEOUT`), 200 MB unpacked for Office files, 20,000 rows per sheet; `extract`
  also takes `max_bytes` and `max_pages`. Multi-page TIFF page counts are known only after OCR, so the time limit
  bounds them. PNG dimensions are checked before OCR; other image formats rely on the time limit.
- Encrypted PDFs are refused with a message asking for an unprotected copy, including those that open without a
  password but restrict printing or copying.
- Temporary files live in a temporary directory that is removed after each read.

## Host requirements

`pdftotext`, `pdftoppm`, `pdfinfo` (package `poppler-utils`) and `tesseract` (`tesseract-ocr`, `tesseract-ocr-eng`) are
installed by the `Dockerfile`. Without them DOCX and XLSX still work, and PDFs and scans raise a `DocumentError` naming
the missing program. `pdfinfo` is optional: without it the page count comes from the file's structure.
