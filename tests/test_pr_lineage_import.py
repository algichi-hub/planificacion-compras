from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.pr_lineage_import import CANDIDATES_SQL, UPSERT_SQL, lineage_records, import_pr_lineage
from src.pr_traceability import resolve_pr_relations
from scripts import import_snapshot
from test_pr_traceability import relation

DAY=date(2026,12,18)


def row(**overrides):
    return {**relation(pr="773756",po="762639",pos="14"),
            "source_name":"RecepcionesTotales.csv",**overrides}


def test_totales_receipt_even_without_approval_is_verified():
    result=list(lineage_records(31,DAY,[row()]))[0]
    assert result[:5]==("773756",31,DAY,31,"RecepcionesTotales.csv")
    assert result[5:7]==("762639","14")
    assert result[-1]==""


@pytest.mark.parametrize("changes",[
    {"po_pos":"30"}, {"company":"211"}, {"sc_no":"761941"},
    {"allocation_status":"ambiguous"}, {"name_count":2},
    {"description":None}, {"sc_no":None}, {"sc_pos":None},
])
def test_conflicting_or_incomplete_lineage_is_not_persisted(changes):
    result=list(lineage_records(31,DAY,[row(),row(**changes)]))[0]
    assert result[3:13]==(None,)*10
    assert result[-1]


def test_duplicate_same_key_does_not_duplicate_observation():
    assert len(list(lineage_records(31,DAY,[row(),row()])))==1


def test_persistent_display_has_source_and_conflict_is_never_masked():
    data=row(lineage_note="Trazabilidad RecepcionesTotales.csv (snapshot #31)")
    value=resolve_pr_relations(["773756"],[data])["773756"]
    assert value["Pedido/pos"]=="762639/14"
    assert "#31" in value["Observaciones"]
    data["lineage_error"]="PR asociado a varias posiciones PO"
    assert resolve_pr_relations(["773756"],[data])["773756"]["Pedido/pos"]=="—"


def test_scope_and_precedence_and_no_quantity_mutation():
    assert "NOT EXISTS (SELECT 1 FROM primary_keys" in CANDIDATES_SQL
    assert "JOIN scoped_totales s USING(pr_no)" in CANDIDATES_SQL
    assert "ON CONFLICT(pr_no) DO UPDATE" in UPSERT_SQL
    assert "coalesce(EXCLUDED.source_snapshot_id,old.source_snapshot_id)" in UPSERT_SQL
    assert "EXCLUDED.observed_date,EXCLUDED.observed_snapshot_id" in UPSERT_SQL
    assert "quantity" not in UPSERT_SQL and "core.receipts" not in UPSERT_SQL
    migration=(Path(__file__).resolve().parents[1]/"migrations/021_pr_erp_lineage.sql").read_text()
    assert "REFERENCES audit.snapshots" not in migration
    assert "WHERE NOT EXISTS (SELECT 1 FROM receipt_keys" in migration


def test_import_stages_deduplicated_keys_and_writes_only_lineage():
    cur=MagicMock()
    cols=list(row())
    cur.description=[MagicMock(name=k) for k in cols]
    for col,name in zip(cur.description,cols):
        col.name=name
    cur.fetchall.return_value=[tuple(row()[k] for k in cols)]
    parsed=[(1,("773756","762639","14",None,DAY),None)]*2
    assert import_pr_lineage(cur,31,DAY,parsed)==1
    cur.copy.return_value.__enter__.return_value.write_row.assert_called_once_with(("773756","762639","14"))
    assert cur.executemany.call_args.args[0]==UPSERT_SQL


def test_explicit_repair_requires_exact_latest_snapshot_and_hash(monkeypatch,tmp_path):
    path=tmp_path/"RecepcionesTotales.csv"
    path.write_text("test")
    db=MagicMock()
    cur=db.__enter__.return_value.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value=(31,DAY,"wrong")
    monkeypatch.setenv("COMPRAS_DATABASE_URL","fake")
    monkeypatch.setattr(import_snapshot.psycopg,"connect",lambda _:db)
    enrich=MagicMock()
    monkeypatch.setattr(import_snapshot,"import_pr_lineage",enrich)
    with pytest.raises(ValueError,match="hash must match"):
        import_snapshot.enrich_existing_pr(31,path)
    enrich.assert_not_called()
    cur.fetchone.return_value=(31,DAY,import_snapshot.sha256(path))
    enrich.return_value=2
    assert import_snapshot.enrich_existing_pr(31,path)==2


def test_same_sources_still_skip_unless_explicit_repair():
    args=import_snapshot.build_parser().parse_args(["--enrich-pr","31"])
    assert args.enrich_pr==31
    assert import_snapshot.build_parser().parse_args([]).enrich_pr is None
