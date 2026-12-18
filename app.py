"""Read-only procurement planning dashboard."""
import os
from datetime import datetime
from zoneinfo import ZoneInfo
import pandas as pd
import plotly.express as px
import psycopg
import streamlit as st
from st_aggrid import AgGrid, JsCode, DataReturnMode
from src.manage_grid import parse_manage_event, valid_existing_edit, apply_draft_edit
from src.detail_view import (receptions_table, detail_row_style, vertical_records,
                             linked_receipt_numbers, real_delivery_table)
from src.sc_source_detail import request_detail, planning_detail
from src.planning_timeline import build_timeline, timeline_figure
from src.timeline_visibility import sync_context, reset_timeline, toggle_timeline, timeline_visible
from src.sc_overview import overview_display, overview_row_style
from src.delivery_status import attach_delivery_status, present_state
from src.group_sc_view import group_overview, group_overview_source
from src.my_sc_selection import sync_my_sc_context, reset_my_sc_selection
from src.group_statistics import group_statistics
from src.snapshot_selection import latest_snapshot_id
from src.snapshot_admin import (INVENTORY_SQL, DETAIL_SQL, ISSUES_SQL, STATES_SQL,
                                preview_selected, delete_selected)
from src.quantity_format import format_sc_quantities
from src.sc_csv_export import sc_overview_csv
from src.bulk_sc import MY_SC_GROUP_ID, is_bulk_admin, write_bulk
from src.pr_hand_deliveries import (write_hand_delivery, normalize_pr, normalize_quantity,
                                    normalize_delivery_date, normalize_nbi, duplicate_warning)
from src.pr_batch_import import parse_pr_batch, batch_digest, batch_warnings, insert_pr_batch, MAX_CHARACTERS
from src.pr_traceability import PR_RELATIONS_SQL, resolve_pr_relations
from src.pr_lookup import PR_LOOKUP_SQL, PR_LOOKUP_BATCH_SQL, resolve_pr
from src.lookup_batch import (parse_identifiers, ordered_sc_rows,
                              resolve_pr_batch, matched_pr_positions)

st.set_page_config(page_title="Planificación de compras",page_icon="📦",layout="wide")
st.title("Planificación de compras")
st.caption("Trazabilidad SC → pedido → recepción → unidades aprobadas · La aprobación no equivale a stock disponible")

def connection_string():
    try:
        return st.secrets["DATABASE_URL"]
    except (KeyError,FileNotFoundError):
        return os.environ.get("DATABASE_URL")

@st.cache_data(ttl=600,show_spinner=False)
def query(sql,params=()):
    dsn=connection_string()
    if not dsn:
        return pd.DataFrame()
    with psycopg.connect(dsn,connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(sql,params)
            return pd.DataFrame(cur.fetchall(),columns=[col.name for col in cur.description])

@st.cache_data(ttl=600,show_spinner=False)
def group_catalogue():
    """Isolated catalogue cache: invalidations never flush ERP/snapshot data."""
    return _read_management("SELECT id,name,description FROM planning.bulk_sc_groups ORDER BY name")

@st.cache_data(ttl=600,show_spinner=False)
def group_items(group_id):
    """Isolated cache for one group's membership."""
    return _read_management(
        "SELECT id,sc_no,context_description FROM planning.bulk_sc_items "
        "WHERE group_id=%s ORDER BY sc_no", (int(group_id),)
    )

@st.cache_data(ttl=600,show_spinner=False)
def hand_deliveries():
    """Only active manual deliveries; this cache never flushes ERP queries."""
    return _read_management(
        "SELECT id,pr_no,quantity,delivery_date,received_by_nbi,created_by,created_at, "
        "erp_traceability_comment FROM planning.pr_hand_deliveries WHERE voided_at IS NULL "
        "ORDER BY delivery_date DESC,id DESC"
    )

def _receipt_links_for_sc(snapshot_id, numbers):
    """Shared cached SQL for Manage PR reconciliation and timeline milestones."""
    return query("""SELECT l.company,l.sc_no,l.sc_pos,r.receipt_no,r.approved_qty,
                  (SELECT count(*) FROM core.sc_po_links x
                   WHERE x.snapshot_id=l.snapshot_id
                     AND x.po_no=l.po_no AND x.po_pos=l.po_pos) AS owner_count,
                  (SELECT count(*) FROM core.receipts x
                   WHERE x.snapshot_id=r.snapshot_id AND x.receipt_no=r.receipt_no) AS pr_count
                  FROM core.sc_po_links l
                  JOIN core.receipts r ON r.snapshot_id=l.snapshot_id
                    AND r.po_no=l.po_no AND r.po_pos=l.po_pos
                  WHERE l.snapshot_id=%s AND l.sc_no=ANY(%s)
                  ORDER BY l.company,l.sc_no,l.sc_pos,r.receipt_no""",
                (int(snapshot_id),list(numbers)))


def enrich_delivery_status(source, snapshot_id):
    """Annotate only displayed SC positions; no writes or snapshot recomputation."""
    ledger=hand_deliveries()
    if source.empty or ledger.empty:
        return attach_delivery_status(source,pd.DataFrame(),ledger)
    numbers=tuple(sorted(set(source["sc_no"].dropna().astype(str).tolist())))
    if not numbers:
        return attach_delivery_status(source,pd.DataFrame(),ledger)
    return attach_delivery_status(source,_receipt_links_for_sc(snapshot_id,numbers),ledger)

def _read_management(sql, params=()):
    with psycopg.connect(connection_string(),connect_timeout=15) as conn:
        with conn.cursor() as cur:
            cur.execute(sql,params)
            return pd.DataFrame(cur.fetchall(),columns=[col.name for col in cur.description])

@st.cache_data(ttl=60,show_spinner=False)
def available_snapshots():
    """Small independent metadata cache; no background polling.

    A newly validated snapshot becomes selectable on the next interaction
    after at most 60 s, without flushing expensive ERP query caches.
    """
    return _read_management(
        "SELECT id,snapshot_date,state FROM audit.snapshots "
        "WHERE state='validated' "
        "ORDER BY id DESC"
    )

if not connection_string():
    st.info("Configura DATABASE_URL como secreto del despliegue. No incluyas credenciales en Git.")
    st.stop()

try:
    snapshots=available_snapshots()
except Exception as exc:
    st.error(f"No se ha podido consultar Neon: {type(exc).__name__}")
    st.stop()

if snapshots.empty:
    st.info("Base vacía. Ejecuta desde tu ordenador el importador de los tres CSV y activa el snapshot validado.")
    st.stop()

latest_id=latest_snapshot_id(snapshots)
snapshots["label"]=snapshots.apply(
    lambda r:f"{r['snapshot_date']} · #{r['id']}" +
             (" (Vigente)" if int(r['id'])==latest_id else ""),axis=1)
# The latest validated snapshot is the default. Streamlit preserves a user's
# explicit selection while the selector remains mounted.
snapshot_ids=snapshots["id"].astype(int).tolist()
default_idx=snapshot_ids.index(latest_id)
sid=int(st.sidebar.selectbox("Snapshot",snapshot_ids,index=default_idx,
                             format_func=lambda x:snapshots.loc[snapshots.id==x,"label"].iloc[0]))
st.sidebar.caption("Los filtros consultan únicamente el snapshot elegido.")
projects=query("SELECT DISTINCT project FROM core.sc_lines WHERE snapshot_id=%s AND project IS NOT NULL ORDER BY project",(sid,))
choices=["Todos"]+projects["project"].astype(str).tolist() if not projects.empty else ["Todos"]
project=st.sidebar.selectbox("Proyecto",choices)
where="snapshot_id=%s"
params=[sid]
if project!="Todos":
    where+=" AND project=%s"
    params.append(project)

tab1,tab2,tab6,tab8,tab3,tab4,tab5,tab7=st.tabs(["Resumen","Seguimiento SC","Seguimiento PR","Proyectos","Mis SC","Manage SC","Manage PR","Snapshots"],key="main_sections",on_change="rerun")
has_workflow_table=query("SELECT to_regclass('planning.sc_workflow_status') IS NOT NULL AS available").iloc[0]["available"]
workflow_ready=False
if has_workflow_table:
    workflow_ready=bool(query("SELECT EXISTS(SELECT 1 FROM planning.sc_workflow_status WHERE snapshot_id=%s) AS ready",(sid,)).iloc[0]["ready"])
# Reuse one SC/PO reconciliation expression in individual and grouped queries.
po_link_overview="""
  LEFT JOIN LATERAL (
      SELECT string_agg(l.po_no || '/' || l.po_pos, ', '
                        ORDER BY l.po_no,l.po_pos) AS po_positions,
             -- Deduplicated ERP PRs, aggregated on the exact SC/PO links.
             -- No per-row Python queries, and no PO row-multiplication.
             (SELECT string_agg(pr.pr_no, ', ' ORDER BY pr.first_date NULLS LAST,pr.pr_no)
              FROM (
                 SELECT r.receipt_no::text AS pr_no,
                        min(r.receipt_date) AS first_date
                 FROM core.sc_po_links lr
                 JOIN core.receipts r
                   ON r.snapshot_id=lr.snapshot_id
                  AND r.po_no=lr.po_no AND r.po_pos=lr.po_pos
                 WHERE lr.snapshot_id=s.snapshot_id AND lr.company=s.company
                   AND lr.sc_no=s.sc_no AND lr.sc_pos=s.sc_pos
                   AND r.receipt_no IS NOT NULL
                 GROUP BY r.receipt_no
              ) pr) AS pr_numbers,
             min(p.planned_date) AS planned_date,
             -- Deterministic PO/position for the earliest current plan.
             (array_agg(l.po_no ORDER BY p.planned_date NULLS LAST,l.po_no,l.po_pos))[1] AS plan_po_no,
             (array_agg(l.po_pos ORDER BY p.planned_date NULLS LAST,l.po_no,l.po_pos))[1] AS plan_po_pos
      FROM core.sc_po_links l
      JOIN core.po_lines p
        ON (p.snapshot_id,p.company,p.po_no,p.po_pos)=
           (l.snapshot_id,l.company,l.po_no,l.po_pos)
      WHERE l.snapshot_id=s.snapshot_id AND l.company=s.company
        AND l.sc_no=s.sc_no AND l.sc_pos=s.sc_pos
  ) linked ON true
"""
po_link_summary=po_link_overview+"""
  -- Indexed exact SC/position lookup, projected through the restricted view.
  -- The dates arrive in the same roundtrip as the existing overview query.
  LEFT JOIN LATERAL (
      SELECT min(NULLIF(btrim(v.fields->>'FECHA APROBACIÓN__12'),'')) AS approval_raw,
             count(DISTINCT NULLIF(btrim(v.fields->>'FECHA APROBACIÓN__12'),'')) AS approval_distinct,
             -- Compare plan dates for the SAME PO/position selected above.
             -- No second raw-source query and no cross-PO date mismatches.
             min(NULLIF(btrim(v.fields->>'FECHA PLANIFICADA__26'),'')) FILTER (
                WHERE v.fields->>'PEDIDO__16'=linked.plan_po_no
                  AND v.fields->>'POSICIÓN__17'=linked.plan_po_pos
             ) AS original_plan_raw,
             count(DISTINCT NULLIF(btrim(v.fields->>'FECHA PLANIFICADA__26'),'')) FILTER (
                WHERE v.fields->>'PEDIDO__16'=linked.plan_po_no
                  AND v.fields->>'POSICIÓN__17'=linked.plan_po_pos
             ) AS original_plan_distinct,
             min(NULLIF(btrim(v.fields->>'FECHA APROBACIÓN DEL PEDIDO__41'),'')) FILTER (
                WHERE v.fields->>'PEDIDO__16'=linked.plan_po_no
                  AND v.fields->>'POSICIÓN__17'=linked.plan_po_pos
             ) AS po_approval_raw,
             count(DISTINCT NULLIF(btrim(v.fields->>'FECHA APROBACIÓN DEL PEDIDO__41'),'')) FILTER (
                WHERE v.fields->>'PEDIDO__16'=linked.plan_po_no
                  AND v.fields->>'POSICIÓN__17'=linked.plan_po_pos
             ) AS po_approval_distinct
      FROM planning.v_sc_source_detail v
      WHERE v.snapshot_id=s.snapshot_id AND v.company=s.company
        AND v.sc_no=s.sc_no AND v.sc_pos=s.sc_pos
  ) timeline_dates ON true
  -- ERP PR milestones share one indexed lateral query per SC position.
  -- A first "approved PR" is a receipt whose positive delivered quantity
  -- equals the approved quantity in this snapshot; this is NOT a historical
  -- quality-approval timestamp.
  LEFT JOIN LATERAL (
      SELECT min(ev.receipt_date) FILTER
                (WHERE ev.delivered_qty>0 AND ev.safe) AS first_receipt_date,
             min(ev.pr_receipt_date) FILTER
                (WHERE ev.pr_fully_approved AND ev.safe) AS first_approved_pr_date,
             (array_agg(ev.pr_delivered_total ORDER BY ev.pr_receipt_date,ev.receipt_no)
               FILTER (WHERE ev.pr_fully_approved AND ev.safe))[1] AS first_approved_pr_qty,
             CASE WHEN s.requested_qty>0 AND s.approved_qty>=s.requested_qty
                   AND bool_and(ev.safe)
                   AND max(ev.cumulative_approved)>=s.requested_qty
                  THEN min(ev.receipt_date) FILTER
                         (WHERE ev.cumulative_approved>=s.requested_qty)
             END AS completion_date,
             -- Raw ERP receipt events and their own PO-line quantity; one
             -- JSON aggregate per SC, no extra database roundtrips.
             jsonb_agg(jsonb_build_object(
                 'po_no',ev.po_no,'po_pos',ev.po_pos,
                 'po_qty',ev.ordered_qty,'allocation_status',ev.allocation_status,
                 'pr_no',ev.receipt_no,'pr_date',ev.receipt_date,
                  'pr_approval_date',ev.pr_approval_date,
                 'delivered_qty',ev.delivered_qty,'source_line',ev.source_line
             ) ORDER BY ev.receipt_date NULLS LAST,ev.source_line,ev.po_no,ev.po_pos
             ) AS receipt_events
      FROM (
          SELECT l.po_no,l.po_pos,l.allocation_status,p.ordered_qty,
                 r.source_line,r.receipt_no,r.receipt_date,r.delivered_qty,
                 a.approval_date AS pr_approval_date,
                 sum(coalesce(r.approved_qty,0)) OVER
                    (ORDER BY r.receipt_date,r.source_line ROWS UNBOUNDED PRECEDING)
                    AS cumulative_approved,
                 (r.receipt_date IS NOT NULL AND r.approved_qty IS NOT NULL
                  AND r.approved_qty>=0 AND l.allocation_status='verified') AS safe,
                 min(r.receipt_date) OVER (PARTITION BY r.receipt_no)
                    AS pr_receipt_date,
                 sum(coalesce(r.delivered_qty,0)) OVER (PARTITION BY r.receipt_no)
                    AS pr_delivered_total,
                 (sum(coalesce(r.delivered_qty,0)) OVER (PARTITION BY r.receipt_no)>0
                  AND sum(coalesce(r.delivered_qty,0)) OVER (PARTITION BY r.receipt_no)
                   =sum(coalesce(r.approved_qty,0)) OVER (PARTITION BY r.receipt_no)
                  AND bool_and(r.approved_qty IS NOT NULL AND r.delivered_qty IS NOT NULL
                               AND r.approved_qty>=0 AND r.delivered_qty>=0)
                      OVER (PARTITION BY r.receipt_no)
                 ) AS pr_fully_approved
          FROM core.sc_po_links l
          LEFT JOIN core.po_lines p
            ON (p.snapshot_id,p.company,p.po_no,p.po_pos)=
               (l.snapshot_id,l.company,l.po_no,l.po_pos)
          LEFT JOIN core.receipts r
            ON (r.snapshot_id,r.po_no,r.po_pos)=(l.snapshot_id,l.po_no,l.po_pos)
          LEFT JOIN core.pr_approval_dates a
            ON (a.snapshot_id,a.pr_no,a.po_no,a.po_pos)=
               (r.snapshot_id,r.receipt_no,r.po_no,r.po_pos)
          WHERE l.snapshot_id=s.snapshot_id AND l.company=s.company
            AND l.sc_no=s.sc_no AND l.sc_pos=s.sc_pos
      ) ev
  ) receipt_closure ON true
"""

def sc_export_button(view, filename, key):
    """Export already loaded rows; this action does not query Neon."""
    st.download_button(
        "Exportar CSV", data=sc_overview_csv(view),
        file_name=filename, mime="text/csv; charset=utf-8",
        key=key, use_container_width=False, on_click="ignore",
    )


def overview_column_config():
    """Keep the exact same native column configuration in both SC views."""
    return {
        **{name: st.column_config.Column(width=None)
           for name in ("Sol", "Ped", "Rec", "Apr")},
        # "Ent" contains numeric Decimals and the no-data dash; explicitly
        # right-align this mixed-type column like the other quantities.
        "Ent": st.column_config.Column(width=None, alignment="right"),
        " ": st.column_config.ImageColumn("", width=38, pinned=True,
            help="Estado operativo SC"),
    }

def render_my_sc_timeline_control(source, snapshot_id, group_id, revision, sc_number, today, scope="my_sc"):
    """Independent and lazy; no PR-event read until the selected SC opens it."""
    sync_context(st.session_state,scope,(snapshot_id,group_id,revision,sc_number))
    st.button(
        "Ocultar cronograma" if timeline_visible(st.session_state,scope)
        else "Mostrar cronograma",
        key=f"{scope}_timeline_toggle_{snapshot_id}_{group_id}_{revision}_{sc_number}",
        on_click=toggle_timeline,args=(st.session_state,scope)
    )
    if not timeline_visible(st.session_state,scope):
        return
    timeline_cached=st.session_state.get(f"{scope}_timeline_data")
    if timeline_cached is None:
        source_table=("planning.sc_workflow_status" if workflow_ready
                      else "planning.v_sc_coverage")
        timeline_cached=query(f"""SELECT s.company,s.sc_no,s.sc_pos,
            timeline_dates.approval_raw,timeline_dates.approval_distinct,
            timeline_dates.original_plan_raw,timeline_dates.original_plan_distinct,
            timeline_dates.po_approval_raw,timeline_dates.po_approval_distinct,
            receipt_closure.receipt_events
            FROM {source_table} s
            """+po_link_summary+"""
            WHERE s.snapshot_id=%s AND s.sc_no=ANY(%s)
            ORDER BY s.company,s.sc_no,s.sc_pos""",(snapshot_id,sc_number.split(";")))
        st.session_state[f"{scope}_timeline_data"]=timeline_cached
    timeline_source=source.loc[source["sc_pos"].notna()].merge(
        timeline_cached,on=["company","sc_no","sc_pos"],
        how="left",sort=False,validate="one_to_one"
    )
    timeline_source.attrs["physical_ledger"]=hand_deliveries()
    timeline_source.attrs["receipt_links"]=_receipt_links_for_sc(snapshot_id,tuple(sc_number.split(";")))
    render_planning_timeline(timeline_source,today,f"{scope}_{snapshot_id}_{sc_number}")


def render_planning_timeline(source, today, key):
    """Same date-based schedule for SC and Group SC; no database reads."""
    st.markdown("#### Cronograma de planificación")
    if source.empty:
        st.caption("Sin posiciones SC para representar.")
        return
    rows=build_timeline(source,today,
                        ledger=source.attrs.get("physical_ledger"),
                        receipt_links=source.attrs.get("receipt_links"))
    # Keep hover details; hide native modebar and prevent zoom/edit actions.
    st.plotly_chart(timeline_figure(rows,today),use_container_width=True,
                    config={"displayModeBar":False,"scrollZoom":False,
                            "doubleClick":False,"editable":False},
                    key=f"{key}_planning_timeline")
    missing=sum(bool(row["issue"]) for row in rows)
    st.caption("Una barra por SC/Pos: SC → pedido y ampliación del plan "
               "(rosa pastel), pedido → plan original (beige) y seguimiento "
               "(gris claro). Azul claro: recepción parcial; azul fuerte: "
               "recepción completa; amarillo: aprobación PR. Verde claro: "
               "entrega física parcial; verde fuerte: entrega física total "
               "verificada, que cierra el gris. Los hitos coincidentes "
               "comparten el detalle. Línea vertical: hoy (Madrid).")
    if missing:
        st.caption(f"{missing} posiciones con hitos incompletos o fechas "
                   "inconsistentes; solo se representan los tramos verificables.")

def render_sc_detail(line, sid, context):
    """Read-only SC detail shared by individual and grouped views."""
    st.subheader(f"Detalle SC {line['sc_no']} / {line['sc_pos']}")
    widget_prefix=f"{context}_{sid}_{line['company']}_{line['sc_no']}_{line['sc_pos']}"
    trace=query("""SELECT l.po_no AS pedido,l.po_pos AS posicion_pedido,
           p.article AS articulo_pedido,p.vendor AS proveedor,
           p.ordered_qty AS cantidad_pedida,p.planned_date AS fecha_planificada,
           r.receipt_no AS parte_recepcion,r.receipt_date AS fecha_recepcion,
           r.delivered_qty AS cantidad_entregada,r.approved_qty AS cantidad_aprobada
           FROM core.sc_po_links l
           JOIN core.po_lines p ON (p.snapshot_id,p.company,p.po_no,p.po_pos)=
               (l.snapshot_id,l.company,l.po_no,l.po_pos)
           LEFT JOIN core.receipts r ON (r.snapshot_id,r.po_no,r.po_pos)=
               (l.snapshot_id,l.po_no,l.po_pos)
           WHERE l.snapshot_id=%s AND l.company=%s AND l.sc_no=%s AND l.sc_pos=%s
           ORDER BY l.po_no,l.po_pos,r.receipt_date NULLS LAST,r.receipt_no""",
                (sid,line["company"],line["sc_no"],line["sc_pos"]))
    # Fetch original SC rows only for the selected position. Multiple PO allocations
    # are preserved and joined using both PO number and PO position.
    source_rows=query("""SELECT fields FROM planning.v_sc_source_detail
                         WHERE snapshot_id=%s AND company=%s
                           AND sc_no=%s AND sc_pos=%s
                         ORDER BY source_line""",
                      (sid,line["company"],line["sc_no"],line["sc_pos"]))
    raw_records=source_rows["fields"].tolist() if not source_rows.empty else []
    sc_meta=query("""SELECT article,description,project,centre,project_director
                     FROM core.sc_lines
                     WHERE snapshot_id=%s AND company=%s AND sc_no=%s AND sc_pos=%s""",
                  (sid,line["company"],line["sc_no"],line["sc_pos"]))
    request_source=sc_meta.iloc[0] if not sc_meta.empty else line
    request=request_detail(request_source,raw_records)
    plan=planning_detail(trace,raw_records)
    madrid_today=datetime.now(ZoneInfo("Europe/Madrid")).date()
    st.markdown("#### Datos de solicitud")
    st.dataframe(request,use_container_width=True,hide_index=True,
                 column_config={"Campo":st.column_config.TextColumn(width="medium"),
                                "Valor":st.column_config.TextColumn(width="large")},
                 height=min(720,35*(len(request)+1)+3),
                 key=f"{widget_prefix}_request")
    st.markdown("#### Pedido y planificación")
    if plan.empty:
        st.caption("Esta posición SC no tiene pedidos vinculados.")
    else:
        st.dataframe(
            plan.style.apply(detail_row_style,axis=1,today=madrid_today,
                             workflow_state=line.get("workflow_state")),
            use_container_width=True,hide_index=True,
            column_config={"Campo":st.column_config.TextColumn(width="medium"),
                           "Valor":st.column_config.TextColumn(width="large")},
            height=min(720,35*(len(plan)+1)+3),
            key=f"{widget_prefix}_detail",
        )
        st.caption("Solo en estado «Material sin recibir»: plan actual vencido en rojo; entre hoy y los próximos 7 días naturales en amarillo; a más de 7 días en verde. Texto en negrita, sin fondo.")
    st.markdown("#### Recepciones")
    receptions=receptions_table(trace)
    if receptions.empty:
        st.caption("Sin recepciones registradas para los pedidos vinculados.")
    else:
        st.dataframe(receptions,width="content",hide_index=True,
                     column_config={"Campo": st.column_config.TextColumn(),
                                    "Valor": st.column_config.TextColumn()},
                     height=min(720,35*(len(receptions)+1)+3),
                     key=f"{widget_prefix}_receptions")
        st.caption("Recepción: número (fecha, Re: cantidad recibida en admisión de entrada, Ap: cantidad aprobada tras el control de calidad). La diferencia Rec − Apr corresponde a unidades que todavía no constan como aprobadas; no implica necesariamente rechazo.")
    st.markdown("#### Entrega real")
    # Reuse the same independently cached manual ledger as Manage PR. Its cache
    # is invalidated after each insertion/anulación; never modify ERP receipts.
    related_prs=linked_receipt_numbers(trace)
    real_deliveries=real_delivery_table(
        trace,hand_deliveries() if related_prs else pd.DataFrame()
    )
    if real_deliveries.empty:
        st.caption("Sin entregas reales registradas para los PR de esta posición SC.")
    else:
        st.dataframe(real_deliveries,use_container_width=True,hide_index=True,
                     height=min(720,35*(len(real_deliveries)+1)+3),
                     key=f"{widget_prefix}_real_delivery")

    # REAC is keyed to the selected SC position; it is not an operational state.
    st.markdown("#### REAC")
    reac_detail=query("""SELECT reac_no AS referencia_reac,
           reac_article AS articulo_reac,po_no AS pedido,
           po_pos AS posicion_pedido
           FROM core.reac_refs
           WHERE snapshot_id=%s AND company=%s AND sc_no=%s AND sc_pos=%s
           ORDER BY reac_no,po_no,po_pos""",
        (sid,line["company"],line["sc_no"],line["sc_pos"]))
    if reac_detail.empty:
        st.caption("Sin referencias REAC para esta posición.")
    else:
        reac_vertical=vertical_records(reac_detail,"REAC",{
            "referencia_reac":"Referencia REAC","articulo_reac":"Artículo REAC",
            "pedido":"Pedido","posicion_pedido":"Posición pedido"})
        st.dataframe(reac_vertical,use_container_width=True,hide_index=True,
                     key=f"{widget_prefix}_reac")
        st.caption("REAC documental: no se infiere cantidad rechazada ni estado de aprobación.")
    
    # INC has no company/SC identifier: link conservatively by PO/position
    # and disclose the article match instead of asserting exact SC ownership.
    st.markdown("#### Incidencias")
    inc_detail=query("""SELECT DISTINCT i.source_line AS fila_origen_inc,
           l.po_no AS pedido,l.po_pos AS posicion_pedido,
           i.record_no AS numero_incidencia,i.sequence_no AS secuencia,
           i.article AS articulo_inc,p.article AS articulo_pedido,
           CASE WHEN i.article=p.article THEN 'Coincide'
                ELSE 'Revisar' END AS coincidencia_articulo,
           i.category AS categoria,i.resolved AS resuelta,
           i.detail AS observaciones
           FROM core.sc_po_links l
           JOIN core.po_lines p ON
             (p.snapshot_id,p.company,p.po_no,p.po_pos)=
             (l.snapshot_id,l.company,l.po_no,l.po_pos)
           JOIN core.incidents i ON
             (i.snapshot_id,i.po_no,i.po_pos)=(l.snapshot_id,l.po_no,l.po_pos)
           WHERE l.snapshot_id=%s AND l.company=%s
             AND l.sc_no=%s AND l.sc_pos=%s
           ORDER BY l.po_no,l.po_pos,i.source_line,i.record_no""",
        (sid,line["company"],line["sc_no"],line["sc_pos"]))
    if inc_detail.empty:
        st.caption("Sin incidencias vinculables a sus posiciones de pedido.")
    else:
        inc_vertical=vertical_records(inc_detail,"INC",{
            "fila_origen_inc":"Fila original INC","pedido":"Pedido",
            "posicion_pedido":"Posición pedido",
            "numero_incidencia":"Número de incidencia",
            "secuencia":"Secuencia","articulo_inc":"Artículo INC",
            "articulo_pedido":"Artículo pedido",
            "coincidencia_articulo":"Coincidencia de artículo",
            "categoria":"Categoría","resuelta":"Resuelta",
            "observaciones":"Observaciones"})
        st.dataframe(inc_vertical,use_container_width=True,hide_index=True,
                     key=f"{widget_prefix}_inc")
        st.caption("INC vinculada por pedido y posición; el fichero INC carece de compañía/SC. Revisar las coincidencias de artículo y cualquier vinculación compartida.")

def load_sc_collection_status(snapshot_id, *, numbers=None, project_name=None):
    """Shared reconciled SQL: one cached query per SC list or project."""
    if (numbers is None) == (project_name is None):
        raise ValueError("Select either SC numbers or one project.")
    condition = "s.sc_no=ANY(%s)" if numbers is not None else "s.project=%s"
    argument = numbers if numbers is not None else project_name
    source_table=("planning.sc_workflow_status" if workflow_ready
                  else "planning.v_sc_coverage")
    status_column="workflow_state" if workflow_ready else "coverage_state"
    return query(f"""SELECT s.company,s.sc_no,s.sc_pos,s.article,
                          s.description,s.project,s.requested_qty,s.ordered_qty,
                          s.received_qty,s.approved_qty,s.{status_column},
                          linked.po_positions,linked.planned_date,linked.pr_numbers
                   FROM {source_table} s
                   """+po_link_overview+f"""
                   WHERE s.snapshot_id=%s AND {condition}
                   ORDER BY s.company,s.sc_no,
                       CASE WHEN btrim(s.sc_pos) ~ '^[0-9]+$'
                           THEN btrim(s.sc_pos)::numeric END NULLS LAST,
                       s.sc_pos""",(snapshot_id,argument))


def render_sc_collection(items, status, scope, collection_id, allow_multi=False):
    """Same two-level SC browsing for Mis SC and project-scoped inventories."""
    context=(sid,collection_id,tuple(items["sc_no"].astype(str)))
    revision=sync_my_sc_context(st.session_state,context,scope=scope)
    today_madrid=datetime.now(ZoneInfo("Europe/Madrid")).date()
    stat_table=group_statistics(items,status,today_madrid)
    sc_event=st.dataframe(
        stat_table,hide_index=True,use_container_width=True,
        column_config={
            "Num SC":st.column_config.TextColumn("Num SC",width="small"),
            "PO asociados":st.column_config.TextColumn("PO asociados",width="medium"),
            "Descripción contextual":st.column_config.TextColumn(
                "Descripción contextual",width="large"
            ),
            **{name:st.column_config.TextColumn(name,width="small")
               for name in ("Pend PO","Pass Date","Full Received","Full Approved")},
        },
        on_select="rerun",selection_mode="multi-row" if allow_multi else "single-row",
        key=f"{scope}_summary_{sid}_{collection_id}_{revision}",
    )
    if sc_event.selection.rows:
        selected_scs=tuple(stat_table.iloc[sorted(sc_event.selection.rows)]["Num SC"].astype(str))
        selected_sc=";".join(selected_scs)
        chosen_items=items.loc[items["sc_no"].astype(str).isin(selected_scs)]
        chosen_status=status.loc[status["sc_no"].astype(str).isin(selected_scs)]
        group_source=group_overview_source(chosen_items,chosen_status)
        group_source=enrich_delivery_status(group_source,sid)
        bulk_view=overview_display(group_source)
        missing=group_source["sc_pos"].isna()
        bulk_view.loc[missing,"SC/Pos"]=group_source.loc[missing,"sc_no"]
        st.markdown("#### Posiciones SC")
        st.caption(f"{len(bulk_view)} posiciones o referencias. "
                   "Selecciona una posición para consultar su detalle.")
        event_group=st.dataframe(
            format_sc_quantities(bulk_view.style).apply(
                overview_row_style,axis=1,today=today_madrid
            ),
            hide_index=True,use_container_width=True,
            column_config=overview_column_config(),
            on_select="rerun",selection_mode="single-row",
            key=f"{scope}_positions_{sid}_{collection_id}_{revision}_{selected_sc}",
        )
        sc_export_button(
            bulk_view,
            f"{scope}_sc_{selected_sc}_snapshot_{sid}.csv",
            f"export_{scope}_{sid}_{collection_id}_{revision}_{selected_sc}",
        )
        render_my_sc_timeline_control(
            group_source,sid,collection_id,revision,selected_sc,today_madrid,
            scope=scope
        )
        if event_group.selection.rows:
            line=group_source.iloc[event_group.selection.rows[0]]
            if pd.isna(line.get("company")) or pd.isna(line.get("sc_pos")):
                st.info("Esta SC no figura en el snapshot seleccionado; no hay detalle que consultar.")
            else:
                render_sc_detail(line,sid,context="group")



with tab1:
    if workflow_ready:
        states=query("SELECT workflow_state,count(*) AS n FROM planning.sc_workflow_status WHERE "+where+" GROUP BY workflow_state ORDER BY n DESC",tuple(params))
        total=int(states["n"].sum()) if not states.empty else 0
        cancelled=int(states.loc[states.workflow_state=="SC anulada","n"].sum()) if not states.empty else 0
        complete=int(states.loc[states.workflow_state=="Completado","n"].sum()) if not states.empty else 0
        uncertain=int(states.loc[states.workflow_state=="Pendiente conciliación","n"].sum()) if not states.empty else 0
        for col,(label,value) in zip(st.columns(4),[("Líneas SC",total),("Recepciones completadas",complete),("SC anuladas",cancelled),("Pendientes conciliación",uncertain)]):
            col.metric(label,value)
        states_display=states.assign(workflow_state=states["workflow_state"].map(present_state))
        st.plotly_chart(px.bar(states_display,x="workflow_state",y="n",title="Estado de tramitación por línea SC",labels={"workflow_state":"Estado","n":"Líneas SC"}),use_container_width=True)
        st.caption("Las SC anuladas no se computan como pendientes de pedido. Estados basados en evidencias del snapshot.")
    else:
        st.info("Clasificación operativa pendiente de cálculo para este snapshot. Ejecuta la migración 007 y scripts/build_sc_workflow.py --snapshot ID --commit.")
        metrics=query("SELECT count(*) AS n_sc, count(*) FILTER (WHERE coverage_state='complete') AS completas, count(*) FILTER (WHERE coverage_state='partial') AS parciales, count(*) FILTER (WHERE coverage_state='pending_reconciliation') AS inciertas FROM planning.v_sc_coverage WHERE "+where,tuple(params))
        if not metrics.empty:
            m=metrics.iloc[0]
            for col,(label,value) in zip(st.columns(4),[("Líneas SC",m.n_sc),("Cobertura completa",m.completas),("Cobertura parcial",m.parciales),("Sin conciliar",m.inciertas)]):
                col.metric(label,int(value))
with tab2:
    with st.form("sc_lookup_form"):
        search=st.text_input("Buscar SC",key="sc_search",
                             placeholder="SC separadas por ;")
        submitted=st.form_submit_button("Consultar SC")
    if submitted:
        try:
            st.session_state["sc_lookup_selected"]=(sid,parse_identifiers(search))
        except ValueError as exc:
            st.session_state.pop("sc_lookup_selected",None)
            st.warning(str(exc))
    selected=st.session_state.get("sc_lookup_selected")
    if selected and selected[0]==sid:
        sc_numbers=selected[1]
        sc_number=";".join(sc_numbers)
        # The sidebar project filter intentionally does not restrict SC lookup:
        # the user must see every position of the requested SC.
        # One row per SC position; PO/Pos may hold several linked orders.
        # The earliest planned PO date is used as the deadline indicator.
        if workflow_ready:
            overview=query("""SELECT s.company,s.sc_no,s.sc_pos,s.article,s.description,
                    s.project,s.requested_qty,s.ordered_qty,s.received_qty,s.approved_qty,
                    s.workflow_state,linked.po_positions,linked.planned_date,linked.pr_numbers
                    FROM planning.sc_workflow_status s
                    """+po_link_overview+"""
                    WHERE s.snapshot_id=%s AND s.sc_no=ANY(%s)
                    ORDER BY s.company, CASE WHEN btrim(s.sc_pos) ~ '^[0-9]+$'
                      THEN btrim(s.sc_pos)::numeric END NULLS LAST,s.sc_pos""",(sid,list(sc_numbers)))
        else:
            overview=query("""SELECT s.company,s.sc_no,s.sc_pos,s.article,s.description,
                    s.project,s.requested_qty,s.ordered_qty,s.received_qty,s.approved_qty,
                    s.coverage_state,linked.po_positions,linked.planned_date,linked.pr_numbers
                    FROM planning.v_sc_coverage s
                    """+po_link_overview+"""
                    WHERE s.snapshot_id=%s AND s.sc_no=ANY(%s)
                    ORDER BY s.company, CASE WHEN btrim(s.sc_pos) ~ '^[0-9]+$'
                      THEN btrim(s.sc_pos)::numeric END NULLS LAST,s.sc_pos""",(sid,list(sc_numbers)))
        overview=ordered_sc_rows(overview,sc_numbers)
        if overview.empty:
            st.info("No se encontraron posiciones para las SC indicadas en el snapshot seleccionado.")
        else:
            st.caption(f"{len(sc_numbers)} SC consultadas · {len(overview)} posiciones. Selecciona una fila para ver su detalle.")
            st.caption("PO/Pos muestra todos los pedidos asociados. fecha_plan corresponde a la fecha planificada más próxima entre ellos. Para Material sin recibir: rojo si vencida, amarillo si faltan de 0 a 7 días naturales y verde si faltan más de 7 días.")
            # Preserve the original result for exact company/SC/position lookup.
            # The displayed DataFrame adds a status-symbol column without altering selection.
            overview=enrich_delivery_status(overview,sid)
            visible_overview=overview_display(overview)
            madrid_today=datetime.now(ZoneInfo("Europe/Madrid")).date()
            event=st.dataframe(
                format_sc_quantities(visible_overview.style).apply(
                    overview_row_style,axis=1,today=madrid_today
                ),use_container_width=True,hide_index=True,
                column_config=overview_column_config(),
                on_select="rerun",selection_mode="single-row",
                key=f"sc_overview_{sid}_{sc_number}",
            )
            sc_export_button(visible_overview,
                             f"seguimiento_sc_snapshot_{sid}.csv",
                             f"export_sc_{sid}_{sc_number}")
            # State belongs only to this SC and snapshot, not Group SC.
            sync_context(st.session_state,"sc",(sid,sc_numbers))
            st.button(
                "Ocultar cronograma" if timeline_visible(st.session_state,"sc")
                else "Mostrar cronograma",key="sc_timeline_toggle",
                on_click=toggle_timeline,args=(st.session_state,"sc")
            )
            if timeline_visible(st.session_state,"sc"):
                timeline_cached=st.session_state.get("sc_timeline_data")
                if timeline_cached is None:
                    source_table=("planning.sc_workflow_status" if workflow_ready
                                  else "planning.v_sc_coverage")
                    timeline_data=query(f"""SELECT s.company,s.sc_no,s.sc_pos,
                        timeline_dates.approval_raw,timeline_dates.approval_distinct,
                        timeline_dates.original_plan_raw,timeline_dates.original_plan_distinct,
                        timeline_dates.po_approval_raw,timeline_dates.po_approval_distinct,
                        receipt_closure.receipt_events
                        FROM {source_table} s
                        """+po_link_summary+"""
                        WHERE s.snapshot_id=%s AND s.sc_no=ANY(%s)
                        ORDER BY s.company,s.sc_no,s.sc_pos""",(sid,list(sc_numbers)))
                    st.session_state["sc_timeline_data"]=timeline_data
                    timeline_cached=timeline_data
                sc_timeline_source=overview.merge(
                    timeline_cached,on=["company","sc_no","sc_pos"],
                    how="left",sort=False,validate="one_to_one"
                )
                # Reuse the exact PR ownership query and cached active
                # manual ledger used by Manage PR; no write or group changes.
                sc_timeline_source.attrs["physical_ledger"]=hand_deliveries()
                sc_timeline_source.attrs["receipt_links"]=_receipt_links_for_sc(
                    sid,tuple(sorted(set(overview["sc_no"].dropna().astype(str))))
                )
                render_planning_timeline(sc_timeline_source,madrid_today,
                                         f"sc_{sid}_{sc_number}")
            selected_rows=event.selection.rows
            if selected_rows:
                line=overview.iloc[selected_rows[0]]
                render_sc_detail(line, sid, context="seguimiento")
    elif not submitted:
        st.caption("Introduce una o varias SC separadas por ; y pulsa Consultar SC.")

# Shared, read-only group catalogue. Admin privileges are evaluated only in Manage.
try:
    groups=group_catalogue()
except psycopg.Error:
    groups=pd.DataFrame(columns=["id","name","description"])


with tab3:
    st.subheader("Mis SC")
    st.caption("Resumen y detalle de compras, recepción y aprobación por SC del snapshot seleccionado.")
    if MY_SC_GROUP_ID not in groups["id"].tolist():
        st.error("No se encuentra el grupo interno Mis SC; no se modifican las SC existentes.")
    else:
        group_id=MY_SC_GROUP_ID
        items=group_items(group_id)
        if items.empty:
            st.info("Este grupo todavía no tiene SC asociadas.")
        else:
            group_key=(sid,group_id,tuple(items["sc_no"].astype(str).tolist()))
            stats_saved=st.session_state.get("group_statistics_result")
            if not stats_saved or stats_saved[0]!=group_key:
                group_status=load_sc_collection_status(
                    sid,numbers=items["sc_no"].astype(str).tolist()
                )
                st.session_state["group_statistics_result"]=(group_key,group_status)
                stats_saved=st.session_state["group_statistics_result"]
            render_sc_collection(items,stats_saved[1],"my_sc",group_id,allow_multi=True)


# Loading the project report is independent and only runs when its tab is open.
if tab8.open:
    with tab8:
        st.subheader("Proyectos")
        project_options=projects["project"].astype(str).tolist() if not projects.empty else []
        if not project_options:
            st.info("El snapshot seleccionado no contiene proyectos.")
        else:
            last_key=f"project_sc_last_{sid}"
            previous=st.session_state.get(last_key)
            chosen_project=st.selectbox(
                "Proyecto",project_options,
                index=project_options.index(previous) if previous in project_options else None,
                placeholder="Selecciona un proyecto",
                key=f"project_sc_select_{sid}"
            )
            if chosen_project is not None:
                st.session_state[last_key]=chosen_project
                project_status=load_sc_collection_status(
                    sid,project_name=chosen_project
                )
                if project_status.empty:
                    st.info("No hay posiciones SC para este proyecto.")
                else:
                    project_items=(project_status[["sc_no","description"]]
                        .drop_duplicates(subset="sc_no")
                        .rename(columns={"description":"context_description"}))
                    render_sc_collection(
                        project_items,project_status,"project_sc",chosen_project
                    )

with tab4:
    st.subheader("Manage SC")
    st.caption("Administración de líneas de Mis SC. Requiere acceso de administrador.")
    try:
        auth_configured=bool(st.secrets.get("auth"))
        admin_emails=str(st.secrets.get("BULK_ADMIN_EMAILS",""))
        admin_dsn=st.secrets.get("BULK_ADMIN_DATABASE_URL")
    except (KeyError,FileNotFoundError):
        auth_configured=False
        admin_emails=""
        admin_dsn=None
    identity=st.user.to_dict() if auth_configured else {}
    admin=is_bulk_admin(identity,admin_emails) and bool(admin_dsn)

    if auth_configured:
        if identity.get("is_logged_in"):
            if st.button("Cerrar sesión de administrador",key="bulk_logout"):
                st.logout()
        elif st.button("Iniciar sesión con Google",key="bulk_login"):
            st.login("google")
    if not admin:
        st.info("La gestión requiere una cuenta administradora verificada y la conexión de escritura restringida.")
    else:
        if MY_SC_GROUP_ID not in groups["id"].tolist():
            st.error("No se encuentra el grupo interno Mis SC.")
        else:
            group_id_manage=MY_SC_GROUP_ID
            items_manage=group_items(group_id_manage)
            st.caption("Edita las celdas directamente. Se guardan al confirmar la edición.")
            draft_key=f"manage_grid_drafts_{group_id_manage}"
            revision_key=f"manage_grid_revision_{group_id_manage}"
            st.session_state.setdefault(draft_key,{})
            st.session_state.setdefault(revision_key,0)

            def _refresh_manage():
                group_items.clear()
                st.session_state.pop("bulk_result",None)
                st.session_state.pop("group_statistics_result",None)
                st.session_state[revision_key]+=1

            @st.dialog("Confirmar borrado")
            def _confirm_remove_item(item_id, sc_number):
                st.write(f"¿Eliminar la SC **{sc_number}** de este grupo?")
                st.caption("No se modificarán los registros originales del ERP.")
                cancel_col,confirm_col=st.columns(2)
                with cancel_col:
                    if st.button("Cancelar",key=f"grid_cancel_{group_id_manage}_{item_id}",
                                 use_container_width=True):
                        st.rerun()
                with confirm_col:
                    if st.button("Confirmar borrado",key=f"grid_confirm_{group_id_manage}_{item_id}",
                                 type="primary",use_container_width=True):
                        try:
                            write_bulk(admin_dsn,identity,admin_emails,"remove_item",
                                       group_id=group_id_manage,item_id=item_id)
                        except (ValueError,psycopg.Error,PermissionError,RuntimeError) as exc:
                            st.error(f"No se pudo eliminar: {type(exc).__name__}")
                        else:
                            _refresh_manage()
                            st.rerun()

            @st.fragment
            def render_manage_grid():
                # The hidden row id is immutable; SC is text to retain leading zeros.
                items_manage=group_items(group_id_manage)
                rows=items_manage[["id","sc_no","context_description"]].copy()
                rows["id"]=rows["id"].astype(int)
                rows["sc_no"]=rows["sc_no"].astype(str)
                rows["context_description"]=rows["context_description"].astype(str)
                for draft_id,draft in st.session_state[draft_key].items():
                    rows.loc[len(rows)]=[draft_id,draft["sc_no"],draft["context_description"]]
                rows.insert(0,"delete","X")

                # AG Grid's React wrapper must receive a string, not an HTMLButtonElement.
                # Event handling stays on cellClicked (the click bubbles from the button).
                # Plain text avoids DOM/HTML escaping and React #31 in AG Grid cells.
                # The cell itself receives cellClicked; no custom renderer required.
                collect_event=JsCode("""
                    function({streamlitRerunEventTriggerName,eventData}) {
                        if (!eventData || !eventData.data) return null;
                        const row=eventData.data;
                        const col=eventData.column ? eventData.column.getColId() : '';
                        if (streamlitRerunEventTriggerName === 'cellClicked' && col === 'delete')
                            return {type:'delete',id:row.id};
                        if (streamlitRerunEventTriggerName === 'cellValueChanged'
                            && (col === 'sc_no' || col === 'context_description'))
                            return {type:'edit',id:row.id,field:col,value:String(eventData.newValue ?? '')};
                        return null;
                    }
                """)
                should_return=JsCode("""
                    function({streamlitRerunEventTriggerName,eventData}) {
                        if (!eventData || !eventData.data) return false;
                        const col=eventData.column ? eventData.column.getColId() : '';
                        return (streamlitRerunEventTriggerName === 'cellValueChanged'
                                && (col === 'sc_no' || col === 'context_description'))
                               || (streamlitRerunEventTriggerName === 'cellClicked'
                                   && col === 'delete');
                    }
                """)
                grid_options={
                    "columnDefs":[
                        {"field":"delete","headerName":"","width":38,"minWidth":38,"maxWidth":38,
                         "pinned":"left","editable":False,"sortable":False,"resizable":False,
                         "cellStyle":{"color":"#B91C1C","fontWeight":"700","textAlign":"center",
                                      "cursor":"pointer","paddingLeft":"0","paddingRight":"0"}},
                        {"field":"sc_no","headerName":"SC","minWidth":110,"width":170,
                         "editable":True,"cellDataType":"text"},
                        {"field":"context_description","headerName":"Descripción contextual",
                         "minWidth":160,"flex":1,"editable":True,"cellDataType":"text"},
                    ],
                    "defaultColDef":{"sortable":False,"filter":False,"resizable":True,
                                     "singleClickEdit":True},
                    "rowHeight":32,"headerHeight":32,
                    "getRowId":JsCode("function(p){ return String(p.data.id); }"),
                    "suppressRowClickSelection":True,
                    "stopEditingWhenCellsLoseFocus":True,
                    "ensureDomOrder":True,
                    "suppressMovableColumns":True,
                    "suppressCellFocus":False,
                }
                error_key=f"manage_grid_error_{group_id_manage}"
                if st.session_state.get(error_key):
                    st.error(st.session_state.pop(error_key))
                st.markdown("**SC del grupo**")
                grid_result=AgGrid(
                    rows,gridOptions=grid_options,
                    height=min(450,40+max(1,len(rows))*32),
                    theme="streamlit",allow_unsafe_jscode=True,
                    enable_enterprise_modules=False,
                    data_return_mode=DataReturnMode.CUSTOM,
                    custom_jscode_for_grid_return=collect_event,
                    should_grid_return=should_return,
                    update_on=["cellValueChanged","cellClicked"],
                    key=f"manage_grid_{group_id_manage}_{st.session_state[revision_key]}",
                    show_toolbar=False,show_search=False,show_download_button=False,
                    server_sync_strategy="server_wins",
                    custom_css={
                        ".ag-root-wrapper":{"borderRadius":"0px !important"},
                        ".ag-cell":{"borderRadius":"0px !important","paddingTop":"0px","paddingBottom":"0px"},
                        ".ag-row":{"borderBottom":"1px solid var(--ag-border-color)"},
                    },
                )
                event=parse_manage_event(grid_result.raw_data if hasattr(grid_result,"raw_data") else None)
                if event:
                    row_id=event["id"]
                    if event["type"]=="delete":
                        if row_id < 0:
                            st.session_state[draft_key].pop(row_id,None)
                            st.session_state[revision_key]+=1
                            st.rerun(scope="fragment")
                        matched=items_manage.loc[items_manage["id"]==row_id]
                        if len(matched)==1:
                            _confirm_remove_item(row_id,str(matched.iloc[0]["sc_no"]))
                    elif row_id < 0:
                        draft=st.session_state[draft_key].get(row_id)
                        if draft is not None:
                            draft,complete=apply_draft_edit(draft,event)
                            st.session_state[draft_key][row_id]=draft
                            if complete:
                                try:
                                    write_bulk(admin_dsn,identity,admin_emails,"insert_item",
                                               group_id=group_id_manage,sc_no=draft["sc_no"],
                                               description=draft["context_description"])
                                except ValueError as exc:
                                    st.error(str(exc))
                                except (psycopg.Error,PermissionError,RuntimeError) as exc:
                                    st.error(f"No se pudo añadir la SC: {type(exc).__name__}")
                                else:
                                    st.session_state[draft_key].pop(row_id,None)
                                    _refresh_manage()
                                    st.rerun(scope="fragment")
                    else:
                        try:
                            sc_new,desc_new,unchanged=valid_existing_edit(event,items_manage)
                            if not unchanged:
                                write_bulk(admin_dsn,identity,admin_emails,"edit_item",
                                           group_id=group_id_manage,item_id=row_id,
                                           sc_no=sc_new,description=desc_new)
                        except ValueError as exc:
                            st.session_state[error_key]=str(exc)
                            st.session_state[revision_key]+=1
                            st.rerun(scope="fragment")
                        except (psycopg.Error,PermissionError,RuntimeError) as exc:
                            st.session_state[error_key]=f"No se pudo guardar: {type(exc).__name__}"
                            st.session_state[revision_key]+=1
                            st.rerun(scope="fragment")
                        else:
                            if not unchanged:
                                _refresh_manage()
                                st.rerun(scope="fragment")

                if st.button("Añadir nueva SC",icon=":material/add:",
                             key=f"manage_grid_add_{group_id_manage}"):
                    draft_id=-int(st.session_state.get("manage_grid_counter",0)+1)
                    st.session_state["manage_grid_counter"]=-draft_id
                    st.session_state[draft_key][draft_id]={"sc_no":"","context_description":""}
                    st.session_state[revision_key]+=1
                    st.rerun(scope="fragment")

            render_manage_grid()


with tab5:
    st.subheader("Manage PR")
    try:
        pr_auth_configured=bool(st.secrets.get("auth"))
        pr_admin_emails=str(st.secrets.get("BULK_ADMIN_EMAILS",""))
        pr_admin_dsn=st.secrets.get("BULK_ADMIN_DATABASE_URL")
    except (KeyError,FileNotFoundError):
        pr_auth_configured=False
        pr_admin_emails=""
        pr_admin_dsn=None
    pr_identity=st.user.to_dict() if pr_auth_configured else {}
    pr_admin=is_bulk_admin(pr_identity,pr_admin_emails) and bool(pr_admin_dsn)
    if pr_auth_configured and not pr_identity.get("is_logged_in"):
        if st.button("Iniciar sesión con Google",key="pr_login"):
            st.login("google")
    if not pr_admin:
        st.info("Manage PR requiere la misma cuenta administradora verificada que Manage SC.")
    else:
        @st.dialog("Confirmar entrega física")
        def confirm_hand_delivery(pr,qty,day,nbi,warnings):
            st.write(f"Registrar **PR {pr}**, **Qty {str(qty).replace('.', ',')}**, **{day.strftime('%d/%m/%Y')}**, **NBI {nbi}**.")
            for warning in warnings:
                st.warning(warning)
            st.caption("Esta operación no modifica el ERP ni las existencias de almacén.")
            left,right=st.columns(2)
            with left:
                if st.button("Cancelar",key="pr_cancel_insert",use_container_width=True):
                    st.session_state["pr_grid_revision"]=st.session_state.get("pr_grid_revision",0)+1
                    st.rerun()
            with right:
                if st.button("Confirmar entrega",key="pr_confirm_insert",type="primary",
                             use_container_width=True):
                    try:
                        write_hand_delivery(pr_admin_dsn,pr_identity,pr_admin_emails,"insert",
                                            pr_no=pr,quantity=str(qty),delivery_date=day,
                                            received_by_nbi=nbi,
                                            today=datetime.now(ZoneInfo("Europe/Madrid")).date())
                    except (ValueError,psycopg.Error,PermissionError,RuntimeError) as exc:
                        st.error(f"No se pudo registrar: {str(exc) if isinstance(exc,ValueError) else type(exc).__name__}")
                    else:
                        hand_deliveries.clear()
                        st.session_state["pr_grid_revision"]=st.session_state.get("pr_grid_revision",0)+1
                        st.session_state["pr_notice"]="Entrega física registrada."
                        st.rerun()

        @st.dialog("Anular entrega física")
        def confirm_void_hand_delivery(entry_id,pr,qty,day):
            st.write(f"¿Anular la entrega de **PR {pr}**, Qty **{qty}**, del **{day}**?")
            st.caption("La entrada permanecerá en el histórico de auditoría.")
            left,right=st.columns(2)
            with left:
                if st.button("Cancelar",key=f"pr_cancel_void_{entry_id}",use_container_width=True):
                    st.session_state["pr_grid_revision"]=st.session_state.get("pr_grid_revision",0)+1
                    st.rerun()
            with right:
                if st.button("Confirmar anulación",key=f"pr_confirm_void_{entry_id}",
                             type="primary",use_container_width=True):
                    try:
                        write_hand_delivery(pr_admin_dsn,pr_identity,pr_admin_emails,"void",
                                            entry_id=entry_id)
                    except (ValueError,psycopg.Error,PermissionError,RuntimeError) as exc:
                        st.error(f"No se pudo anular: {str(exc) if isinstance(exc,ValueError) else type(exc).__name__}")
                    else:
                        hand_deliveries.clear()
                        st.session_state["pr_grid_revision"]=st.session_state.get("pr_grid_revision",0)+1
                        st.session_state["pr_notice"]="Entrega anulada; histórico conservado."
                        st.rerun()

        @st.fragment
        def render_hand_deliveries():
            from src.quantity_format import format_quantity
            if st.session_state.get("pr_notice"):
                st.success(st.session_state.pop("pr_notice"))
            today=datetime.now(ZoneInfo("Europe/Madrid")).date()
            ledger=hand_deliveries()
            st.markdown("**Importación múltiple de PR**")
            if st.session_state.pop("pr_batch_clear_input",False):
                st.session_state["pr_batch_input"]=""
            bulk_text=st.text_area(
                "Lista de entregas",
                placeholder="769071;3;06/11/2026;8579;769072;20;06/11/2026;8579",
                height=110,max_chars=MAX_CHARACTERS,key="pr_batch_input",
            )
            if st.button("Validar y ver vista previa",key="pr_batch_validate"):
                try:
                    candidate=parse_pr_batch(bulk_text,today=today)
                    prs=sorted({record[0] for record in candidate})
                    erp_frame=query(
                        """SELECT receipt_no,count(*) AS n,
                                  sum(approved_qty) AS approved_qty
                           FROM core.receipts
                           WHERE snapshot_id=%s AND receipt_no=ANY(%s)
                           GROUP BY receipt_no""", (sid,prs),
                    )
                    erp_map={str(r["receipt_no"]):r for r in erp_frame.to_dict("records")}
                    notes=batch_warnings(candidate,ledger.to_dict("records"),erp_map)
                    st.session_state["pr_batch_preview"]={
                        "text":bulk_text,"snapshot_id":sid,"records":candidate,
                        "digest":batch_digest(candidate),"warnings":notes,
                    }
                    st.session_state["pr_batch_ack"]=False
                except ValueError as exc:
                    st.session_state.pop("pr_batch_preview",None)
                    st.error(str(exc))
            preview=st.session_state.get("pr_batch_preview")
            if preview and (preview["text"]!=bulk_text or preview["snapshot_id"]!=sid):
                # Never confirm changed or snapshot-mismatched input.
                st.session_state.pop("pr_batch_preview",None)
                preview=None
                st.info("Texto o snapshot cambiado: vuelve a validar.")
            if preview:
                st.markdown(f"**Vista previa · {len(preview['records'])} entregas**")
                display=pd.DataFrame(
                    [(pr,format_quantity(qty),day.strftime("%d/%m/%Y"),nbi)
                     for pr,qty,day,nbi in preview["records"]],
                    columns=["PR","Qty","Fecha entrega","Recibido por NBI"],
                )
                st.dataframe(display,use_container_width=True,hide_index=True,
                             height=min(380,38+len(display)*35))
                notes=preview["warnings"]
                if notes:
                    st.warning(f"{len(notes)} advertencias. Revisa los casos antes de confirmar.")
                    for note in notes[:20]:
                        st.caption("• "+note)
                    if len(notes)>20:
                        st.caption(f"Y {len(notes)-20} advertencias adicionales.")
                    acknowledge=st.checkbox("He revisado las advertencias y confirmo el lote",
                                            key="pr_batch_ack")
                else:
                    acknowledge=True
                    st.success("Formato validado. No se han detectado advertencias.")
                if st.button("Confirmar e importar lote",type="primary",
                             disabled=not acknowledge,key="pr_batch_confirm"):
                    try:
                        current=parse_pr_batch(bulk_text,today=today)
                        if batch_digest(current)!=preview["digest"]:
                            raise ValueError("La lista cambió después de la vista previa.")
                        result=insert_pr_batch(
                            pr_admin_dsn,pr_identity,pr_admin_emails,current,
                            expected_digest=preview["digest"],today=today,
                        )
                    except (ValueError,psycopg.Error,PermissionError,RuntimeError) as exc:
                        st.error(str(exc) if isinstance(exc,ValueError) else
                                 f"No se pudo importar el lote: {type(exc).__name__}")
                    else:
                        st.session_state.pop("pr_batch_preview",None)
                        st.session_state["pr_batch_clear_input"]=True
                        if result["inserted"]:
                            hand_deliveries.clear()
                            st.session_state["pr_notice"]=(
                                f"Lote #{result['batch_id']} importado: "
                                f"{result['count']} entregas.")
                        else:
                            st.session_state["pr_notice"]=(
                                "Este lote ya estaba importado. No se han duplicado entregas.")
                        st.session_state["pr_grid_revision"]=st.session_state.get("pr_grid_revision",0)+1
                        st.rerun()

            with st.expander("Registro unitario de PR",expanded=False):
                with st.form("pr_add_delivery",clear_on_submit=True):
                    a,b,c,d=st.columns([2,1,2,2],gap="small")
                    with a:
                        entered_pr=st.text_input("PR",placeholder="Número de parte")
                    with b:
                        entered_qty=st.text_input("Qty",placeholder="0,00")
                    with c:
                        entered_date=st.date_input("Fecha entrega",value=today,
                                                   format="DD/MM/YYYY",max_value=today)
                    with d:
                        entered_nbi=st.text_input("Recibido por NBI",placeholder="NBI",max_chars=40)
                    submitted=st.form_submit_button("Añadir entrega",icon=":material/add:")
                if submitted:
                    try:
                        pr=normalize_pr(entered_pr)
                        qty=normalize_quantity(entered_qty)
                        day=normalize_delivery_date(entered_date,today=today)
                        nbi=normalize_nbi(entered_nbi)
                        warnings=[]
                        if duplicate_warning(ledger.to_dict("records"),pr,qty,day,today=today):
                            warnings.append("Ya existe una entrega activa con el mismo PR, Qty y fecha. Comprueba que no es un duplicado.")
                        # Snapshot-specific cross-check is advisory only; manual history
                        # must survive later imports and unknown ERP PRs.
                        erp=query("""SELECT count(*) AS n,
                                            sum(delivered_qty) AS received_qty,
                                            sum(approved_qty) AS approved_qty
                                     FROM core.receipts
                                     WHERE snapshot_id=%s AND receipt_no=%s""",(sid,pr))
                        if not erp.empty:
                            evidence=erp.iloc[0]
                            if int(evidence["n"])==0:
                                warnings.append("PR no encontrado en el snapshot seleccionado. Se registrará pendiente de conciliación.")
                            elif int(evidence["n"])>1:
                                warnings.append("PR con varios movimientos ERP; revisar antes de comparar cantidades.")
                            else:
                                from decimal import Decimal
                                registered=sum((Decimal(str(x["quantity"])) for x in ledger.to_dict("records")
                                                if str(x["pr_no"])==pr),Decimal("0"))
                                approved=evidence["approved_qty"]
                                if approved is not None and not pd.isna(approved) and registered+qty>approved:
                                    warnings.append("La cantidad acumulada entregada en mano supera la cantidad aprobada ERP del snapshot. Verifica el PR.")
                        confirm_hand_delivery(pr,qty,day,nbi,warnings)
                    except ValueError as exc:
                        st.error(str(exc))
            st.markdown("**Entregas reales registradas**")
            if ledger.empty:
                st.caption("Sin entregas físicas registradas.")
            else:
                # Enforce newest actual delivery date first, then newest entry
                # for equal dates, even if the cached DataFrame order changes.
                visible=ledger.sort_values(
                    ["delivery_date","id"],ascending=[False,False],kind="stable"
                )[["id","pr_no","quantity","delivery_date","received_by_nbi",
                   "erp_traceability_comment"]].copy()
                # Read the latest validated ERP snapshot regardless of the user's
                # historical selection in the rest of the dashboard.
                current_erp_snapshot=latest_snapshot_id(available_snapshots())
                pr_numbers=tuple(sorted(set(visible["pr_no"].astype(str))))
                try:
                    relation_frame=query(PR_RELATIONS_SQL,(current_erp_snapshot,list(pr_numbers)))
                    resolved=resolve_pr_relations(pr_numbers,relation_frame.to_dict("records"))
                except (psycopg.Error,KeyError,ValueError):
                    st.warning("Trazabilidad no disponible; se muestran los datos manuales.")
                    resolved={pr:{"Description":"—","Proyecto":"—","Pedido/pos":"—",
                                  "Proveedor":"—","Observaciones":"Consulta de trazabilidad no disponible"}
                              for pr in pr_numbers}
                for column in ("Description","Proyecto","Pedido/pos","Proveedor","Observaciones"):
                    visible[column]=visible["pr_no"].astype(str).map(lambda pr:resolved[pr][column])
                # Retain the audited backfill annotation even when a newer snapshot
                # supplies the currently displayed purchase descriptions.
                def comments_for_row(row):
                    history=row["erp_traceability_comment"]
                    history="" if pd.isna(history) else str(history).strip()
                    current=str(row["Observaciones"] or "").strip()
                    return " · ".join(part for part in (current,history) if part)
                visible["Observaciones"]=visible.apply(comments_for_row,axis=1)
                visible=visible.drop(columns=["erp_traceability_comment"])
                visible["received_by_nbi"]=visible["received_by_nbi"].fillna("—").astype(str)
                visible["quantity"]=visible["quantity"].map(format_quantity)
                visible["delivery_date"]=visible["delivery_date"].map(lambda x:x.strftime("%d/%m/%Y"))
                visible.insert(0,"delete","X")
                event_js=JsCode("""
                    function({streamlitRerunEventTriggerName,eventData}) {
                        if (streamlitRerunEventTriggerName!=='cellClicked' || !eventData ||
                            !eventData.data || !eventData.column ||
                            eventData.column.getColId()!=='delete') return null;
                        return {id:eventData.data.id};
                    }
                """)
                should_js=JsCode("""
                    function({streamlitRerunEventTriggerName,eventData}) {
                        return streamlitRerunEventTriggerName==='cellClicked' &&
                          !!eventData && !!eventData.column &&
                          eventData.column.getColId()==='delete';
                    }
                """)
                options={
                    "columnDefs":[
                        {"field":"delete","headerName":"","width":38,"minWidth":38,"maxWidth":38,
                         "pinned":"left","sortable":False,"resizable":False,
                         "cellStyle":{"color":"#B91C1C","fontWeight":"700",
                                      "textAlign":"center","cursor":"pointer",
                                      "paddingLeft":"0","paddingRight":"0"}},
                        {"field":"pr_no","headerName":"PR","minWidth":110,"flex":2},
                        {"field":"quantity","headerName":"Qty","minWidth":90,"flex":1,
                         "comparator":JsCode("""
                             function(a,b) {
                                 return Number(String(a).replace(',', '.'))-
                                        Number(String(b).replace(',', '.'));
                             }
                         """)},
                        {"field":"Description","headerName":"Description","minWidth":280,"flex":4,
                         "tooltipField":"Description"},
                        {"field":"Proyecto","headerName":"Proyecto","minWidth":110,"flex":1},
                        {"field":"Pedido/pos","headerName":"Pedido/pos","minWidth":120,"flex":1.3},
                        {"field":"Proveedor","headerName":"Proveedor (nombre)","minWidth":230,"flex":3,
                         "tooltipField":"Proveedor"},
                        {"field":"delivery_date","headerName":"Fecha entrega","minWidth":140,"flex":2,
                         "sortable":True,"sort":"desc",
                         "comparator":JsCode("""
                            function(a,b) {
                                const order = value => {
                                    if (typeof value !== 'string') return 0;
                                    const parts = value.split('/');
                                    if (parts.length !== 3) return 0;
                                    return Number(parts[2])*10000+
                                           Number(parts[1])*100+Number(parts[0]);
                                };
                                return order(a)-order(b);
                            }
                         """)},
                        {"field":"received_by_nbi","headerName":"NBI","minWidth":95,"flex":1},
                        {"field":"Observaciones","headerName":"Observaciones","minWidth":260,"flex":3,
                         "tooltipField":"Observaciones"},
                    ],
                    "defaultColDef":{"editable":False,"filter":False,"sortable":True,
                                     "resizable":True},
                    "rowHeight":32,"headerHeight":32,
                    "getRowId":JsCode("function(p){return String(p.data.id);}"),
                    "suppressMovableColumns":True
                }
                result=AgGrid(
                    visible,gridOptions=options,
                    height=min(480,40+len(visible)*32),
                    theme="streamlit",allow_unsafe_jscode=True,
                    enable_enterprise_modules=False,
                    data_return_mode=DataReturnMode.CUSTOM,
                    custom_jscode_for_grid_return=event_js,
                    should_grid_return=should_js,
                    update_on=["cellClicked"],
                    key=f"pr_hand_delivery_grid_{st.session_state.get('pr_grid_revision',0)}",
                    show_toolbar=False,show_search=False,show_download_button=False,
                    server_sync_strategy="server_wins",
                    custom_css={".ag-root-wrapper":{"borderRadius":"0px !important"}},
                )
                selected=result.raw_data if hasattr(result,"raw_data") else None
                if isinstance(selected,dict) and str(selected.get("id","")).isdigit():
                    entry=ledger.loc[ledger["id"]==int(selected["id"])]
                    if len(entry)==1:
                        item=entry.iloc[0]
                        confirm_void_hand_delivery(int(item["id"]),str(item["pr_no"]),
                                                   format_quantity(item["quantity"]),
                                                   item["delivery_date"].strftime("%d/%m/%Y"))
        render_hand_deliveries()


# Exact inverse lookup reuses the verified SC detail; no PR reads by default.
with tab6:
    st.subheader("Seguimiento PR")
    with st.form("pr_lookup_form"):
        pr_input=st.text_input("Número exacto de PR",key="pr_lookup_input",
                               placeholder="PR separados por ;")
        submitted=st.form_submit_button("Consultar PR")
    if submitted:
        try:
            st.session_state["pr_lookup_selected"]=(sid,parse_identifiers(pr_input))
        except ValueError as exc:
            st.session_state.pop("pr_lookup_selected",None)
            st.warning(str(exc))
    selected=st.session_state.get("pr_lookup_selected")
    if selected and selected[0]==sid:
        pr_numbers=selected[1]
        matches=query(PR_LOOKUP_BATCH_SQL,(sid,list(pr_numbers)))
        owners,issues=resolve_pr_batch(pr_numbers,matches.to_dict("records"))
        for issue in issues:
            st.warning(issue)
        if owners:
            sc_numbers=tuple(dict.fromkeys(row["sc_no"] for row in owners))
            positions=load_sc_collection_status(sid,numbers=list(sc_numbers))
            resolved=matched_pr_positions(owners,positions)
            if resolved.empty:
                st.warning("No se encontraron posiciones SC para los PR verificados.")
            else:
                resolved=enrich_delivery_status(resolved,sid)
                visible_overview=overview_display(resolved)
                visible_overview.insert(0,"PR",resolved["PR"].to_numpy())
                visible_overview=visible_overview.drop(columns="PRs")
                madrid_today=datetime.now(ZoneInfo("Europe/Madrid")).date()
                st.caption(f"{len(resolved)} asociaciones PR/SC. Selecciona una fila para ver su detalle.")
                event=st.dataframe(
                    format_sc_quantities(visible_overview.style).apply(
                        overview_row_style,axis=1,today=madrid_today
                    ),use_container_width=True,hide_index=True,
                    column_config=overview_column_config(),
                    on_select="rerun",selection_mode="single-row",
                    key=f"pr_overview_{sid}_{'_'.join(pr_numbers)}",
                )
                sc_export_button(
                    visible_overview,f"seguimiento_pr_snapshot_{sid}.csv",
                    f"export_pr_{sid}_{'_'.join(pr_numbers)}"
                )
                if event.selection.rows:
                    line=resolved.iloc[event.selection.rows[0]]
                    render_sc_detail(line,sid,context="pr")
    elif not submitted:
        st.caption("Introduce uno o varios PR separados por ; y pulsa Consultar PR.")


# Lazy administration: no snapshot statistics queries while other tabs are open.
if tab7.open:
    with tab7:
        st.subheader("Snapshots")
        st.caption("Histórico de importaciones y eliminación controlada. Solo administradores.")
        try:
            snap_auth = bool(st.secrets.get("auth"))
            snap_emails = str(st.secrets.get("BULK_ADMIN_EMAILS", ""))
            snap_writer = (st.secrets.get("SNAPSHOT_ADMIN_DATABASE_URL")
                           or os.environ.get("SNAPSHOT_ADMIN_DATABASE_URL"))
            misplaced_snap_secret = (not snap_writer and
                any("SNAPSHOT_ADMIN_DATABASE_URL" in section
                    for section in (st.secrets.get("auth", {}),)
                    if hasattr(section, "__contains__")))
        except (KeyError, FileNotFoundError):
            snap_auth, snap_emails, snap_writer = False, "", None
            misplaced_snap_secret = False
        snap_identity = st.user.to_dict() if snap_auth else {}
        snap_authorized = is_bulk_admin(snap_identity, snap_emails)
        if snap_auth and not snap_identity.get("is_logged_in"):
            if st.button("Iniciar sesión con Google", key="snapshot_login"):
                st.login("google")
        elif snap_auth and snap_identity.get("is_logged_in"):
            if st.button("Cerrar sesión",key="snapshot_logout"):
                st.logout()
        if not snap_authorized:
            st.info("Requiere una cuenta administradora Google con correo verificado.")
        else:
            @st.cache_data(ttl=600,show_spinner=False)
            def snapshot_admin_inventory():
                return _read_management(INVENTORY_SQL)

            try:
                history = snapshot_admin_inventory()
            except Exception as exc:
                st.error(f"No se pudo cargar el inventario: {type(exc).__name__}")
                st.stop()

            st.button("Actualizar inventario",key="snapshot_refresh",
                      on_click=snapshot_admin_inventory.clear)
            if history.empty:
                st.info("No hay snapshots.")
            else:
                display = pd.DataFrame({
                    "Eliminar": False,
                    "ID": history["id"].astype(int),
                    "Estado": history["state"],
                    "Revisión": history["importer_revision"],
                    "Desde": history["sc_approved_from"],
                    "Fecha": history["snapshot_date"],
                    "Importado": history["created_at"],
                    "CSV": history["files"].astype(int),
                    "Avisos": history["warnings"].astype(int),
                    "Errores": history["errors"].astype(int),
                })
                # This widget only selects rows. The database cannot be written
                # without a separate explicit preview and confirmed action.
                editor = st.data_editor(
                    display,hide_index=True,use_container_width=True,num_rows="fixed",
                    disabled=[col for col in display.columns if col != "Eliminar"],
                    column_config={
                        "Eliminar": st.column_config.CheckboxColumn("Eliminar"),
                        "Desde": st.column_config.DateColumn("Desde",format="DD/MM/YYYY"),
                        "Fecha": st.column_config.DateColumn("Fecha",format="DD/MM/YYYY"),
                        "Importado": st.column_config.DatetimeColumn("Importado",format="DD/MM/YYYY HH:mm"),
                    },
                    key=f"snapshot_admin_selection_{hash(tuple(history['id'].astype(int)))}",
                )
                chosen = tuple(sorted(int(x) for x in editor.loc[editor["Eliminar"],"ID"].tolist()))
                st.caption(f"{len(chosen)} snapshots seleccionados. El vigente puede eliminarse "
                           "siempre que quede otro validado.")
                with st.expander("Detalle de importación",expanded=False,on_change="rerun") as detail:
                    if detail.open:
                        detail_id = st.selectbox(
                            "Snapshot a consultar",history["id"].astype(int).tolist(),
                            format_func=lambda value:f"#{value}",
                            key="snapshot_admin_detail_id"
                        )
                        files = _read_management(DETAIL_SQL,(detail_id,))
                        issues = _read_management(ISSUES_SQL,(detail_id,))
                        states = _read_management(STATES_SQL,(detail_id,))
                        st.markdown("**Archivos de origen**")
                        st.dataframe(files,hide_index=True,use_container_width=True)
                        st.markdown("**Estados operativos**")
                        st.dataframe(states,hide_index=True,use_container_width=True)
                        st.markdown("**Incidencias de importación**")
                        st.dataframe(issues,hide_index=True,use_container_width=True)

                if not snap_writer:
                    st.warning(
                        "SNAPSHOT_ADMIN_DATABASE_URL no está disponible en los secretos "
                        "de nivel superior del despliegue. "
                        + ("Se ha encontrado dentro de [auth]; muévelo antes de [auth] "
                           "y guarda los secretos." if misplaced_snap_secret else
                           "Comprueba Secrets en la app desplegada, guarda y reinicia "
                           "la aplicación. No introduzcas credenciales en la interfaz.")
                    )
                if st.button("Simular eliminación",disabled=not chosen or not snap_writer,key="snapshot_admin_preflight"):
                    try:
                        plan,token = preview_selected(
                            snap_writer,snap_identity,snap_emails,chosen
                        )
                        st.session_state["snapshot_admin_plan"] = {
                            "ids": chosen,"plan": plan,"token": token
                        }
                    except Exception as exc:
                        st.session_state.pop("snapshot_admin_plan",None)
                        st.error(f"No se puede preparar la eliminación: {exc}")

                preflight = st.session_state.get("snapshot_admin_plan")
                if preflight and preflight["ids"] == chosen:
                    plan = preflight["plan"]
                    st.warning(
                        f"Simulación: {len(chosen)} snapshots; "
                        f"{plan['total_rows']} filas. "
                        f"Vigente resultante: #{plan['remaining_id']} "
                        f"({plan['remaining_date']})."
                    )
                    for entry in plan["snapshots"]:
                        with st.expander(f"#{entry['id']} · {entry['date']} · detalle de eliminación"):
                            st.dataframe(pd.DataFrame(
                                [{"Tabla":table,"Filas":number}
                                 for table,number in entry["counts"].items()]
                            ),hide_index=True,use_container_width=True)
                    if not snap_writer:
                        st.info("Para habilitar el borrado, configura SNAPSHOT_ADMIN_DATABASE_URL "
                                "como secreto de Streamlit con privilegios restringidos.")
                    else:
                        @st.dialog("Confirmación definitiva de eliminación")
                        def confirm_snapshot_deletion():
                            st.error("Esta operación es irreversible. "
                                     "Se conservará la auditoría del borrado.")
                            st.write(f"Snapshots: {', '.join('#'+str(x) for x in chosen)}")
                            st.write(f"Filas a eliminar: {plan['total_rows']}")
                            st.write(f"Nuevo vigente: #{plan['remaining_id']}")
                            phrase = st.text_input("Escribe ELIMINAR para confirmar",key="snapshot_delete_phrase")
                            confirm_button = st.empty()
                            if confirm_button.button("Eliminar definitivamente",type="primary",
                                                     disabled=phrase!="ELIMINAR",key="snapshot_delete_confirm"):
                                confirm_button.button("Eliminando...",disabled=True,key="snapshot_delete_running")
                                try:
                                    result = delete_selected(
                                        snap_writer,snap_identity,snap_emails,
                                        chosen,preflight["token"]
                                    )
                                except Exception as exc:
                                    st.error(f"Eliminación no realizada: {exc}")
                                else:
                                    available_snapshots.clear()
                                    snapshot_admin_inventory.clear()
                                    st.session_state.pop("snapshot_admin_plan",None)
                                    st.session_state["snapshot_admin_result"] = (
                                        f"Eliminados {len(chosen)} snapshots. "
                                        f"Vigente actual: #{result['remaining_id']}."
                                    )
                                    st.rerun()
                        if st.button("Eliminar seleccionados",type="primary",
                                     key="snapshot_admin_delete_open"):
                            confirm_snapshot_deletion()
                elif preflight:
                    st.session_state.pop("snapshot_admin_plan",None)
                success = st.session_state.pop("snapshot_admin_result",None)
                if success:
                    st.success(success)
