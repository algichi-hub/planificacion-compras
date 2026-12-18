"""Persist descriptive PR lineage, without importing quantities or workflow events."""
from collections import defaultdict

from src.pr_traceability import resolve_pr_relations

CANDIDATES_SQL = """
WITH primary_keys AS (
  SELECT DISTINCT receipt_no AS pr_no,po_no,po_pos FROM core.receipts
  WHERE snapshot_id=%(sid)s
), scoped_totales AS (
  SELECT DISTINCT t.pr_no FROM tmp_pr_totales_keys t
  JOIN core.po_lines p ON p.snapshot_id=%(sid)s AND p.po_no=t.po_no AND p.po_pos=t.po_pos
), receipt_keys AS (
  SELECT *, 'Recepciones_Sevilla.csv'::text AS source_name FROM primary_keys
  UNION ALL
  SELECT t.*, 'RecepcionesTotales.csv'::text FROM tmp_pr_totales_keys t
  JOIN scoped_totales s USING(pr_no)
  WHERE NOT EXISTS (SELECT 1 FROM primary_keys p WHERE p.pr_no=t.pr_no)
)
SELECT DISTINCT r.pr_no,r.po_no,r.po_pos,p.company,l.sc_no,l.sc_pos,
  l.allocation_status,s.description,s.project,p.vendor_name AS supplier_name,
  p.vendor_name_count AS name_count,r.source_name
FROM receipt_keys r
LEFT JOIN core.po_lines p ON p.snapshot_id=%(sid)s AND p.po_no=r.po_no AND p.po_pos=r.po_pos
LEFT JOIN core.sc_po_links l ON l.snapshot_id=p.snapshot_id
 AND l.company=p.company AND l.po_no=p.po_no AND l.po_pos=p.po_pos
LEFT JOIN core.sc_lines s ON s.snapshot_id=l.snapshot_id
 AND s.company=l.company AND s.sc_no=l.sc_no AND s.sc_pos=l.sc_pos
"""

# A later ambiguity is reported instead of silently displaying an old match.
# The last verified metadata remains stored even in that case.
_FIELDS = ("source_snapshot_id","source_name","po_no","po_pos","company","sc_no","sc_pos",
           "description","project","supplier_name")
UPSERT_SQL = (
    "INSERT INTO planning.pr_erp_lineage AS old "
    "(pr_no,observed_snapshot_id,observed_date," + ",".join(_FIELDS) + ",diagnostic) "
    "VALUES (" + ",".join(["%s"] * (4+len(_FIELDS))) + ") "
    "ON CONFLICT(pr_no) DO UPDATE SET "
    "observed_snapshot_id=EXCLUDED.observed_snapshot_id,observed_date=EXCLUDED.observed_date,"
    "diagnostic=EXCLUDED.diagnostic," +
    ",".join(f"{f}=coalesce(EXCLUDED.{f},old.{f})" for f in _FIELDS) +
    " WHERE (EXCLUDED.observed_date,EXCLUDED.observed_snapshot_id) >= "
    "(old.observed_date,old.observed_snapshot_id)"
)


def lineage_records(snapshot_id, snapshot_day, candidates):
    """Reuse the UI's conservative, exact PR/PO/SC validation."""
    groups = defaultdict(list)
    for row in candidates:
        groups[row["pr_no"]].append(row)
    for pr, rows in groups.items():
        resolved = resolve_pr_relations([pr], rows)[pr]
        diagnostic = resolved["Observaciones"]
        if diagnostic:
            yield (pr,snapshot_id,snapshot_day,*([None]*len(_FIELDS)),diagnostic)
        else:
            row = rows[0]
            yield (pr,snapshot_id,snapshot_day,snapshot_id,
                   *(row[k] for k in _FIELDS[1:]),"")


def import_pr_lineage(cur, snapshot_id, snapshot_day, parsed_rows=()):
    """Stage only PR/PO/position keys; one candidate query and one batch write."""
    keys = sorted({item[:3] for _,item,_ in parsed_rows if item is not None})
    cur.execute("CREATE TEMP TABLE tmp_pr_totales_keys "
                "(pr_no text,po_no text,po_pos text,PRIMARY KEY(pr_no,po_no,po_pos)) ON COMMIT DROP")
    with cur.copy("COPY tmp_pr_totales_keys FROM STDIN") as copy:
        for key in keys:
            copy.write_row(key)
    cur.execute(CANDIDATES_SQL, {"sid":snapshot_id})
    columns = [column.name for column in cur.description]
    records = list(lineage_records(snapshot_id,snapshot_day,
                                   (dict(zip(columns,row)) for row in cur.fetchall())))
    cur.executemany(UPSERT_SQL, records)
    return len(records)
