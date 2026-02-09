"""
Legal Data Consolidation
========================
Merges docket data from CourtListeners (CL) and Westlaw (WL) into a single
consolidated table, applying column-specific priority rules and producing an
audit trail that records which source contributed each value.

Usage:
    python consolidate.py
"""

import logging
import random
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Optional

import pandas as pd

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
INPUT_DIR = Path("inputs")
CL_FILE = INPUT_DIR / "docket_cl.csv"
WL_FILE = INPUT_DIR / "docket_wl.csv"

OUTPUT_DIR = Path("output")
OUTPUT_CSV = OUTPUT_DIR / "consolidated_legal_data.csv"
AUDIT_CSV = OUTPUT_DIR / "audit_log.csv"
OUTPUT_DB = OUTPUT_DIR / "consolidated_legal_data.db"

RANDOM_SEED = 42

OUTPUT_COLUMNS = [
    "ddid",
    "date_filed",
    "date_terminated",
    "jurisdiction",
    "district",
    "case_name",
    "case_length_days",
    "court_id",
    "allegation",
    "damages",
    "case_type",
]

# Source-rank configs: ordered list of preferred sources per column.
# Columns not listed here use their own special rule or the default rule.
SOURCE_RANK = {
    "district":         ["courtlisteners", "westlaw"],
    "case_name":        ["westlaw", "courtlisteners"],
    "court_id":         ["courtlisteners", "westlaw"],
    "allegation":       ["westlaw"],
    "damages":          ["westlaw"],
    "link":             ["westlaw", "courtlisteners"],
    "status":           ["westlaw", "courtlisteners"],
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

random.seed(RANDOM_SEED)


# ===========================================================================
# Step 1 — Load & Clean
# ===========================================================================
def load_and_clean() -> pd.DataFrame:
    """Read both CSVs, tag source, normalise types, return combined frame."""
    log.info("Loading %s and %s …", CL_FILE, WL_FILE)

    cl = pd.read_csv(CL_FILE, dtype=str)
    wl = pd.read_csv(WL_FILE, dtype=str)

    cl["source"] = "courtlisteners"
    wl["source"] = "westlaw"

    df = pd.concat([cl, wl], ignore_index=True)

    # Strip whitespace from all string columns
    for col in df.columns:
        df[col] = df[col].str.strip()

    # Replace empty strings with NaN
    df.replace("", pd.NA, inplace=True)

    # Parse dates
    df["date_filed"] = pd.to_datetime(df["date_filed"], errors="coerce")
    df["date_terminated"] = pd.to_datetime(df["date_terminated"], errors="coerce")

    # Parse case_length_days as nullable integer
    df["case_length_days"] = pd.to_numeric(df["case_length_days"], errors="coerce").astype("Int64")

    log.info(
        "Loaded %d rows total (%d CL + %d WL), %d unique ddids",
        len(df),
        len(cl),
        len(wl),
        df["ddid"].nunique(),
    )
    return df


# ===========================================================================
# Step 2 — Reduce duplicates within each source
# ===========================================================================
def _apply_default_rule(values: list, dates: Optional[list] = None):
    """
    Default rule flow used as a fallback:
      1. Most common value (mode)
      2. If tied → value associated with the latest date
      3. If still tied → random pick (deterministic)
    *values* and *dates* are parallel lists.  Entries with pd.isna value are
    excluded before ranking.
    """
    # Filter out NaN / None
    if dates is not None:
        pairs = [(v, d) for v, d in zip(values, dates) if pd.notna(v)]
    else:
        pairs = [(v, None) for v in values if pd.notna(v)]

    if not pairs:
        return pd.NA

    vals_only = [v for v, _ in pairs]

    # 1. Most common
    counts = Counter(vals_only)
    max_count = max(counts.values())
    most_common = [v for v, c in counts.items() if c == max_count]

    if len(most_common) == 1:
        return most_common[0]

    # 2. Among the tied values, pick the one with the latest date
    if dates is not None:
        tied_pairs = [(v, d) for v, d in pairs if v in most_common and pd.notna(d)]
        if tied_pairs:
            tied_pairs.sort(key=lambda x: x[1], reverse=True)
            return tied_pairs[0][0]

    # 3. Random pick
    return random.choice(most_common)


def _pick_by_latest_date(values: list, dates: list):
    """Pick value from the row with the latest date. Fall back to default rule on tie."""
    pairs = [(v, d) for v, d in zip(values, dates) if pd.notna(v) and pd.notna(d)]
    if not pairs:
        return _apply_default_rule(values, dates)
    latest = max(d for _, d in pairs)
    winners = list(set(v for v, d in pairs if d == latest))
    if len(winners) == 1:
        return winners[0]
    return _apply_default_rule(values, dates)


def _resolve_case_type_candidates(values: list, dates: Optional[list] = None):
    """
    Apply case_type-specific filters then fall back to default rule.
      1. Prefer value equal to "Other statutory damages"
      2. Exclude values containing "nos" (case-insensitive)
      3. Exclude values containing "contract" (case-insensitive)
      4. Default rule on remaining candidates
    """
    # Filter out NaN
    if dates is not None:
        pairs = [(v, d) for v, d in zip(values, dates) if pd.notna(v)]
    else:
        pairs = [(v, None) for v in values if pd.notna(v)]

    if not pairs:
        return pd.NA

    # Rule 1 — exact match for "Other statutory damages"
    for v, _ in pairs:
        if v == "Other statutory damages":
            return v

    # Rule 2 — exclude values containing "nos" (case-insensitive)
    pairs = [(v, d) for v, d in pairs if "nos" not in v.lower()]

    # Rule 3 — exclude values containing "contract" (case-insensitive)
    pairs = [(v, d) for v, d in pairs if "contract" not in v.lower()]

    if not pairs:
        # All candidates were filtered out — fall back to original non-null values
        pairs = [(v, d) for v, d in zip(values, dates or [None] * len(values)) if pd.notna(v)]

    vals = [v for v, _ in pairs]
    ds = [d for _, d in pairs] if dates is not None else None
    return _apply_default_rule(vals, ds)


def reduce_duplicates(df: pd.DataFrame) -> pd.DataFrame:
    """Collapse each (ddid, source) group to a single row."""
    log.info("Reducing duplicates within each source …")
    records = []

    for (ddid, source), group in df.groupby(["ddid", "source"]):
        if len(group) == 1:
            row = group.iloc[0].to_dict()
            records.append(row)
            continue

        row = {"ddid": ddid, "source": source}
        dates_term = group["date_terminated"].tolist()

        # date_filed: earliest
        row["date_filed"] = group["date_filed"].min()

        # date_terminated: latest
        row["date_terminated"] = group["date_terminated"].max()

        # jurisdiction: from row with latest date_terminated, then default
        row["jurisdiction"] = _pick_by_latest_date(
            group["jurisdiction"].tolist(), dates_term
        )

        # case_length_days: derived from our resolved dates
        if pd.notna(row["date_filed"]) and pd.notna(row["date_terminated"]):
            row["case_length_days"] = (row["date_terminated"] - row["date_filed"]).days
        else:
            row["case_length_days"] = pd.NA

        # Simple columns — non-null, then default
        for col in ["case_name", "court_id", "allegation", "damages", "district"]:
            row[col] = _apply_default_rule(group[col].tolist(), dates_term)

        # case_type — special rules
        row["case_type"] = _resolve_case_type_candidates(
            group["case_type"].tolist(), dates_term
        )

        records.append(row)

    result = pd.DataFrame(records)

    # Restore dtypes
    result["date_filed"] = pd.to_datetime(result["date_filed"], errors="coerce")
    result["date_terminated"] = pd.to_datetime(result["date_terminated"], errors="coerce")
    result["case_length_days"] = pd.to_numeric(result["case_length_days"], errors="coerce").astype("Int64")

    log.info("After dedup: %d rows (%d unique ddids)", len(result), result["ddid"].nunique())
    return result


# ===========================================================================
# Step 3 — Merge across sources
# ===========================================================================
def merge_sources(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Merge CL and WL rows per ddid.  Returns (consolidated_df, audit_df).
    """
    log.info("Merging across sources for %d ddids …", df["ddid"].nunique())

    consolidated = []
    audit_rows = []

    for ddid, group in df.groupby("ddid"):
        cl_rows = group[group["source"] == "courtlisteners"]
        wl_rows = group[group["source"] == "westlaw"]
        cl = cl_rows.iloc[0].to_dict() if len(cl_rows) > 0 else None
        wl = wl_rows.iloc[0].to_dict() if len(wl_rows) > 0 else None

        row = {"ddid": ddid}

        # ---- date_filed: earliest ----
        vals = []
        if cl and pd.notna(cl["date_filed"]):
            vals.append(("courtlisteners", cl["date_filed"]))
        if wl and pd.notna(wl["date_filed"]):
            vals.append(("westlaw", wl["date_filed"]))
        if vals:
            winner = min(vals, key=lambda x: x[1])
            row["date_filed"] = winner[1]
            audit_rows.append({"ddid": ddid, "column_name": "date_filed", "source": winner[0]})
        else:
            row["date_filed"] = pd.NaT
            audit_rows.append({"ddid": ddid, "column_name": "date_filed", "source": None})

        # ---- date_terminated: latest ----
        vals = []
        if cl and pd.notna(cl["date_terminated"]):
            vals.append(("courtlisteners", cl["date_terminated"]))
        if wl and pd.notna(wl["date_terminated"]):
            vals.append(("westlaw", wl["date_terminated"]))
        if vals:
            winner = max(vals, key=lambda x: x[1])
            row["date_terminated"] = winner[1]
            audit_rows.append({"ddid": ddid, "column_name": "date_terminated", "source": winner[0]})
        else:
            row["date_terminated"] = pd.NaT
            audit_rows.append({"ddid": ddid, "column_name": "date_terminated", "source": None})

        # ---- jurisdiction: from row with latest date_terminated ----
        vals = []
        if cl and pd.notna(cl["jurisdiction"]):
            vals.append(("courtlisteners", cl["jurisdiction"], cl["date_terminated"]))
        if wl and pd.notna(wl["jurisdiction"]):
            vals.append(("westlaw", wl["jurisdiction"], wl["date_terminated"]))
        if vals:
            # Pick from the source with the latest date_terminated
            # Handle NaT by sorting those to the bottom
            vals.sort(key=lambda x: x[2] if pd.notna(x[2]) else pd.Timestamp.min, reverse=True)
            row["jurisdiction"] = vals[0][1]
            audit_rows.append({"ddid": ddid, "column_name": "jurisdiction", "source": vals[0][0]})
        else:
            row["jurisdiction"] = pd.NA
            audit_rows.append({"ddid": ddid, "column_name": "jurisdiction", "source": None})

        # ---- Source-ranked columns ----
        for col, rank in SOURCE_RANK.items():
            if col not in OUTPUT_COLUMNS:
                continue
            value, src = _resolve_by_source_rank(col, rank, cl, wl)
            row[col] = value
            audit_rows.append({"ddid": ddid, "column_name": col, "source": src})

        # ---- case_length_days: derived from resolved dates ----
        if pd.notna(row["date_filed"]) and pd.notna(row["date_terminated"]):
            row["case_length_days"] = (row["date_terminated"] - row["date_filed"]).days
            # Audit: attribute to whichever source provided date_terminated (the dominant date)
            dt_audit = next(a for a in audit_rows if a["ddid"] == ddid and a["column_name"] == "date_terminated")
            audit_rows.append({"ddid": ddid, "column_name": "case_length_days", "source": dt_audit["source"]})
        else:
            row["case_length_days"] = pd.NA
            audit_rows.append({"ddid": ddid, "column_name": "case_length_days", "source": None})

        # ---- case_type: special rules ----
        ct_val, ct_src = _resolve_case_type_merge(cl, wl)
        row["case_type"] = ct_val
        audit_rows.append({"ddid": ddid, "column_name": "case_type", "source": ct_src})

        consolidated.append(row)

    result = pd.DataFrame(consolidated)[OUTPUT_COLUMNS]
    result["date_filed"] = pd.to_datetime(result["date_filed"], errors="coerce")
    result["date_terminated"] = pd.to_datetime(result["date_terminated"], errors="coerce")
    result["case_length_days"] = pd.to_numeric(result["case_length_days"], errors="coerce").astype("Int64")

    audit = pd.DataFrame(audit_rows)

    log.info("Consolidated to %d rows", len(result))
    return result, audit


def _resolve_by_source_rank(
    col: str,
    rank: list[str],
    cl: Optional[dict],
    wl: Optional[dict],
) -> tuple:
    """Pick value by source rank.  Falls back to default rule."""
    sources = {"courtlisteners": cl, "westlaw": wl}

    # Try preferred sources in order
    for preferred in rank:
        src_row = sources.get(preferred)
        if src_row and pd.notna(src_row.get(col)):
            return src_row[col], preferred

    # Fallback: pick whichever has a non-null value
    for name, src_row in sources.items():
        if src_row and pd.notna(src_row.get(col)):
            return src_row[col], name

    return pd.NA, None


def _resolve_case_type_merge(cl: Optional[dict], wl: Optional[dict]) -> tuple:
    """
    Resolve case_type across sources using the special rules:
      1. Prefer "Other statutory damages"
      2. Exclude values containing "nos" (case-insensitive)
      3. Exclude values containing "contract" (case-insensitive)
      4. Default rule flow
    """
    candidates = []  # (value, source, date_terminated)
    if cl and pd.notna(cl.get("case_type")):
        candidates.append((cl["case_type"], "courtlisteners", cl.get("date_terminated")))
    if wl and pd.notna(wl.get("case_type")):
        candidates.append((wl["case_type"], "westlaw", wl.get("date_terminated")))

    if not candidates:
        return pd.NA, None

    # Rule 1 — exact match for "Other statutory damages"
    for v, s, _ in candidates:
        if v == "Other statutory damages":
            return v, s

    # Rule 2 — exclude "nos" (case-insensitive)
    filtered = [(v, s, d) for v, s, d in candidates if "nos" not in v.lower()]

    # Rule 3 — exclude "contract" (case-insensitive)
    filtered = [(v, s, d) for v, s, d in filtered if "contract" not in v.lower()]

    # If all candidates were filtered, fall back to the original unfiltered set
    if not filtered:
        filtered = candidates

    if len(filtered) == 1:
        return filtered[0][0], filtered[0][1]

    # Default rule flow on remaining candidates
    values = [v for v, _, _ in filtered]
    sources = [s for _, s, _ in filtered]
    dates = [d for _, _, d in filtered]

    chosen = _apply_default_rule(values, dates)

    # Find which source provided the chosen value
    for v, s, _ in filtered:
        if v == chosen:
            return v, s

    return chosen, filtered[0][1]


# ===========================================================================
# Step 4 — Save outputs
# ===========================================================================
def save_outputs(consolidated: pd.DataFrame, audit: pd.DataFrame) -> None:
    """Write results to SQLite and CSV."""
    OUTPUT_DIR.mkdir(exist_ok=True)

    # --- CSV ---
    log.info("Saving %s …", OUTPUT_CSV)
    consolidated.to_csv(OUTPUT_CSV, index=False)

    log.info("Saving %s …", AUDIT_CSV)
    audit.to_csv(AUDIT_CSV, index=False)

    # --- SQLite ---
    log.info("Saving to SQLite database %s …", OUTPUT_DB)
    conn = sqlite3.connect(OUTPUT_DB)
    consolidated.to_sql("consolidated_legal_data", conn, if_exists="replace", index=False)
    audit.to_sql("audit_log", conn, if_exists="replace", index=False)
    conn.close()

    log.info("Done. %d consolidated rows, %d audit entries.", len(consolidated), len(audit))


# ===========================================================================
# Main
# ===========================================================================
def main():
    # Step 1 — Load & clean
    df = load_and_clean()

    # Step 2 — Reduce duplicates within each source
    df = reduce_duplicates(df)

    # Step 3 — Merge across sources
    consolidated, audit = merge_sources(df)

    # Step 4 — Save
    save_outputs(consolidated, audit)


if __name__ == "__main__":
    main()
