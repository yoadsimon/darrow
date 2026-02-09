# Legal Data Consolidation

## About This Solution
This assessment was completed using Cursor. All code and approaches were reviewed, understood, and intentionally chosen. I can explain the reasoning behind each decision and look forward to discussing them in the interview.

## Quick Start

```bash
pip install -r requirements.txt
python consolidate.py
```

### Outputs

| File | Description |
|---|---|
| `consolidated_legal_data.csv` | 500-row merged table |
| `audit_log.csv` | Source tracking — which vendor supplied each value |
| `consolidated_legal_data.db` | SQLite database with both tables |

## Approach

The pipeline has three stages:

### 1. Load & Clean

- Read both CSVs, tag each row with its source (`"courtlisteners"` or `"westlaw"`).
- Normalize: strip whitespace, replace empty strings with `NaN`, parse dates, cast `case_length_days` to integer.
- Concatenate into a single DataFrame (1,402 rows total).

### 2. Reduce Duplicates Within Each Source

Both files contain duplicate `ddid` entries (CL has 9, WL has 393). Before merging across vendors, each `(ddid, source)` group is collapsed to a single row using the same column rules described below. This gives us exactly 1,000 rows (500 ddids × 2 sources).

### 3. Merge Across Sources

For each of the 500 `ddid` values, the single CL row and single WL row are merged using per-column rules:

| Column | Rule |
|---|---|
| `date_filed` | Earliest date |
| `date_terminated` | Latest date |
| `jurisdiction` | From the row with the latest `date_terminated` |
| `district` | Source rank: courtlisteners > westlaw > default |
| `case_name` | Source rank: westlaw > courtlisteners > default |
| `case_length_days` | Source rank: westlaw > courtlisteners > default |
| `court_id` | Source rank: courtlisteners > westlaw > default |
| `allegation` | Source rank: westlaw > default |
| `damages` | Source rank: westlaw > default |
| `case_type` | Special rules (see below) |

**case_type rules** (applied in order):
1. Prefer value equal to `"Other statutory damages"`.
2. Exclude values containing `"nos"` (case-insensitive).
3. Exclude values containing `"Contract"`.
4. If candidates remain, apply the default rule flow.
5. If all candidates were filtered out, fall back to the full unfiltered set and apply the default rule flow.

**Default rule flow** (used as fallback for any column when the specific rule doesn't resolve to a single answer):
1. Take the most common value (mode).
2. If tied, take the value from the row with the latest `date_terminated`.
3. If still tied, random pick (deterministic with seed 42).

### 4. Audit Table

Every column decision is logged as a `(ddid, column_name, source)` tuple, recording which vendor provided the final value. This is saved as `audit_log` in both CSV and SQLite.

## Design Decisions

1. **Pre-aggregation before cross-source merge.** Westlaw has up to 19 rows per `ddid` (differing in `date_terminated` and `case_length_days`). Collapsing within each source first reduces the cross-source merge to a clean 1-to-1 comparison, making the logic straightforward and auditable.

2. **case_type "nos" check is case-insensitive.** Westlaw values frequently contain uppercase `(NOS 442)` codes. The case-insensitive check ensures these are properly filtered regardless of formatting.

3. **case_type "Contract" check is case-sensitive.** This matches the exact capitalization from the assignment spec. Values like `{Contract Other}` and `{Contracts,...}` are both correctly caught.

4. **Fallback when all case_type candidates are filtered.** If both the "nos" and "Contract" filters eliminate every candidate, the code falls back to the original unfiltered set rather than producing a null value.

5. **Deterministic randomness.** The tiebreaker random selection uses `random.seed(42)` so the output is reproducible across runs.

6. **Source-rank is a simple preference list.** When the preferred source has a non-null value, it wins. Otherwise, we fall back to the next source, then to the default rule flow. This is easy to reason about and extend.

## Assumptions

- **`link` and `status` columns are omitted.** They appear in the output schema but are absent from both input CSVs. Per the assignment instructions ("You can ignore columns that are not provided in the CSVs"), they are excluded.
- **`district` is null for all records.** Neither vendor provides district data in the input files.
- **"Source rank" means: use the preferred source's value if it's non-null.** If the preferred source's value is null, try the next source. This is the natural interpretation of "Source Rank" followed by "Default".
- **All 500 ddids exist in both files.** The data has perfect overlap — no ddid is exclusive to one vendor.
- **Dates are in `YYYY-MM-DD` format** and are parsed accordingly.
- **The `case_type` rule for "Other statutory damages" refers to exact string equality**, not substring matching. No records in the current data match this value, but the rule is implemented for correctness.

## Project Structure

```
├── inputs/
│   ├── docket_cl.csv          # CourtListeners input (509 rows)
│   └── docket_wl.csv          # Westlaw input (893 rows)
├── consolidate.py             # Main consolidation script
├── requirements.txt           # Python dependencies
├── consolidated_legal_data.csv    # Output: merged data
├── consolidated_legal_data.db     # Output: SQLite database
├── audit_log.csv                  # Output: source audit trail
└── README.md
```
