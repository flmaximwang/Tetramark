"""``--sort`` on the four object list commands (entity, stock, aliquot, box).

The list commands share one sort engine (:func:`~tetramark.cli.output.parse_sort_keys`,
:func:`~tetramark.cli.output.resolve_sort_keys`, :func:`~tetramark.cli.output.sort_rows`)
and one per-list resolver (:func:`~tetramark.cli.list_columns.resolve_list_sort`).
These tests cover:

* unit tests (``fast``, Dolt-free) for key parsing, direction syntax,
  deduplication, validation errors, typed numeric/text/date/list sorting,
  ``NULL``/empty-list always-last semantics, multi-key stability, and mixed-type
  safety;
* real-ledger CLI tests across ``tm entity list``, ``tm stock list``,
  ``tm aliquot list`` and ``tm box list`` covering table/CSV/JSON parity,
  numeric decimal fields, hidden/non-default columns, multi-kind sparse fields,
  kind-scoped validation, and ``*notes`` header rejection.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
from decimal import Decimal

import pytest
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.cli.output import (
    SortKey,
    parse_sort_keys,
    resolve_sort_keys,
    sort_rows,
)
from tetramark.core.ledger import Ledger
from tetramark.errors import UsageError

#: Two kinds per object type, including decimal/int kind fields and a slotless
#: unlimited box (``capacity=None``) to test numeric sorting and NULLS LAST.
SORT_PRESET = """\
preset: sort_test
version: 6
description: Sorting fixture; two kinds per object type with numeric fields.
kinds:
  item:
    object: entity
    fields:
      category: {type: string, length: 32}
  plasmid:
    object: entity
    fields:
      resistance: {type: string, length: 32}
      size_bp: {type: int}
  lot:
    object: stock
    entity_kinds: [item, plasmid]
    fields:
      conc: {type: decimal}
  prep:
    object: stock
    entity_kinds: [item, plasmid]
    fields:
      batch: {type: string, length: 32}
  grid96:
    object: box
    geometry: {type: grid, rows: "A-H", cols: "1-12"}
  shelf:
    object: box
    geometry: {type: slotless}
    fields:
      shelf_code: {type: string, length: 32}
"""


# ---------------------------------------------------------------------------
# Fast unit tests (Dolt-free)
# ---------------------------------------------------------------------------


@pytest.mark.fast
def test_parse_sort_keys_supports_prefix_suffix_comma_and_repeat() -> None:
    keys = parse_sort_keys(["kind, -count", "+name", "created_at:DESC", "id:asc"])
    assert keys == [
        SortKey("kind", False),
        SortKey("count", True),
        SortKey("name", False),
        SortKey("created_at", True),
        SortKey("id", False),
    ]


@pytest.mark.fast
def test_parse_sort_keys_deduplicates_matching_direction_preserving_order() -> None:
    keys = parse_sort_keys(["name", "name:asc", "+name", "-id", "id:desc"])
    assert keys == [SortKey("name", False), SortKey("id", True)]


@pytest.mark.fast
@pytest.mark.parametrize(
    "raw",
    [
        [""],
        ["   "],
        ["a,,b"],
        ["-"],
        ["+"],
        [":desc"],
        ["name:"],
        ["name:up"],
        ["name:asc:desc"],
        ["-name:desc"],
        ["+name:asc"],
        ["-name:asc"],
        ["name", "-name"],
        ["name:asc,name:desc"],
    ],
)
def test_parse_sort_keys_rejects_malformed_or_conflicting_specs(
    raw: list[str],
) -> None:
    with pytest.raises(UsageError) as exc_info:
        parse_sort_keys(raw)
    assert exc_info.value.exit_code == 2


@pytest.mark.fast
def test_resolve_sort_keys_checks_allowed_columns() -> None:
    assert resolve_sort_keys([], allowed={"id", "name"}) == []
    assert resolve_sort_keys(["-name"], allowed={"id", "name"}) == [
        SortKey("name", True)
    ]
    with pytest.raises(UsageError, match="unknown column\\(s\\) for --sort: nope"):
        resolve_sort_keys(["name", "nope"], allowed={"id", "name"})


@pytest.mark.fast
def test_sort_rows_handles_numeric_strings_nulls_last_and_stability() -> None:
    rows = [
        {"id": "1", "qty": "20.0", "tag": "b"},
        {"id": "2", "qty": None, "tag": "a"},
        {"id": "3", "qty": "100.0", "tag": "a"},
        {"id": "4", "qty": "9.5", "tag": "b"},
        {"id": "5", "qty": "20", "tag": "a"},
    ]
    asc = sort_rows(rows, [SortKey("qty", False)], numeric_columns={"qty"})
    assert [r["id"] for r in asc] == ["4", "1", "5", "3", "2"]

    desc = sort_rows(rows, [SortKey("qty", True)], numeric_columns={"qty"})
    assert [r["id"] for r in desc] == ["3", "1", "5", "4", "2"]

    # Multi-key: tag asc, qty desc; ties preserve original order, NULLs last.
    multi = sort_rows(
        rows,
        [SortKey("tag", False), SortKey("qty", True)],
        numeric_columns={"qty"},
    )
    assert [r["id"] for r in multi] == ["3", "5", "2", "1", "4"]
    # Input list is not mutated.
    assert [r["id"] for r in rows] == ["1", "2", "3", "4", "5"]


@pytest.mark.fast
def test_sort_rows_handles_case_dates_lists_bools_and_mixed_types() -> None:
    rows = [
        {
            "id": "1",
            "name": "beta",
            "aliases": [],
            "flag": True,
            "when": dt.date(2026, 2, 1),
            "mixed": "text",
        },
        {
            "id": "2",
            "name": "Alpha",
            "aliases": ["z-alias"],
            "flag": False,
            "when": dt.date(2026, 1, 15),
            "mixed": Decimal("12.5"),
        },
        {
            "id": "3",
            "name": "alpha",
            "aliases": ["a-alias"],
            "flag": True,
            "when": dt.date(2026, 3, 10),
            "mixed": 2,
        },
    ]
    by_name = sort_rows(rows, [SortKey("name", False)])
    assert [r["id"] for r in by_name] == ["2", "3", "1"]

    by_aliases_asc = sort_rows(rows, [SortKey("aliases", False)])
    assert [r["id"] for r in by_aliases_asc] == ["3", "2", "1"]

    by_aliases_desc = sort_rows(rows, [SortKey("aliases", True)])
    assert [r["id"] for r in by_aliases_desc] == ["2", "3", "1"]

    by_when = sort_rows(rows, [SortKey("when", True)])
    assert [r["id"] for r in by_when] == ["3", "1", "2"]

    by_flag = sort_rows(rows, [SortKey("flag", False)])
    assert [r["id"] for r in by_flag] == ["2", "1", "3"]

    by_mixed = sort_rows(rows, [SortKey("mixed", False)], numeric_columns={"mixed"})
    assert [r["id"] for r in by_mixed] == ["3", "2", "1"]


# ---------------------------------------------------------------------------
# CLI integration tests (real Dolt ledger)
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, dolt_env: dict[str, str]) -> None:
    for key, value in dolt_env.items():
        monkeypatch.setenv(key, value)


def invoke(ledger: Ledger, *args: str):
    return CliRunner().invoke(app, ["--ledger", str(ledger.path), *args])


def _ok(ledger: Ledger, *args: str) -> str:
    result = invoke(ledger, *args)
    assert result.exit_code == 0, result.output
    return result.output


def _json(ledger: Ledger, *args: str):
    return json.loads(_ok(ledger, *args, "--json"))


def _csv_records(ledger: Ledger, *args: str) -> list[dict[str, str]]:
    rows = list(csv.reader(io.StringIO(_ok(ledger, "--format", "csv", *args))))
    return [dict(zip(rows[0], row, strict=True)) for row in rows[1:]]


def _usage_error(ledger: Ledger, *args: str) -> UsageError:
    result = invoke(ledger, *args)
    assert isinstance(result.exception, UsageError), result.output
    assert result.exception.exit_code == 2
    return result.exception


@pytest.fixture
def sort_ledger(cli_env: None, ledger_factory, tmp_path) -> Ledger:
    preset = tmp_path / "sort_test.yaml"
    preset.write_text(SORT_PRESET, encoding="utf-8")
    ledger = ledger_factory([preset], name="list-sort", id_prefix="88")

    # Entities: 2 plasmids (with size_bp & resistance) + 1 item (lacks plasmid fields)
    e_zeta = ledger.entities.add(
        "plasmid",
        name="pZeta",
        values={"resistance": "kan", "size_bp": 10000},
    )
    e_alpha = ledger.entities.add(
        "plasmid",
        name="pAlpha",
        values={"resistance": "amp", "size_bp": 2500},
    )
    e_beta = ledger.entities.add(
        "item",
        name="BetaBuffer",
        values={"category": "buffer"},
    )
    ledger.aliases.add("entity", e_zeta["id"], "z-ref")
    ledger.aliases.add("entity", e_alpha["id"], "a-ref")

    # Boxes: 2 grid96 (capacity 96, different occupied) + 1 slotless shelf (capacity None)
    ledger.boxes.add("grid96", "BOX-Z")
    ledger.boxes.add("grid96", "BOX-A")
    ledger.boxes.add("shelf", "SHELF-UNLIMITED", values={"shelf_code": "S1"})

    # Stocks & aliquots: different concentrations (decimal strings) and quantities
    ledger.stocks.add(
        "lot",
        entity=e_zeta["id"],
        values={"conc": "100.0", "notes": "high conc"},
        aliquots=2,
        box="BOX-Z",
        slots=["A1", "A2"],
        quantity="100",
        unit="ul",
    )
    ledger.stocks.add(
        "lot",
        entity=e_alpha["id"],
        values={"conc": "9.5", "notes": "low conc"},
        aliquots=1,
        box="BOX-A",
        slots=["A1"],
        quantity="9.5",
        unit="ul",
    )
    ledger.stocks.add(
        "lot",
        entity=e_alpha["id"],
        values={"conc": "20.0", "notes": "mid conc"},
        aliquots=1,
        box="BOX-Z",
        slots=["B1"],
        quantity="20",
        unit="ul",
    )
    ledger.stocks.add(
        "prep",
        entity=e_beta["id"],
        values={"batch": "B1", "notes": "prep note"},
        aliquots=1,
        box="SHELF-UNLIMITED",
    )
    return ledger


def test_entity_list_sort_single_multi_hidden_and_sparse_columns(
    sort_ledger: Ledger,
) -> None:
    asc = _json(sort_ledger, "entity", "list", "--sort", "name")
    assert [r["name"] for r in asc] == ["BetaBuffer", "pAlpha", "pZeta"]

    desc = _json(sort_ledger, "entity", "list", "--sort", "-name")
    assert [r["name"] for r in desc] == ["pZeta", "pAlpha", "BetaBuffer"]

    desc_colon = _json(sort_ledger, "entity", "list", "--sort", "name:desc")
    assert [r["name"] for r in desc_colon] == ["pZeta", "pAlpha", "BetaBuffer"]

    # Multi-key: aliquots_in_stock desc (pAlpha=2, pZeta=2, BetaBuffer=1), name asc
    multi = _json(
        sort_ledger, "entity", "list", "--sort", "-aliquots_in_stock,name"
    )
    assert [r["name"] for r in multi] == ["pAlpha", "pZeta", "BetaBuffer"]

    # Sort by a non-default sparse kind field (BetaBuffer lacks size_bp -> always last)
    by_size_asc = _json(sort_ledger, "entity", "list", "--sort", "size_bp")
    assert [r["name"] for r in by_size_asc] == ["pAlpha", "pZeta", "BetaBuffer"]

    by_size_desc = _json(sort_ledger, "entity", "list", "--sort", "-size_bp")
    assert [r["name"] for r in by_size_desc] == ["pZeta", "pAlpha", "BetaBuffer"]

    # Sort by hidden column still works
    hidden = _json(
        sort_ledger,
        "entity",
        "list",
        "--hide-columns",
        "name",
        "--sort",
        "-name",
    )
    assert len(hidden) == 3
    assert "name" not in hidden[0]
    assert [r["id"] for r in hidden] == [r["id"] for r in desc]

    # Sort by aliases (BetaBuffer has no aliases -> always last)
    by_alias = _json(sort_ledger, "entity", "list", "--sort", "-aliases")
    assert [r["name"] for r in by_alias] == ["pZeta", "pAlpha", "BetaBuffer"]

    # Kind-scoped list rejects another kind's field
    _usage_error(sort_ledger, "entity", "list", "item", "--sort", "resistance")


def test_stock_list_sort_decimal_field_and_format_parity(
    sort_ledger: Ledger,
) -> None:
    # conc is a decimal field on lot (9.5, 20.0, 100.0); prep lacks conc -> last
    asc = _json(sort_ledger, "stock", "list", "--sort", "conc")
    assert [r.get("conc") for r in asc] == ["9.500000", "20.000000", "100.000000", None]

    desc = _json(sort_ledger, "stock", "list", "--sort", "conc:desc")
    assert [r.get("conc") for r in desc] == ["100.000000", "20.000000", "9.500000", None]

    # CSV and table match JSON order
    csv_rows = _csv_records(
        sort_ledger, "stock", "list", "--columns", "conc", "--sort", "-conc"
    )
    assert [r["id"] for r in csv_rows] == [r["id"] for r in desc]

    table_out = _ok(
        sort_ledger, "stock", "list", "--columns", "conc", "--sort", "-conc"
    )
    lines = [line for line in table_out.splitlines()[1:] if line.strip()]
    assert [line.split()[0] for line in lines] == [r["id"] for r in desc]


def test_aliquot_list_sort_numeric_quantity_and_rejects_header_alias(
    sort_ledger: Ledger,
) -> None:
    # Quantities: 9.5, 20, 100, 100, and None (from prep tube) -> NULL last
    asc = _json(sort_ledger, "aliquot", "list", "--sort", "quantity")
    assert [r["quantity"] for r in asc] == [
        "9.500000",
        "20.000000",
        "100.000000",
        "100.000000",
        None,
    ]

    desc = _json(sort_ledger, "aliquot", "list", "--sort", "-quantity")
    assert [r["quantity"] for r in desc] == [
        "100.000000",
        "100.000000",
        "20.000000",
        "9.500000",
        None,
    ]

    # Sort by stock_notes works; table header *notes is rejected
    by_note = _json(sort_ledger, "aliquot", "list", "--sort", "stock_notes")
    assert [r["stock_notes"] for r in by_note] == [
        "high conc",
        "high conc",
        "low conc",
        "mid conc",
        "prep note",
    ]
    _usage_error(sort_ledger, "aliquot", "list", "--sort", "*notes")


def test_box_list_sort_occupied_and_nullable_capacity(
    sort_ledger: Ledger,
) -> None:
    # Occupied counts: BOX-Z=3, BOX-A=1, SHELF-UNLIMITED=1
    by_occ = _json(sort_ledger, "box", "list", "--sort", "-occupied", "--sort", "name")
    assert [(r["name"], r["occupied"]) for r in by_occ] == [
        ("BOX-Z", 3),
        ("BOX-A", 1),
        ("SHELF-UNLIMITED", 1),
    ]

    # Capacity: BOX-A=96, BOX-Z=96, SHELF-UNLIMITED=None (always last)
    by_cap_asc = _json(sort_ledger, "box", "list", "--sort", "capacity,name")
    assert [r["name"] for r in by_cap_asc] == ["BOX-A", "BOX-Z", "SHELF-UNLIMITED"]

    by_cap_desc = _json(sort_ledger, "box", "list", "--sort", "-capacity,-name")
    assert [r["name"] for r in by_cap_desc] == ["BOX-Z", "BOX-A", "SHELF-UNLIMITED"]


@pytest.mark.parametrize(
    "cmd",
    [
        ("entity", "list"),
        ("stock", "list"),
        ("aliquot", "list"),
        ("box", "list"),
    ],
)
def test_all_list_commands_reject_invalid_sort_options(
    sort_ledger: Ledger, cmd: tuple[str, str]
) -> None:
    _usage_error(sort_ledger, *cmd, "--sort", "no_such_column")
    _usage_error(sort_ledger, *cmd, "--sort", "id:sideways")
    _usage_error(sort_ledger, *cmd, "--sort", "id,-id")
