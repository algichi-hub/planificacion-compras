-- Latest observed PR evidence, independent of snapshot retention.
-- Source snapshot identifiers are provenance, deliberately not foreign keys.
CREATE TABLE planning.pr_erp_lineage (
  pr_no TEXT PRIMARY KEY,
  observed_snapshot_id BIGINT NOT NULL,
  observed_date DATE NOT NULL,
  source_snapshot_id BIGINT,
  source_name TEXT CHECK (source_name IN ('Recepciones_Sevilla.csv','RecepcionesTotales.csv')),
  po_no TEXT, po_pos TEXT, company TEXT, sc_no TEXT, sc_pos TEXT,
  description TEXT, project TEXT, supplier_name TEXT,
  diagnostic TEXT NOT NULL
);

CREATE OR REPLACE VIEW planning.v_pr_delivery_relations
WITH (security_barrier=true) AS
WITH current_snapshot AS (
  SELECT id FROM audit.snapshots WHERE state='validated'
  ORDER BY snapshot_date DESC,id DESC LIMIT 1
), manual_pr AS (
  SELECT DISTINCT pr_no FROM planning.pr_hand_deliveries WHERE voided_at IS NULL
), receipt_keys AS (
  SELECT DISTINCT r.snapshot_id,r.receipt_no,r.po_no,r.po_pos
  FROM core.receipts r JOIN manual_pr m ON m.pr_no=r.receipt_no
  WHERE r.snapshot_id=(SELECT id FROM current_snapshot)
), primary_relations AS (
  SELECT DISTINCT r.snapshot_id,r.receipt_no AS pr_no,r.po_no,r.po_pos,
    p.company,l.sc_no,l.sc_pos,l.allocation_status,
    s.description,s.project,p.vendor_name AS supplier_name,
    p.vendor_name_count::bigint AS name_count
  FROM receipt_keys r
  LEFT JOIN core.po_lines p ON p.snapshot_id=r.snapshot_id
   AND p.po_no=r.po_no AND p.po_pos=r.po_pos
  LEFT JOIN core.sc_po_links l ON l.snapshot_id=r.snapshot_id
   AND l.company=p.company AND l.po_no=p.po_no AND l.po_pos=p.po_pos
  LEFT JOIN core.sc_lines s ON s.snapshot_id=r.snapshot_id
   AND s.company=l.company AND s.sc_no=l.sc_no AND s.sc_pos=l.sc_pos
)
SELECT p.*,NULL::text AS lineage_note,NULL::text AS lineage_error
FROM primary_relations p
UNION ALL
SELECT c.id,e.pr_no,e.po_no,e.po_pos,e.company,e.sc_no,e.sc_pos,
  CASE WHEN e.diagnostic='' THEN 'verified' ELSE 'ambiguous' END,
  e.description,e.project,e.supplier_name,1::bigint,
  'Trazabilidad ' || e.source_name || ' (snapshot #' || e.source_snapshot_id || ')',
  NULLIF(e.diagnostic,'')
FROM planning.pr_erp_lineage e JOIN manual_pr m USING(pr_no)
CROSS JOIN current_snapshot c
WHERE NOT EXISTS (SELECT 1 FROM receipt_keys r WHERE r.receipt_no=e.pr_no);

GRANT SELECT, INSERT, UPDATE ON planning.pr_erp_lineage TO compras_importer;
