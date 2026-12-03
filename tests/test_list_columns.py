"""``--columns`` / ``--hide-columns`` on the four object list commands (Tetramark-io6.1).

The list commands share one column engine
(:func:`~tetramark.cli.output.resolve_columns`) and one emitter
(:func:`~tetramark.cli.output.emit_read`); these tests pin both sides of the
contract:

* the helpers parse repeatable and comma-separated names, reject unknown
  columns, conflicts and hiding everything, and stay idempotent when the
  request does not change the visible set;
* every command keeps its default column set and order when neither flag is
  passed, and ``--columns`` / ``--hide-columns`` change the table, CSV and JSON
  alike;
* JSON without either flag keeps the complete record; with either flag it is
  projected to ``(default - hidden) + extra``;
* a kind-specific column is accepted for every kind of the listing (the union
  fallback) but renders blank/null for the rows of the kinds that lack the
  field, and a kind-scoped listing only accepts that kind's fields;
* ``aliases`` is one column type on every list: a ``list[str]`` in JSON, a
  comma-joined cell in table/CSV, on top of the legacy ``alias_list`` text;
* the human table shortens uuid columns, CSV and JSON keep the full ids;
* the aliquot list's ``*notes`` header is not a column name (``stock_notes``
  is), and the header stays ``*notes`` when the column is shown.

The helper tests are Dolt-free (``fast``); the CLI tests run against a real
ledger like the rest of the CLI suite.
"""

from __future__ import annotations

import csv
import io
import json
import pathlib
from collections.abc import Iterator, Sequence

import pytest
import yaml
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.cli.output import (
    parse_column_names,
    resolve_columns,
    short_uuid_columns_for,
)
from tetramark.core.ledger import Ledger, open as open_ledger
from tetramark.errors import UsageError

from conftest import PRESETS

BASE = PRESETS / "base"

#: Default columns of the four lists, in the order the commands print them.
ENTITY_DEFAULT = [
    "id",
    "kind",
    "name",
    "stocks_available",
    "aliquots_in_stock",
    "notes",
]
STOCK_DEFAULT = [
    "id",
    "kind",
    "entity_id",
    "entity_name",
    "aliquots_in_stock",
    "status",
    "notes",
]
ALIQUOT_DEFAULT = [
    "id",
    "stock_kind",
    "status",
    "quantity",
    "unit",
    "label",
    "path",
    "stock_notes",
]
BOX_DEFAULT = [
    "id",
    "name",
    "kind",
    "path",
    "occupied",
    "capacity",
    "notes",
]

#: Table headers that differ from the column name (``*`` marks a borrowed
#: value, exactly as ``tm aliquot show`` does).
TABLE_HEADERS = {"stock_notes": "*notes"}

#: The four list commands with their default columns.
LISTS = [
    pytest.param(("entity", "list"), ENTITY_DEFAULT, id="entity"),
    pytest.param(("stock", "list"), STOCK_DEFAULT, id="stock"),
    pytest.param(("aliquot", "list"), ALIQUOT_DEFAULT, id="aliquot"),
    pytest.param(("box", "list"), BOX_DEFAULT, id="box"),
]

#: A small preset with two kinds per object type, one of which carries a field
#: the other lacks, so one column can be kind-specific without being
#: kind-scoped.
MULTI_PRESET = """\
preset: columns
version: 6
description: Column-selection fixture; two kinds per object type.
kinds:
  item:
    object: entity
    fields:
      category: {type: string, length: 32}
  plasmid:
    object: entity
    fields:
      resistance: {type: string, length: 32}
  lot:
    object: stock
    entity_kinds: [item, plasmid]
    fields:
      supplier: {type: string, length: 64}
  prep:
    object: stock
    entity_kinds: [item, plasmid]
    fields:
      batch: {type: string, length: 32}
  grid96:
    object: box
    geometry: {type: grid, rows: "A-H", cols: "1-12"}
  rack:
    object: box
    geometry: {type: named, slots: [top, bottom]}
    fields:
      shelf_code: {type: string, length: 32}
"""


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, dolt_env: dict[str, str]) -> None:
    for key, value in dolt_env.items():
        monkeypatch.setenv(key, value)


def invoke(ledger: Ledger, *args: str):
    return CliRunner().invoke(app, ["--ledger", str(ledger.path), *args])


def _usage_error(ledger: Ledger, *args: str) -> UsageError:
    """Assert the command raised a usage error and return it.

    ``CliRunner`` does not run ``main()``, which is what maps a ``LedgerError``
    to its exit status, so the error surfaces as the result's exception and the
    runner's own exit code is 1; the status the CLI would exit with is on the
    exception (``2`` for ``UsageError``), matching the other CLI tests.
    """
    result = invoke(ledger, *args)
    assert isinstance(result.exception, UsageError), result.output
    assert result.exception.exit_code == 2
    return result.exception


def _ok(ledger: Ledger, *args: str) -> str:
    result = invoke(ledger, *args)
    assert result.exit_code == 0, result.output
    return result.output


def _json(ledger: Ledger, *args: str):
    return json.loads(_ok(ledger, *args))


def _csv_rows(ledger: Ledger, *args: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(_ok(ledger, "--format", "csv", *args))))


def _csv_records(ledger: Ledger, *args: str) -> list[dict[str, str]]:
    rows = _csv_rows(ledger, *args)
    return [dict(zip(rows[0], row, strict=True)) for row in rows[1:]]


def _headers(columns: Sequence[str]) -> list[str]:
    """The table header labels of ``columns`` (the aliquot note is ``*notes``)."""
    return [TABLE_HEADERS.get(name, name) for name in columns]


def _table_rows(output: str, headers: Sequence[str]) -> list[dict[str, str]]:
    """Split a printed rich table into one dict per body row, keyed by header.

    Rich left-aligns every cell and starts it at the column's own offset, so the
    header line gives the column boundaries; a cell that is empty is a run of
    spaces and strips to ``""``.
    """
    lines = output.splitlines()
    header = lines[0]
    starts: list[int] = []
    cursor = 0
    for name in headers:
        index = header.index(name, cursor)
        starts.append(index)
        cursor = index + len(name)
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        cells: list[str] = []
        for position, start in enumerate(starts):
            end = starts[position + 1] if position + 1 < len(starts) else len(line)
            cells.append(line[start:end].strip())
        rows.append(dict(zip(headers, cells, strict=True)))
    return rows


@pytest.fixture
def columns_ledger(cli_env: None, ledger_factory) -> Ledger:
    """One entity, one lot (two tubes in a box) and a nested shelf/rack pair."""
    ledger = ledger_factory([BASE], name="list-columns", id_prefix="77")
    item = ledger.entities.add(
        "item", name="alpha item", values={"category": "reagent"}
    )
    ledger.aliases.add("entity", item["id"], "alpha-old")
    ledger.aliases.add("entity", item["id"], "alpha-new")
    box = ledger.boxes.add("grid96", "BOX")
    ledger.aliases.add("box", box["id"], "BOX-alpha")
    ledger.boxes.add("shelf", "SHELF")
    ledger.boxes.add("rack", "RACK", parent="SHELF")
    stock = ledger.stocks.add(
        "lot",
        entity=item["id"],
        values={"supplier": "acme", "notes": "the stock note"},
        aliquots=2,
        box="BOX",
        slots=["A1", "A2"],
    )
    ledger.aliases.add("stock", stock["id"], "lot-old")
    ledger.aliases.add("aliquot", stock["aliquots"][0], "tube-A")
    return ledger


@pytest.fixture
def multi_ledger(cli_env: None, ledger_factory, tmp_path) -> Iterator[Ledger]:
    """Two kinds per object type, each with one kind-specific field."""
    preset = tmp_path / "columns.yaml"
    preset.write_text(MULTI_PRESET, encoding="utf-8")
    ledger = ledger_factory([preset], name="list-columns-multi", id_prefix="77")
    item = ledger.entities.add(
        "item", name="alpha item", values={"category": "reagent"}
    )
    plasmid = ledger.entities.add("plasmid", name="pUC19", values={"resistance": "amp"})
    ledger.stocks.add("lot", entity=item["id"], values={"supplier": "acme"}, aliquots=1)
    ledger.stocks.add("prep", entity=plasmid["id"], values={"batch": "B7"}, aliquots=1)
    ledger.boxes.add("grid96", "PLATE")
    ledger.boxes.add("rack", "RACK", values={"shelf_code": "S1"})
    return ledger


@pytest.fixture
def construct_ledger(cli_env: None, ledger_factory) -> Iterator[Ledger]:
    """A molbio ledger whose ``protein_construct`` kind owns an ``aliases`` field."""
    molbio = pathlib.Path(__file__).resolve().parents[1] / "presets" / "molbio.yaml"
    ledger = ledger_factory([molbio], name="list-columns-construct")
    ledger.entities.add(
        "protein_construct", name="GFP", values={"aliases": "avGFP;egfp"}
    )
    return ledger


@pytest.fixture
def uuid_ledger(cli_env: None, ledger_factory, dolt_env) -> Iterator[Ledger]:
    """A ledger whose stocks (and so their ids) are uuids, like entities/boxes.

    The stocks are created after the id strategy is switched, so every id
    column in the tests is a full 36-character uuid.
    """
    ledger = ledger_factory([BASE], name="list-columns-uuid", id_prefix="77")
    config = ledger.path / "ledger.yaml"
    payload = yaml.safe_load(config.read_text(encoding="utf-8"))
    payload["ids"] = {"entity": {"strategy": "uuid"}, "stock": {"strategy": "uuid"}}
    config.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    path = ledger.path
    ledger.close()
    reopened = open_ledger(path, env=dolt_env)
    item = reopened.entities.add("item", name="alpha item")
    reopened.boxes.add("grid96", "BOX")
    reopened.boxes.add("shelf", "SHELF")
    reopened.boxes.add("rack", "RACK", parent="SHELF")
    parent = reopened.stocks.add(
        "lot", entity=item["id"], aliquots=2, box="BOX", slots=["A1", "A2"]
    )
    reopened.stocks.add(
        "lot",
        entity=item["id"],
        parent=parent["id"],
        source_aliquot=parent["aliquots"][0],
        aliquots=1,
    )
    yield reopened
    reopened.close()


# ---------------------------------------------------------------------------
# Helper: parse_column_names
# ---------------------------------------------------------------------------


@pytest.mark.fast
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(["a,b"], ["a", "b"], id="one-comma-list"),
        pytest.param(["a", "b"], ["a", "b"], id="repeated-options"),
        pytest.param(["b,a", "b"], ["b", "a"], id="dedup-keeps-first-place"),
        pytest.param([" a , b "], ["a", "b"], id="whitespace-is-stripped"),
        pytest.param([], [], id="empty"),
    ],
)
def test_parse_column_names_accepts_commas_repeats_and_whitespace(
    raw: list[str], expected: list[str]
) -> None:
    assert parse_column_names(raw, option="--columns") == expected


@pytest.mark.fast
@pytest.mark.parametrize("raw", ["", "a,,b", "a,", ",", " , "])
def test_parse_column_names_refuses_an_empty_name(raw: str) -> None:
    with pytest.raises(UsageError, match="empty column name"):
        parse_column_names([raw], option="--columns")


# ---------------------------------------------------------------------------
# Helper: resolve_columns
# ---------------------------------------------------------------------------

DEFAULT = ["id", "name"]
ALLOWED = {"id", "name", "notes", "extra"}


@pytest.mark.fast
def test_resolve_columns_without_flags_keeps_the_defaults() -> None:
    assert resolve_columns(DEFAULT, allowed=ALLOWED) == (["id", "name"], False)


@pytest.mark.fast
def test_resolve_columns_appends_extras_in_the_given_order() -> None:
    visible, customized = resolve_columns(
        DEFAULT, columns=["notes", "id", "extra"], allowed=ALLOWED
    )
    # ``id`` is already visible, so adding it is a no-op; the others append.
    assert visible == ["id", "name", "notes", "extra"]
    assert customized is True


@pytest.mark.fast
def test_resolve_columns_hides_defaults_and_still_appends_extras() -> None:
    visible, customized = resolve_columns(
        DEFAULT, columns=["notes"], hide_columns=["name"], allowed=ALLOWED
    )
    assert visible == ["id", "notes"]
    assert customized is True


@pytest.mark.fast
def test_resolve_columns_hiding_a_valid_non_default_column_changes_nothing() -> None:
    assert resolve_columns(DEFAULT, hide_columns=["extra"], allowed=ALLOWED) == (
        ["id", "name"],
        True,
    )


@pytest.mark.fast
def test_resolve_columns_refuses_an_unknown_extra_column() -> None:
    with pytest.raises(UsageError, match=r"unknown column\(s\) for --columns: bogus"):
        resolve_columns(DEFAULT, columns=["bogus"], allowed=ALLOWED)


@pytest.mark.fast
def test_resolve_columns_refuses_an_unknown_hidden_column() -> None:
    with pytest.raises(
        UsageError, match=r"unknown column\(s\) for --hide-columns: bogus"
    ):
        resolve_columns(DEFAULT, hide_columns=["bogus"], allowed=ALLOWED)


@pytest.mark.fast
def test_resolve_columns_refuses_showing_and_hiding_the_same_column() -> None:
    with pytest.raises(UsageError, match="cannot both show and hide column"):
        resolve_columns(
            DEFAULT, columns=["name"], hide_columns=["name"], allowed=ALLOWED
        )


@pytest.mark.fast
def test_resolve_columns_refuses_hiding_every_column() -> None:
    with pytest.raises(UsageError, match="cannot hide all columns"):
        resolve_columns(DEFAULT, hide_columns=["id", "name"], allowed=ALLOWED)


@pytest.mark.fast
def test_short_uuid_columns_for_selects_every_id_column() -> None:
    names = [
        "id",
        "stock_id",
        "entity_id",
        "box_id",
        "parent_box_id",
        "parent_stock_id",
        "source_aliquot_id",
        "notes",
    ]
    assert short_uuid_columns_for(names) == tuple(names[:-1])


# ---------------------------------------------------------------------------
# CLI: default columns are unchanged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "default"), LISTS)
def test_list_default_columns_and_headers_are_unchanged(
    columns_ledger: Ledger, args: tuple[str, ...], default: list[str]
) -> None:
    assert _csv_rows(columns_ledger, *args)[0] == default
    header = _ok(columns_ledger, *args).splitlines()[0]
    assert header.split() == _headers(default)


# ---------------------------------------------------------------------------
# CLI: --columns adds core, kind-specific and aliases columns
# ---------------------------------------------------------------------------


def test_entity_list_columns_add_a_core_and_a_kind_column(
    columns_ledger: Ledger,
) -> None:
    visible = [*ENTITY_DEFAULT, "created_at", "category"]

    flags = ("--columns", "created_at,category")
    csv_rows = _csv_rows(columns_ledger, "entity", "list", *flags)
    assert csv_rows[0] == visible
    csv_row = dict(zip(csv_rows[0], csv_rows[1], strict=True))
    assert csv_row["category"] == "reagent"
    assert csv_row["created_at"]

    table = _table_rows(_ok(columns_ledger, "entity", "list", *flags), _headers(visible))
    assert table[0]["category"] == "reagent"

    json_row = _json(columns_ledger, "entity", "list", "--json", *flags)[0]
    assert list(json_row) == sorted(visible)
    assert json_row["category"] == "reagent"


def test_stock_list_columns_add_kind_alias_and_uuid_columns(
    columns_ledger: Ledger,
) -> None:
    visible = [*STOCK_DEFAULT, "supplier", "aliases", "parent_stock_id"]

    flags = ("--columns", "supplier,aliases,parent_stock_id")
    csv_rows = _csv_rows(columns_ledger, "stock", "list", *flags)
    assert csv_rows[0] == visible
    csv_row = dict(zip(csv_rows[0], csv_rows[1], strict=True))
    assert csv_row["supplier"] == "acme"
    # ``aliases`` is the list shape joined by ``, `` for a cell.
    assert csv_row["aliases"] == "lot-old"
    assert csv_row["parent_stock_id"] == ""

    table = _table_rows(_ok(columns_ledger, "stock", "list", *flags), _headers(visible))
    assert table[0]["supplier"] == "acme"
    assert table[0]["aliases"] == "lot-old"

    json_row = _json(columns_ledger, "stock", "list", "--json", *flags)[0]
    assert list(json_row) == sorted(visible)
    assert json_row["aliases"] == ["lot-old"]
    assert json_row["supplier"] == "acme"


def test_box_list_columns_add_alias_and_parent_columns(
    columns_ledger: Ledger,
) -> None:
    visible = [*BOX_DEFAULT, "aliases", "parent_box_id", "parent_slot"]

    flags = ("--columns", "aliases,parent_box_id,parent_slot")
    csv_rows = _csv_rows(columns_ledger, "box", "list", *flags)
    assert csv_rows[0] == visible
    by_name = {
        row["name"]: row for row in _csv_records(columns_ledger, "box", "list", *flags)
    }
    assert by_name["BOX"]["aliases"] == "BOX-alpha"
    assert by_name["BOX"]["parent_box_id"] == ""
    assert by_name["RACK"]["parent_box_id"]

    table = _table_rows(_ok(columns_ledger, "box", "list", *flags), _headers(visible))
    table_by_name = {row["name"]: row for row in table}
    assert table_by_name["BOX"]["aliases"] == "BOX-alpha"

    json_rows = _json(columns_ledger, "box", "list", "--json", *flags)
    assert all(list(row) == sorted(visible) for row in json_rows)
    json_by_name = {row["name"]: row for row in json_rows}
    assert json_by_name["BOX"]["aliases"] == ["BOX-alpha"]
    assert json_by_name["BOX"]["parent_box_id"] is None


def test_repeated_flags_accumulate(columns_ledger: Ledger) -> None:
    """Both flags may repeat; each value is one name or a comma list."""
    csv_rows = _csv_rows(
        columns_ledger,
        "stock",
        "list",
        "--columns",
        "supplier",
        "--columns",
        "aliases,parent_stock_id",
        "--hide-columns",
        "status",
        "--hide-columns",
        "notes",
    )
    assert csv_rows[0] == [
        "id",
        "kind",
        "entity_id",
        "entity_name",
        "aliquots_in_stock",
        "supplier",
        "aliases",
        "parent_stock_id",
    ]


def test_aliquot_list_columns_add_record_fields(columns_ledger: Ledger) -> None:
    visible = [
        *ALIQUOT_DEFAULT,
        "stock_id",
        "seq",
        "aliases",
        "object",
        "in_stock",
        "created_at",
    ]

    csv_rows = _csv_rows(
        columns_ledger,
        "aliquot",
        "list",
        "--columns",
        "stock_id,seq,aliases,object,in_stock,created_at",
    )
    assert csv_rows[0] == visible
    csv_row = dict(zip(csv_rows[0], csv_rows[1], strict=True))
    assert csv_row["seq"] == "1"
    assert csv_row["aliases"] == "tube-A"
    assert csv_row["object"] == "aliquot"
    assert csv_row["in_stock"] == "true"

    table = _table_rows(
        _ok(
            columns_ledger,
            "aliquot",
            "list",
            "--columns",
            "stock_id,seq,aliases,object,in_stock,created_at",
        ),
        _headers(visible),
    )
    assert table[0]["seq"] == "1"
    assert table[0]["aliases"] == "tube-A"

    json_row = _json(
        columns_ledger,
        "aliquot",
        "list",
        "--json",
        "--columns",
        "stock_id,seq,aliases,object,in_stock,created_at",
    )[0]
    assert list(json_row) == sorted(visible)
    assert json_row["aliases"] == ["tube-A"]
    assert json_row["seq"] == 1


def test_entity_aliases_render_as_a_list_in_json_and_a_cell_elsewhere(
    columns_ledger: Ledger,
) -> None:
    """``aliases`` is one column type on every list, joined for a cell."""
    csv_rows = _csv_rows(columns_ledger, "entity", "list", "--columns", "aliases")
    csv_row = dict(zip(csv_rows[0], csv_rows[1], strict=True))
    assert csv_row["aliases"] == "alpha-new, alpha-old"

    table = _table_rows(
        _ok(columns_ledger, "entity", "list", "--columns", "aliases"),
        _headers([*ENTITY_DEFAULT, "aliases"]),
    )
    assert table[0]["aliases"] == "alpha-new, alpha-old"

    json_row = _json(
        columns_ledger, "entity", "list", "--json", "--columns", "aliases"
    )[0]
    assert json_row["aliases"] == ["alpha-new", "alpha-old"]
    # The legacy view column is still there, unchanged, in the full record.
    full = _json(columns_ledger, "entity", "list", "--json")[0]
    assert "alias_list" in full


def test_a_kind_own_aliases_field_is_not_clobbered(
    construct_ledger: Ledger,
) -> None:
    """``protein_construct`` has a domain field named ``aliases``; it wins.

    The generated ``alias_list`` column (and the derived ``aliases`` list on
    the other kinds) must not overwrite a kind's own field.  Only
    ``setdefault`` keeps this: the domain value here is a plain string, so it
    renders as one cell rather than being split into a list.
    """
    full = _json(construct_ledger, "entity", "list", "--json")[0]
    assert full["aliases"] == "avGFP;egfp"
    assert full["alias_list"] is None

    projected = _json(
        construct_ledger, "entity", "list", "--json", "--columns", "aliases"
    )[0]
    assert projected["aliases"] == "avGFP;egfp"

    table = _table_rows(
        _ok(construct_ledger, "entity", "list", "--columns", "aliases"),
        _headers([*ENTITY_DEFAULT, "aliases"]),
    )
    assert table[0]["aliases"] == "avGFP;egfp"


# ---------------------------------------------------------------------------
# CLI: --hide-columns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "default", "hidden"),
    [
        pytest.param(("entity", "list"), ENTITY_DEFAULT, "notes", id="entity"),
        pytest.param(("stock", "list"), STOCK_DEFAULT, "status", id="stock"),
        pytest.param(("aliquot", "list"), ALIQUOT_DEFAULT, "stock_notes", id="aliquot"),
        pytest.param(("box", "list"), BOX_DEFAULT, "capacity", id="box"),
    ],
)
def test_hide_columns_hides_a_default_in_table_csv_and_json(
    columns_ledger: Ledger,
    args: tuple[str, ...],
    default: list[str],
    hidden: str,
) -> None:
    visible = [name for name in default if name != hidden]

    csv_rows = _csv_rows(columns_ledger, *args, "--hide-columns", hidden)
    assert csv_rows[0] == visible

    header = _ok(columns_ledger, *args, "--hide-columns", hidden).splitlines()[0]
    assert header.split() == _headers(visible)
    assert hidden not in header

    json_row = _json(
        columns_ledger, *args, "--json", "--hide-columns", hidden
    )[0]
    assert list(json_row) == sorted(visible)


# ---------------------------------------------------------------------------
# CLI: --columns + --hide-columns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "default", "extra", "hidden"),
    [
        pytest.param(("entity", "list"), ENTITY_DEFAULT, "category", "notes", id="entity"),
        pytest.param(("stock", "list"), STOCK_DEFAULT, "supplier", "status", id="stock"),
        pytest.param(("aliquot", "list"), ALIQUOT_DEFAULT, "seq", "label", id="aliquot"),
        pytest.param(("box", "list"), BOX_DEFAULT, "parent_box_id", "capacity", id="box"),
    ],
)
def test_columns_and_hide_columns_combine(
    columns_ledger: Ledger,
    args: tuple[str, ...],
    default: list[str],
    extra: str,
    hidden: str,
) -> None:
    visible = [name for name in default if name != hidden] + [extra]
    flags = ("--columns", extra, "--hide-columns", hidden)

    csv_rows = _csv_rows(columns_ledger, *args, *flags)
    assert csv_rows[0] == visible

    header = _ok(columns_ledger, *args, *flags).splitlines()[0]
    assert header.split() == _headers(visible)

    json_row = _json(columns_ledger, *args, "--json", *flags)[0]
    assert list(json_row) == sorted(visible)


# ---------------------------------------------------------------------------
# CLI: JSON keeps the full record without flags and projects with them
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "default"), LISTS)
def test_json_full_record_without_flags_projection_with_them(
    columns_ledger: Ledger, args: tuple[str, ...], default: list[str]
) -> None:
    full = _json(columns_ledger, *args, "--json")[0]
    assert set(default) < set(full)
    assert "object" in full

    added = _json(columns_ledger, *args, "--json", "--columns", default[0])[0]
    assert set(added) == set(default)

    hidden = _json(columns_ledger, *args, "--json", "--hide-columns", default[0])[0]
    assert set(hidden) == set(default) - {default[0]}


# ---------------------------------------------------------------------------
# CLI: multi-kind listings
# ---------------------------------------------------------------------------


def test_entity_multi_kind_column_is_blank_for_other_kinds(
    multi_ledger: Ledger,
) -> None:
    visible = [*ENTITY_DEFAULT, "category"]

    table = _table_rows(
        _ok(multi_ledger, "entity", "list", "--columns", "category"),
        _headers(visible),
    )
    by_kind = {row["kind"]: row for row in table}
    assert by_kind["item"]["category"] == "reagent"
    assert by_kind["plasmid"]["category"] == ""

    csv_by_kind = {
        row["kind"]: row
        for row in _csv_records(multi_ledger, "entity", "list", "--columns", "category")
    }
    assert csv_by_kind["item"]["category"] == "reagent"
    assert csv_by_kind["plasmid"]["category"] == ""

    json_rows = _json(
        multi_ledger, "entity", "list", "--json", "--columns", "category"
    )
    json_by_kind = {row["kind"]: row for row in json_rows}
    assert json_by_kind["item"]["category"] == "reagent"
    assert json_by_kind["plasmid"]["category"] is None


def test_stock_multi_kind_column_is_blank_for_other_kinds(
    multi_ledger: Ledger,
) -> None:
    visible = [*STOCK_DEFAULT, "supplier"]

    table = _table_rows(
        _ok(multi_ledger, "stock", "list", "--columns", "supplier"),
        _headers(visible),
    )
    by_kind = {row["kind"]: row for row in table}
    assert by_kind["lot"]["supplier"] == "acme"
    assert by_kind["prep"]["supplier"] == ""

    csv_by_kind = {
        row["kind"]: row
        for row in _csv_records(multi_ledger, "stock", "list", "--columns", "supplier")
    }
    assert csv_by_kind["prep"]["supplier"] == ""

    json_rows = _json(
        multi_ledger, "stock", "list", "--json", "--columns", "supplier"
    )
    json_by_kind = {row["kind"]: row for row in json_rows}
    assert json_by_kind["lot"]["supplier"] == "acme"
    assert json_by_kind["prep"]["supplier"] is None


def test_box_multi_kind_column_is_blank_for_other_kinds(
    multi_ledger: Ledger,
) -> None:
    visible = [*BOX_DEFAULT, "shelf_code"]

    table = _table_rows(
        _ok(multi_ledger, "box", "list", "--columns", "shelf_code"),
        _headers(visible),
    )
    by_kind = {row["kind"]: row for row in table}
    assert by_kind["rack"]["shelf_code"] == "S1"
    assert by_kind["grid96"]["shelf_code"] == ""

    csv_by_kind = {
        row["kind"]: row
        for row in _csv_records(multi_ledger, "box", "list", "--columns", "shelf_code")
    }
    assert csv_by_kind["grid96"]["shelf_code"] == ""

    json_rows = _json(
        multi_ledger, "box", "list", "--json", "--columns", "shelf_code"
    )
    json_by_kind = {row["kind"]: row for row in json_rows}
    assert json_by_kind["rack"]["shelf_code"] == "S1"
    assert json_by_kind["grid96"]["shelf_code"] is None


def test_kind_scoped_list_only_accepts_that_kinds_fields(
    multi_ledger: Ledger,
) -> None:
    accepted = invoke(multi_ledger, "entity", "list", "item", "--columns", "category")
    assert accepted.exit_code == 0, accepted.output

    entity_error = _usage_error(
        multi_ledger, "entity", "list", "item", "--columns", "resistance"
    )
    assert "unknown column(s) for --columns: resistance" in str(entity_error)

    stock_error = _usage_error(
        multi_ledger, "stock", "list", "prep", "--columns", "supplier"
    )
    assert "unknown column(s) for --columns: supplier" in str(stock_error)

    box_error = _usage_error(
        multi_ledger, "box", "list", "--kind", "grid96", "--columns", "shelf_code"
    )
    assert "unknown column(s) for --columns: shelf_code" in str(box_error)


def test_invalid_kind_keeps_the_listings_own_error(columns_ledger: Ledger) -> None:
    """A bad kind is the listing's error, not a column error."""
    plain = invoke(columns_ledger, "entity", "list", "bogus")
    with_columns = invoke(
        columns_ledger, "entity", "list", "bogus", "--columns", "category"
    )
    assert type(with_columns.exception) is type(plain.exception)
    assert with_columns.exception.exit_code == plain.exception.exit_code
    assert str(with_columns.exception) == str(plain.exception)
    assert with_columns.output == plain.output


# ---------------------------------------------------------------------------
# CLI: table-only uuid shortening
# ---------------------------------------------------------------------------


def test_box_parent_box_id_is_shortened_in_the_table_only(
    uuid_ledger: Ledger,
) -> None:
    visible = [*BOX_DEFAULT, "parent_box_id"]
    table = _table_rows(
        _ok(uuid_ledger, "box", "list", "--columns", "parent_box_id"),
        _headers(visible),
    )
    table_rack = next(row for row in table if row["name"] == "RACK")
    table_box = next(row for row in table if row["name"] == "BOX")
    assert table_box["parent_box_id"] == ""

    json_rows = _json(
        uuid_ledger, "box", "list", "--json", "--columns", "parent_box_id"
    )
    json_child = next(row for row in json_rows if row["name"] == "RACK")
    assert len(json_child["parent_box_id"]) == 36
    assert 8 <= len(table_rack["parent_box_id"]) < 36
    assert json_child["parent_box_id"].startswith(table_rack["parent_box_id"])

    csv_by_name = {
        row["name"]: row
        for row in _csv_records(
            uuid_ledger, "box", "list", "--columns", "parent_box_id"
        )
    }
    assert csv_by_name["RACK"]["parent_box_id"] == json_child["parent_box_id"]


def test_stock_parent_stock_id_is_shortened_in_the_table_only(
    uuid_ledger: Ledger,
) -> None:
    visible = [*STOCK_DEFAULT, "parent_stock_id", "source_aliquot_id"]
    table = _table_rows(
        _ok(
            uuid_ledger,
            "stock",
            "list",
            "--columns",
            "parent_stock_id,source_aliquot_id",
        ),
        _headers(visible),
    )
    csv_rows = _csv_rows(
        uuid_ledger, "stock", "list", "--columns", "parent_stock_id,source_aliquot_id"
    )
    json_rows = _json(
        uuid_ledger,
        "stock",
        "list",
        "--json",
        "--columns",
        "parent_stock_id,source_aliquot_id",
    )

    # The child stock is the one with a parent; it is last (same kind, by id).
    child = max(json_rows, key=lambda row: row["parent_stock_id"] is not None)
    assert child["parent_stock_id"] is not None
    assert len(child["parent_stock_id"]) == 36

    table_child = table[json_rows.index(child)]
    assert 8 <= len(table_child["parent_stock_id"]) < 36
    assert child["parent_stock_id"].startswith(table_child["parent_stock_id"])

    csv_child = dict(
        zip(csv_rows[0], csv_rows[json_rows.index(child) + 1], strict=True)
    )
    assert csv_child["parent_stock_id"] == child["parent_stock_id"]
    # An aliquot id is ``<stock id>.<seq>``, never a canonical uuid, so the
    # column is a no-op in every format: it stays whole even in the table.
    assert csv_child["source_aliquot_id"] == child["source_aliquot_id"]
    assert (
        table[json_rows.index(child)]["source_aliquot_id"]
        == child["source_aliquot_id"]
    )


def test_aliquot_uuid_columns_are_shortened_in_the_table_only(
    uuid_ledger: Ledger,
) -> None:
    columns = "stock_id,entity_id,box_id"
    visible = [*ALIQUOT_DEFAULT, "stock_id", "entity_id", "box_id"]
    table = _table_rows(
        _ok(uuid_ledger, "aliquot", "list", "--columns", columns), _headers(visible)
    )
    csv_rows = _csv_rows(uuid_ledger, "aliquot", "list", "--columns", columns)
    json_rows = _json(uuid_ledger, "aliquot", "list", "--json", "--columns", columns)

    assert len(csv_rows) > 1
    assert len(table) == len(json_rows) == len(csv_rows) - 1
    shortened = 0
    for position, json_row in enumerate(json_rows):
        csv_row = dict(zip(csv_rows[0], csv_rows[position + 1], strict=True))
        for column in ("stock_id", "entity_id", "box_id"):
            if json_row[column] is None:  # an aliquot that is out of stock
                assert table[position][column] == ""
                assert csv_row[column] == ""
                continue
            assert len(json_row[column]) == 36
            assert csv_row[column] == json_row[column]
            assert 8 <= len(table[position][column]) < 36
            assert json_row[column].startswith(table[position][column])
            shortened += 1
    assert shortened >= 3


# ---------------------------------------------------------------------------
# CLI: the aliquot note header is not a column name
# ---------------------------------------------------------------------------


def test_aliquot_notes_header_is_not_a_column_name(columns_ledger: Ledger) -> None:
    error = _usage_error(columns_ledger, "aliquot", "list", "--columns", "*notes")
    assert "unknown column(s) for --columns: *notes" in str(error)


def test_aliquot_stock_notes_keeps_its_header_in_the_table(
    columns_ledger: Ledger,
) -> None:
    table_output = _ok(columns_ledger, "aliquot", "list")
    assert "*notes" in table_output.splitlines()[0]
    assert "stock_notes" not in table_output.splitlines()[0]

    csv_rows = _csv_rows(columns_ledger, "aliquot", "list")
    assert csv_rows[0][-1] == "stock_notes"

    json_row = _json(columns_ledger, "aliquot", "list", "--json")[0]
    assert json_row["stock_notes"] == "the stock note"

    table = _table_rows(table_output, _headers(ALIQUOT_DEFAULT))
    assert table[0]["*notes"]


# ---------------------------------------------------------------------------
# CLI: usage errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "default"), LISTS)
def test_column_usage_errors_exit_2(
    columns_ledger: Ledger, args: tuple[str, ...], default: list[str]
) -> None:
    cases = [
        (("--columns", "bogus"), "unknown column"),
        (("--hide-columns", "bogus"), "unknown column"),
        (("--columns", "id", "--hide-columns", "id"), "cannot both show and hide"),
        (("--hide-columns", ",".join(default)), "cannot hide all columns"),
        (("--columns", "id,"), "empty column name"),
    ]
    for flags, message in cases:
        error = _usage_error(columns_ledger, *args, *flags)
        assert message in str(error), (flags, str(error))
