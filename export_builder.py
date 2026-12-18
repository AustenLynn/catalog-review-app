"""
🔧 Constructor de descargas — combine tables for export without SQL (R2).

A guided join builder: pick a base entity, add related catalog columns (as names,
one-to-one LEFT JOINs) and related child records (one-to-many, as a **resumen**
count/sum that keeps one row per base, or as **detalle** that expands to one row per
child). Relationships are discovered from the schema's foreign keys, so every table /
column identifier is real — no free-text SQL, filters would be parameterized.

Complements the curated quick-datasets in export_data.py (kept as presets).
"""
from __future__ import annotations

import datetime as _dt

import pandas as pd
import streamlit as st

from form_builder import _q, get_conn, ident, ENTIDAD_LABELS, _core_label

# Base data entities you can build a download around (not catalogs / audit tables).
BASE_ENTITIES = ["faena", "captura", "medicion", "faena_arte", "carnada",
                 "interaccion_etp", "gasto", "faena_especie_objetivo"]

_NAME_COL = {"cat_especie": "nombre_comun", "cat_formato_origen": "codigo"}
_NUMERIC = ("integer", "bigint", "numeric", "double precision", "real", "smallint")
MODE_LABELS = {"resumen": "Resumen (conteo / suma)", "detalle": "Detalle (una fila por registro)"}


def _label(t: str) -> str:
    return ENTIDAD_LABELS.get(t, t)


@st.cache_data(ttl=300, show_spinner=False)
def catalog_parents(base: str) -> list[dict]:
    """base's FK columns that point at a cat_* table → one-to-one 'add the name' joins."""
    rows = _q("""
        SELECT kcu.column_name AS fk_col, ccu.table_name AS ref
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
        JOIN information_schema.constraint_column_usage ccu
          ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema
        WHERE tc.constraint_type='FOREIGN KEY' AND tc.table_schema='public'
          AND tc.table_name=%s AND ccu.column_name='id'
        ORDER BY kcu.column_name
    """, (base,))
    out = []
    for r in rows:
        if r["ref"].startswith("cat_"):
            out.append({"fk_col": r["fk_col"], "ref": r["ref"],
                        "namecol": _NAME_COL.get(r["ref"], "nombre"),
                        "label": _core_label(f"{base}.{r['fk_col']}")})
    return out


@st.cache_data(ttl=300, show_spinner=False)
def child_relations(base: str) -> list[dict]:
    """Data tables whose FK points at base.id → one-to-many children."""
    rows = _q("""
        SELECT tc.table_name AS t, kcu.column_name AS c
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
        JOIN information_schema.constraint_column_usage ccu
          ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.table_schema
        WHERE tc.constraint_type='FOREIGN KEY' AND tc.table_schema='public'
          AND ccu.table_name=%s AND ccu.column_name='id'
        ORDER BY tc.table_name
    """, (base,))
    seen, out = set(), []
    for r in rows:
        if r["t"] in BASE_ENTITIES and r["t"] != base and r["t"] not in seen:
            seen.add(r["t"])
            out.append({"table": r["t"], "fk_col": r["c"], "label": _label(r["t"])})
    return out


@st.cache_data(ttl=300, show_spinner=False)
def columns_of(table: str, numeric_only: bool = False) -> list[str]:
    q = ("SELECT column_name FROM information_schema.columns "
         "WHERE table_schema='public' AND table_name=%s")
    args: tuple = (table,)
    if numeric_only:
        q += " AND data_type = ANY(%s)"
        args = (table, list(_NUMERIC))
    return [r["column_name"] for r in _q(q + " ORDER BY ordinal_position", args)]


@st.cache_data(ttl=300, show_spinner=False)
def date_columns(table: str) -> list[str]:
    """Date / timestamp columns of a table — the sortable 'by date' options."""
    return [r["column_name"] for r in _q(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name=%s AND data_type IN "
        "('date','timestamp with time zone','timestamp without time zone') "
        "ORDER BY ordinal_position", (table,))]


@st.cache_data(ttl=300, show_spinner=False)
def catalog_rows(ref: str, namecol: str) -> list[dict]:
    """Rows of a catalog table for a filter multiselect (id + display name). ref/namecol
    come from catalog_parents() — schema-discovered, safe to quote."""
    return _q(f'SELECT id::text AS id, {ident(namecol)} AS nombre FROM public.{ident(ref)} ORDER BY 2')


_SORT_DIR = {"Más recientes primero": "DESC", "Más antiguas primero": "ASC"}


def _alias(label: str) -> str:
    """Quote an output-column alias. Aliases are display labels (spaces, accents),
    so they can't go through ident(); doubling the quote is the SQL-standard escape."""
    return '"' + str(label).replace('"', '""') + '"'


def _table_columns(table: str, alias: str, prefix: str, show_ids: bool, ai: int):
    """(select_exprs, join_clauses, next_alias_idx) for a table's columns, resolving its
    catalog FKs to names. prefix='' for the base (natural names); '{child}_' for a child."""
    pmap = {p["fk_col"]: p for p in catalog_parents(table)}
    sel, joins = [], []
    for col in columns_of(table):
        if col in pmap:
            p = pmap[col]; a = f"j{ai}"; ai += 1
            joins.append(f'LEFT JOIN public.{ident(p["ref"])} {a} ON {a}.id = {alias}.{ident(col)}')
            sel.append(f'{a}.{ident(p["namecol"])} AS {_alias(prefix + p["label"])}')
            if show_ids:
                sel.append(f'{alias}.{ident(col)} AS {_alias(prefix + col)}')
        elif prefix:
            sel.append(f'{alias}.{ident(col)} AS {_alias(prefix + col)}')
        else:
            sel.append(f'{alias}.{ident(col)}')   # base column keeps its natural name
    return sel, joins, ai


def build_query(base: str, children: list[dict], show_ids: bool, limit: int,
                sort_col: str | None = None, sort_dir: str | None = None,
                filtros: dict | None = None) -> tuple[str, list]:
    """Assemble the SQL + params. Catalog FK ids resolve to names by default (raw ids
    only when show_ids). Identifiers come from schema discovery, and are additionally
    (a) checked against that discovery here — the spec may have been restored from a
    saved query (`consulta_export.config`, shareable between users) — and (b) quoted
    through ident(), which rejects anything that is not a plain identifier. Filter
    values are parameterized."""
    if base not in BASE_ENTITIES:
        raise ValueError(f"tabla principal no permitida: {base!r}")
    allowed_children = {c["table"]: c["fk_col"] for c in child_relations(base)}
    sel, bjoins, ai = _table_columns(base, "b", "", show_ids, 0)
    frm = [f'public.{ident(base)} b'] + bjoins
    si = 0
    for ch in children:
        if allowed_children.get(ch["table"]) != ch["fk_col"]:
            raise ValueError(f"relación no permitida: {ch['table']!r}.{ch['fk_col']!r}")
        t, fk = ident(ch["table"]), ident(ch["fk_col"])
        if ch["mode"] == "resumen":
            a = f"s{si}"; si += 1
            gsel = [f'{fk} AS bid', 'count(*) AS n']
            if ch.get("sum_col"):
                if ch["sum_col"] not in columns_of(ch["table"], numeric_only=True):
                    raise ValueError(f"columna de suma no permitida: {ch['sum_col']!r}")
                gsel.append(f'sum({ident(ch["sum_col"])}) AS s')
            sub = f'(SELECT {", ".join(gsel)} FROM public.{t} GROUP BY {fk}) {a}'
            frm.append(f'LEFT JOIN {sub} ON {a}.bid = b.id')
            sel.append(f'{a}.n AS {_alias("n_" + ch["label"])}')
            if ch.get("sum_col"):
                sel.append(f'{a}.s AS {_alias(ch["label"] + "_" + ch["sum_col"])}')
        else:  # detalle (expands rows) — at most one, enforced in the UI
            frm.append(f'LEFT JOIN public.{t} d ON d.{fk} = b.id')
            cmap = {p["fk_col"]: p for p in catalog_parents(ch["table"])}
            valid_cols = set(columns_of(ch["table"]))
            for col in ch.get("columns", []):
                if col not in valid_cols:
                    raise ValueError(f"columna no permitida: {col!r}")
                if col in cmap:
                    p = cmap[col]; a = f"j{ai}"; ai += 1
                    frm.append(f'LEFT JOIN public.{ident(p["ref"])} {a} ON {a}.id = d.{ident(col)}')
                    sel.append(f'{a}.{ident(p["namecol"])} AS {_alias(ch["label"] + "_" + p["label"])}')
                    if show_ids:
                        sel.append(f'd.{ident(col)} AS {_alias(ch["label"] + "_" + col)}')
                else:
                    sel.append(f'd.{ident(col)} AS {_alias(ch["label"] + "_" + col)}')
    sql = f'SELECT {", ".join(sel)} FROM ' + " ".join(frm)
    params: list = []
    wh = []
    filterable = {p["fk_col"] for p in catalog_parents(base)}
    for fk_col, ids in (filtros or {}).items():
        if ids:
            if fk_col not in filterable:
                raise ValueError(f"filtro no permitido: {fk_col!r}")
            wh.append(f'b.{ident(fk_col)} = ANY(%s::uuid[])'); params.append(list(ids))
    if wh:
        sql += " WHERE " + " AND ".join(wh)
    d = _SORT_DIR.get(sort_dir)
    if sort_col and d:
        if sort_col not in date_columns(base):
            raise ValueError(f"columna de orden no permitida: {sort_col!r}")
        sql += f' ORDER BY b.{ident(sort_col)} {d} NULLS LAST'
    if limit and limit > 0:
        sql += f" LIMIT {int(limit)}"
    return sql, params


def render_builder(render_results):
    st.caption("Arma tu propia descarga combinando una tabla principal con sus datos "
               "relacionados. El sistema conoce las relaciones — tú solo eliges qué incluir.")
    base = st.selectbox("Tabla principal", BASE_ENTITIES, format_func=_label, key="jb_base")
    children = child_relations(base)

    st.caption("Los catálogos (embarcación, especie, región…) se muestran como **nombres** "
               "automáticamente.")
    show_ids = st.checkbox("Mostrar también los ids (UUID)", value=False, key="jb_showids")

    chosen_children = []
    if children:
        st.markdown("**➕ Registros relacionados** (uno a muchos)")
        for ch in children:
            with st.container(border=True):
                c = st.columns([3, 3, 4], vertical_alignment="center")
                on = c[0].checkbox(ch["label"], key=f"jb_c_{base}_{ch['table']}")
                if not on:
                    continue
                mode = c[1].radio("Cómo", list(MODE_LABELS), format_func=lambda m: MODE_LABELS[m],
                                  key=f"jb_m_{base}_{ch['table']}")
                spec = {"table": ch["table"], "fk_col": ch["fk_col"],
                        "label": ch["label"], "mode": mode}
                if mode == "resumen":
                    nums = columns_of(ch["table"], numeric_only=True)
                    spec["sum_col"] = c[2].selectbox(
                        "Sumar (opcional)", [None] + nums,
                        format_func=lambda x: "— solo contar —" if x is None else x,
                        key=f"jb_s_{base}_{ch['table']}")
                else:
                    allc = [x for x in columns_of(ch["table"]) if x not in ("id", ch["fk_col"])]
                    spec["columns"] = c[2].multiselect("Columnas a incluir", allc,
                                                       default=allc[:6],
                                                       key=f"jb_dc_{base}_{ch['table']}")
                chosen_children.append(spec)

    limit = st.number_input("Límite de filas (0 = sin límite — cuidado con tablas grandes)",
                            min_value=0, value=5000, step=1000, key="jb_limit")

    dcols = date_columns(base)
    sort_col = sort_dir = None
    if dcols:
        sc = st.columns([3, 4])
        pick = sc[0].selectbox("Ordenar por fecha", ["— sin ordenar —"] + dcols,
                               key=f"jb_sort_{base}",
                               help="Ordena las filas (vista previa y archivo) por una columna de "
                                    "fecha de la tabla principal.")
        if pick != "— sin ordenar —":
            sort_col = pick
            sort_dir = sc[1].radio("Orden", list(_SORT_DIR), horizontal=True,
                                   key=f"jb_sortdir_{base}")

    # optional value filters on the base's catalog columns (R-D) — e.g. una comunidad
    filtros: dict[str, list] = {}
    parents = catalog_parents(base)
    if parents:
        with st.expander("🔎 Filtros (opcional)"):
            st.caption("Filtra por los catálogos de la tabla principal (p. ej. una comunidad).")
            fc = st.columns(2)
            for i, p in enumerate(parents):
                m = {r["id"]: r["nombre"] for r in catalog_rows(p["ref"], p["namecol"])}
                sel = fc[i % 2].multiselect(p["label"], list(m),
                                            format_func=lambda x, m=m: m.get(x, x),
                                            key=f"jb_f_{base}_{p['fk_col']}")
                if sel:
                    filtros[p["fk_col"]] = sel

    n_det = sum(1 for c in chosen_children if c["mode"] == "detalle")
    if n_det > 1:
        st.error("Solo puedes usar **Detalle** en una tabla hija a la vez (evita multiplicar "
                 "las filas). Deja las demás en **Resumen**.")

    # record the current query spec (used by 'Consultas guardadas')
    st.session_state["exp_current"] = {"mode": "builder", "base": base,
                                       "children": chosen_children, "show_ids": show_ids,
                                       "limit": int(limit),
                                       "sort_col": sort_col, "sort_dir": sort_dir,
                                       "filtros": filtros}

    if st.button("🔍 Generar vista previa", key="jb_run", type="primary", disabled=n_det > 1):
        sql, params = build_query(base, chosen_children, show_ids, int(limit),
                                  sort_col, sort_dir, filtros)
        try:
            cur = get_conn().cursor()
            cur.execute(sql, params or None)
            df = pd.DataFrame(cur.fetchall(), columns=[c[0] for c in cur.description])
            cur.close()
            st.session_state["jb_df"] = df
            st.session_state["jb_name"] = f"{base}_combinado_{_dt.date.today().isoformat()}"
            st.session_state.pop("exp_dl", None)   # invalidate any prepared download
        except Exception as e:  # noqa: BLE001
            st.session_state.pop("jb_df", None)
            st.error(f"Error en la consulta: {e}")

    df = st.session_state.get("jb_df")
    if df is not None:
        render_results(df, st.session_state.get("jb_name", "combinado"))
