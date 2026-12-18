"""Unit tests for export_builder.build_query (no DB): the schema-discovery
helpers are stubbed, so these pin down (a) the SQL shape and (b) that an
identifier which is not part of the discovered schema — e.g. arriving through
a tampered saved-query config — is refused instead of being pasted into SQL.
"""
import pytest

import export_builder as eb

SCHEMA = {
    "faena": ["id", "fecha", "comunidad_id", "num_pescadores"],
    "captura": ["id", "faena_id", "especie_id", "captura_kg"],
}
PARENTS = {
    "faena": [{"fk_col": "comunidad_id", "ref": "cat_comunidad", "namecol": "nombre",
               "label": "Comunidad"}],
    "captura": [{"fk_col": "especie_id", "ref": "cat_especie", "namecol": "nombre_comun",
                 "label": "Especie"}],
}


@pytest.fixture(autouse=True)
def schema(monkeypatch):
    monkeypatch.setattr(eb, "columns_of", lambda t, numeric_only=False:
                        ["captura_kg"] if numeric_only else SCHEMA.get(t, []))
    monkeypatch.setattr(eb, "catalog_parents", lambda t: PARENTS.get(t, []))
    monkeypatch.setattr(eb, "child_relations", lambda b:
                        [{"table": "captura", "fk_col": "faena_id", "label": "Capturas"}]
                        if b == "faena" else [])
    monkeypatch.setattr(eb, "date_columns", lambda t: ["fecha"] if t == "faena" else [])


def _child(**kw):
    return {"table": "captura", "fk_col": "faena_id", "label": "Capturas", "mode": "resumen", **kw}


def test_plain_base_query():
    sql, params = eb.build_query("faena", [], False, 100)
    assert sql.startswith('SELECT b."id", b."fecha", j0."nombre" AS "Comunidad", b."num_pescadores" '
                          'FROM public."faena" b LEFT JOIN public."cat_comunidad" j0')
    assert sql.endswith(" LIMIT 100")
    assert params == []


def test_resumen_detalle_filter_and_sort():
    sql, params = eb.build_query(
        "faena", [_child(sum_col="captura_kg")], True, 0,
        sort_col="fecha", sort_dir="Más recientes primero",
        filtros={"comunidad_id": ["11111111-1111-1111-1111-111111111111"]})
    assert 'sum("captura_kg") AS s' in sql
    assert 'FROM public."captura" GROUP BY "faena_id"' in sql
    assert 'WHERE b."comunidad_id" = ANY(%s::uuid[])' in sql
    assert sql.endswith('ORDER BY b."fecha" DESC NULLS LAST')
    assert params == [["11111111-1111-1111-1111-111111111111"]]

    sql, _ = eb.build_query("faena", [_child(mode="detalle", columns=["especie_id", "captura_kg"])],
                            False, 10)
    assert 'LEFT JOIN public."captura" d ON d."faena_id" = b.id' in sql
    assert 'AS "Capturas_Especie"' in sql and 'd."captura_kg" AS "Capturas_captura_kg"' in sql


INJ = 'fecha" ; DROP TABLE faena; --'


@pytest.mark.parametrize("kwargs", [
    dict(base="usuario", children=[]),                                    # not a base entity
    dict(base=INJ, children=[]),
    dict(base="faena", children=[_child(table="usuario")]),               # not a child of faena
    dict(base="faena", children=[_child(fk_col=INJ)]),
    dict(base="faena", children=[_child(sum_col=INJ)]),
    dict(base="faena", children=[_child(sum_col="id")]),                  # real column, not numeric-summable
    dict(base="faena", children=[_child(mode="detalle", columns=[INJ])]),
    dict(base="faena", children=[], sort_col=INJ, sort_dir="Más recientes primero"),
    dict(base="faena", children=[], sort_col="num_pescadores", sort_dir="Más recientes primero"),
    dict(base="faena", children=[], filtros={INJ: ["x"]}),
    dict(base="faena", children=[], filtros={"num_pescadores": ["x"]}),   # not a catalog FK
])
def test_unknown_identifiers_are_refused(kwargs):
    base, children = kwargs.pop("base"), kwargs.pop("children")
    with pytest.raises(ValueError):
        eb.build_query(base, children, False, 10, **kwargs)


def test_unknown_sort_direction_is_ignored_not_interpolated():
    sql, _ = eb.build_query("faena", [], False, 0, sort_col="fecha", sort_dir="DESC; DROP TABLE x")
    assert "ORDER BY" not in sql and "DROP" not in sql


def test_alias_escapes_quotes():
    assert eb._alias('a"b') == '"a""b"'
