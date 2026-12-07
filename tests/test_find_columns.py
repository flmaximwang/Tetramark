"""``tm find --columns`` / ``--hide-columns`` and on-demand field enrichment.

The default ``find`` row is a fixed small record; every other field (``notes``,
``created_at``, kind fields, the aliquot join) is fetched only when a caller
asks for it, in one extra batched read.  These tests pin:

* base columns (``aliases``, ``name``, ``score``, ``rewrite``) cost no extra
  read at all;
* core and kind-specific fields are merged across mixed object types
  (entity, stock, aliquot, box) in the table, CSV and JSON forms;
* ``--hide-columns`` (alone and combined with ``--columns``) and the ``--json``
  projection to exactly the visible columns;
* table-only UUID shortening for ``id`` and added UUID columns, while CSV and
  JSON keep the full 36-character ids;
* the rewrite paths, ``--available-only`` and filter-only ``--where`` use the
  same enrichment;
* bad columns fail with exit code 2 *before* the search runs.

Real Dolt, never a mock, like the rest of the suite.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from conftest import PRESETS
from tetramark.cli.app import app
from tetramark.cli.find import FIND_COLUMNS
from tetramark.core.ledger import Ledger, open as open_ledger
from tetramark.errors import UsageError

# ``chain`` adds the plasmid entity and bacterial stock kinds (backbone,
# strain); ``boxfields`` adds a box kind with integer fields (count).
PRESETS_FOR_COLUMNS = [str(PRESETS / "chain"), str(PRESETS / "boxfields")]


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, dolt_env: dict[str, str]) -> None:
    """Run the CLI with the same isolated Dolt/Git environment as the ledger."""
    for key, value in dolt_env.items():
        monkeypatch.setenv(key, value)


def invoke(ledger: Ledger, *args: str) -> Any:
    return CliRunner().invoke(
        app, ["--ledger", str(ledger.path), "find", *args]
    )


def invoke_csv(ledger: Ledger, *args: str) -> Any:
    """CSV is the global ``--format`` option, so it precedes the subcommand."""
    return CliRunner().invoke(
        app, ["--ledger", str(ledger.path), "--format", "csv", "find", *args]
    )


def count_queries(
    monkeypatch: pytest.MonkeyPatch, ledger: Ledger
) -> list[list[Any]]:
    """Record every ``query_many`` batch (the API and CLI both go through it)."""
    calls: list[list[Any]] = []
    driver_cls = type(ledger.driver)
    original = driver_cls.query_many

    def counted(
        self: Any, statements: list[tuple[str, Any]], *, fill_columns: bool = True
    ) -> list[list[dict[str, Any]]]:
        calls.append(list(statements))
        return original(self, statements, fill_columns=fill_columns)

    monkeypatch.setattr(driver_cls, "query_many", counted)
    return calls


def csv_rows(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


def by_id(rows: list[dict[str, Any]], object_id: str) -> dict[str, Any]:
    matches = [row for row in rows if row["id"] == object_id]
    assert len(matches) == 1, rows
    return matches[0]


def header(text: str) -> list[str]:
    return next(csv.reader(io.StringIO(text)))


@pytest.fixture
def find_data(ledger_factory, cli_env) -> dict[str, Any]:
    """One ledger with a hit of every object type, all aliased ``HIT``."""
    ledger = ledger_factory(PRESETS_FOR_COLUMNS, name="find-columns")
    item = ledger.entities.add(
        "item",
        name="alpha",
        values={"category": "reagent", "notes": "keepcold"},
    )
    plasmid = ledger.entities.add(
        "plasmid",
        name="pAlpha",
        values={"backbone": "puc", "sequence": "ACGT"},
    )
    beta = ledger.entities.add(
        "item", name="beta", values={"category": "reagent", "notes": "spare"}
    )
    box = ledger.boxes.add("grid96", "BOX", notes="gridnotes")
    fbox = ledger.boxes.add(
        "fieldbox", "FBOX", values={"code": "fbox", "count": 7}
    )
    lot = ledger.stocks.add(
        "lot",
        entity=item["id"],
        values={"supplier": "acme", "notes": "coldchain"},
        aliquots=2,
        box="BOX",
        slots=("A1", "A2"),
        quantity=5,
        unit="uL",
    )
    bacterial = ledger.stocks.add(
        "bacterial",
        entity=plasmid["id"],
        values={"strain": "DH5a", "notes": "bactnotes"},
        aliquots=1,
        box="BOX",
        slots=("B1",),
    )
    gone = ledger.stocks.add(
        "lot",
        entity=beta["id"],
        values={"supplier": "gone"},
        aliquots=1,
        status="consumed",
    )

    # One alias per object, all sharing a substring so one search ("ZEB")
    # returns hits of every object type at once.
    aliases = {
        "item": "ZEB-item",
        "plasmid": "ZEB-plasmid",
        "beta": "ZEB-beta",
        "box": "ZEB-box",
        "fbox": "ZEB-fbox",
        "lot": "ZEB-lot",
        "bacterial": "ZEB-bact",
        "gone": "ZEB-gone",
        "aliquot": "ZEB-aliquot",
        "bact_aliquot": "ZEB-bact-quot",
        "gone_aliquot": "ZEB-gone-quot",
    }
    tagged = [
        ("entity", item["id"], aliases["item"]),
        ("entity", plasmid["id"], aliases["plasmid"]),
        ("entity", beta["id"], aliases["beta"]),
        ("stock", lot["id"], aliases["lot"]),
        ("stock", bacterial["id"], aliases["bacterial"]),
        ("stock", gone["id"], aliases["gone"]),
        ("aliquot", lot["aliquots"][0], aliases["aliquot"]),
        ("aliquot", bacterial["aliquots"][0], aliases["bact_aliquot"]),
        ("aliquot", gone["aliquots"][0], aliases["gone_aliquot"]),
        ("box", box["id"], aliases["box"]),
        ("box", fbox["id"], aliases["fbox"]),
    ]
    for object_type, object_id, alias in tagged:
        ledger.aliases.add(object_type, object_id, alias)

    return {
        "ledger": ledger,
        "item": item,
        "plasmid": plasmid,
        "beta": beta,
        "box": box,
        "fbox": fbox,
        "lot": lot,
        "bacterial": bacterial,
        "gone": gone,
        "aliquot": ledger.aliquots.show(lot["aliquots"][0]),
        "stock": ledger.stocks.show(lot["id"]),
        "aliases": aliases,
    }


# ---------------------------------------------------------------------------
# Base columns: no extra read
# ---------------------------------------------------------------------------


def test_base_columns_need_no_extra_query(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = find_data["ledger"]
    calls = count_queries(monkeypatch, ledger)

    results = ledger.find(
        "ZEB", extra_columns=("aliases", "name", "score", "rewrite")
    )

    # Exactly the one batched read of a plain search: nothing to enrich.
    assert len(calls) == 1, f"find issued {len(calls)} query_many calls"
    row = by_id(results, find_data["item"]["id"])
    assert row["aliases"] == [find_data["aliases"]["item"]]
    assert row["name"] == "alpha"
    assert row["score"] > 0
    assert row.get("rewrite") is None


def test_columns_base_fields_cli(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = find_data["ledger"]
    calls = count_queries(monkeypatch, ledger)

    result = invoke_csv(
        ledger, "ZEB", "--columns", "aliases,name,score,rewrite"
    )

    assert result.exit_code == 0, result.output
    rows = csv_rows(result.output)
    assert header(result.output) == FIND_COLUMNS + [
        "aliases",
        "name",
        "score",
        "rewrite",
    ]
    row = by_id(rows, find_data["plasmid"]["id"])
    assert row["name"] == "pAlpha"
    assert row["aliases"] == find_data["aliases"]["plasmid"]
    # One read opens the ledger, one read is the search: no enrichment read.
    assert len(calls) == 2, [len(batch) for batch in calls]


# ---------------------------------------------------------------------------
# Core and kind-specific fields across mixed object types
# ---------------------------------------------------------------------------

CORE_AND_KIND_COLUMNS = [
    "notes",
    "created_at",
    "entity_id",
    "stock_id",
    "status",
    "quantity",
    "stock_notes",
    "backbone",
    "strain",
    "count",
]


def assert_enriched_rows(
    rows: list[dict[str, Any]], data: dict[str, Any], *, text: bool
) -> None:
    """One assertion set shared by the table, CSV and JSON enrichment tests."""
    aliquot = data["aliquot"]
    lot = data["lot"]

    def value(row: dict[str, Any], name: str) -> Any:
        found = row[name]
        return found

    item_row = by_id(rows, data["item"]["id"])
    assert value(item_row, "notes") == "keepcold"
    assert value(item_row, "backbone") in (None, "")
    assert value(item_row, "strain") in (None, "")
    assert value(item_row, "count") in (None, "")
    assert value(item_row, "stock_id") in (None, "")

    plasmid_row = by_id(rows, data["plasmid"]["id"])
    assert value(plasmid_row, "backbone") == "puc"
    assert value(plasmid_row, "notes") in (None, "")

    stock_row = by_id(rows, lot["id"])
    assert value(stock_row, "notes") == "coldchain"
    assert value(stock_row, "entity_id") == data["item"]["id"]
    assert value(stock_row, "backbone") in (None, "")

    bacterial_row = by_id(rows, data["bacterial"]["id"])
    assert value(bacterial_row, "strain") == "DH5a"
    assert value(bacterial_row, "notes") == "bactnotes"

    aliquot_row = by_id(rows, lot["aliquots"][0])
    assert value(aliquot_row, "stock_id") == lot["id"]
    assert str(value(aliquot_row, "quantity")) == str(aliquot["quantity"])
    assert value(aliquot_row, "stock_notes") == "coldchain"
    assert value(aliquot_row, "status") == aliquot["status"]
    assert value(aliquot_row, "entity_id") == data["item"]["id"]
    # ``notes`` is not an aliquot field (it borrows its stock's as
    # ``stock_notes``), so the requested column stays empty for it.
    assert value(aliquot_row, "notes") in (None, "")

    box_row = by_id(rows, data["box"]["id"])
    assert value(box_row, "notes") == "gridnotes"
    assert value(box_row, "created_at")

    fbox_row = by_id(rows, data["fbox"]["id"])
    assert str(value(fbox_row, "count")) == "7"
    assert value(fbox_row, "created_at")
    assert value(fbox_row, "strain") in (None, "")
    assert value(fbox_row, "entity_id") in (None, "")

    # created_at is a core column of every object type, aliquots included.
    assert value(item_row, "created_at")
    assert value(stock_row, "created_at")
    assert value(aliquot_row, "created_at")


def test_columns_enrich_core_and_kind_fields_csv(find_data: dict[str, Any]) -> None:
    ledger = find_data["ledger"]
    result = invoke_csv(
        ledger, "ZEB", "--columns", ",".join(CORE_AND_KIND_COLUMNS)
    )

    assert result.exit_code == 0, result.output
    rows = csv_rows(result.output)
    assert header(result.output) == FIND_COLUMNS + CORE_AND_KIND_COLUMNS
    assert len(rows) == 11, rows
    assert_enriched_rows(rows, find_data, text=True)


def test_columns_enrich_core_and_kind_fields_json(find_data: dict[str, Any]) -> None:
    ledger = find_data["ledger"]
    result = invoke(
        ledger, "ZEB", "--columns", ",".join(CORE_AND_KIND_COLUMNS), "--json"
    )

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    # Projected JSON keeps every visible column, with null where the hit's
    # own type or kind does not provide the field.
    for row in rows:
        assert set(row) == set(FIND_COLUMNS + CORE_AND_KIND_COLUMNS)
    assert_enriched_rows(rows, find_data, text=False)


def test_columns_enrich_core_and_kind_fields_table(find_data: dict[str, Any]) -> None:
    ledger = find_data["ledger"]
    result = invoke(ledger, "ZEB", "--columns", "notes,backbone,strain,count")

    assert result.exit_code == 0, result.output
    header_block = "\n".join(result.output.splitlines()[:3])
    for name in ("notes", "backbone", "strain", "count"):
        assert name in header_block
    text = result.output
    assert "keepcold" in text
    assert "coldchain" in text
    assert "bactnotes" in text
    assert "gridnotes" in text
    assert "puc" in text
    assert "DH5a" in text


# ---------------------------------------------------------------------------
# --hide-columns and --columns --hide-columns
# ---------------------------------------------------------------------------


def test_hide_columns_in_table_csv_and_json(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = find_data["ledger"]
    hidden = ["location", "match"]
    calls = count_queries(monkeypatch, ledger)

    table = invoke(ledger, "ZEB", "--hide-columns", ",".join(hidden))
    assert table.exit_code == 0, table.output
    table_header = next(
        line for line in table.output.splitlines() if line.strip()
    )
    for name in hidden:
        assert name not in table_header.split()
    for name in ("rank", "object", "kind", "id", "summary"):
        assert name in table_header.split()

    csv_result = invoke_csv(ledger, "ZEB", "--hide-columns", ",".join(hidden))
    assert csv_result.exit_code == 0, csv_result.output
    assert header(csv_result.output) == [
        name for name in FIND_COLUMNS if name not in hidden
    ]

    json_result = invoke(ledger, "ZEB", "--hide-columns", ",".join(hidden), "--json")
    assert json_result.exit_code == 0, json_result.output
    # Hiding never asks for a field outside the base set: each of the three
    # invocations costs only its open read plus the one search batch.
    assert len(calls) == 6, [len(batch) for batch in calls]
    expected = set(FIND_COLUMNS) - set(hidden)
    for row in json.loads(json_result.output):
        assert set(row) == expected


def test_columns_and_hide_columns_combine(find_data: dict[str, Any]) -> None:
    ledger = find_data["ledger"]
    # --columns is repeatable as well as comma-separated.
    result = invoke_csv(
        ledger,
        "ZEB",
        "--columns",
        "notes",
        "--columns",
        "entity_id",
        "--hide-columns",
        "location,match",
    )

    assert result.exit_code == 0, result.output
    expected = [
        "rank",
        "object",
        "kind",
        "id",
        "summary",
        "notes",
        "entity_id",
    ]
    assert header(result.output) == expected

    table = invoke(
        ledger,
        "ZEB",
        "--columns",
        "notes",
        "--columns",
        "entity_id",
        "--hide-columns",
        "location,match",
    )
    assert table.exit_code == 0, table.output
    # Table mode auto-appends every matched column not already visible or hidden
    # ("ZEB" matched on aliases).
    assert table.output.splitlines()[0].split() == expected + ["aliases"]
    # A dropped column is not in the header (values may still mention it).
    assert "location" not in table.output.splitlines()[0]
    assert "match" not in table.output.splitlines()[0]

    json_result = invoke(
        ledger,
        "ZEB",
        "--columns",
        "notes",
        "--columns",
        "entity_id",
        "--hide-columns",
        "location,match",
        "--json",
    )
    assert json_result.exit_code == 0, json_result.output
    for row in json.loads(json_result.output):
        assert set(row) == set(expected)


def test_json_without_flags_keeps_full_record(find_data: dict[str, Any]) -> None:
    ledger = find_data["ledger"]
    default = invoke(ledger, "ZEB", "--json")
    projected = invoke(ledger, "ZEB", "--columns", "notes", "--json")

    assert default.exit_code == 0, default.output
    assert projected.exit_code == 0, projected.output
    full_row = by_id(json.loads(default.output), find_data["item"]["id"])
    projected_row = by_id(json.loads(projected.output), find_data["item"]["id"])

    # The full record carries fields outside the visible columns ...
    assert "score" in full_row and "aliases" in full_row
    # ... the projected one is exactly the visible columns.
    assert set(projected_row) == set(FIND_COLUMNS + ["notes"])
    assert projected_row["notes"] == "keepcold"


# ---------------------------------------------------------------------------
# Table-only UUID shortening
# ---------------------------------------------------------------------------


def test_uuid_columns_shorten_in_table_only(find_data: dict[str, Any]) -> None:
    ledger = find_data["ledger"]
    columns = "entity_id,stock_id,box_id"
    # Entity and box ids are uuids; stock ids are the preset's datecodes and
    # are never shortened (they are not uuids).
    uuid_ids = [
        find_data["item"]["id"],
        find_data["plasmid"]["id"],
        find_data["box"]["id"],
        find_data["fbox"]["id"],
    ]

    table = invoke(ledger, "ZEB", "--columns", columns)
    assert table.exit_code == 0, table.output
    for full in uuid_ids:
        assert full not in table.output, full
        assert full[:8] in table.output, full
    # A non-uuid id is left alone in the table.
    assert find_data["lot"]["id"] in table.output

    csv_result = invoke_csv(ledger, "ZEB", "--columns", columns)
    assert csv_result.exit_code == 0, csv_result.output
    rows = csv_rows(csv_result.output)
    aliquot_row = by_id(rows, find_data["aliquot"]["id"])
    assert aliquot_row["stock_id"] == find_data["lot"]["id"]
    assert aliquot_row["entity_id"] == find_data["item"]["id"]
    assert aliquot_row["box_id"] == find_data["box"]["id"]
    # The table shortened the default ``id`` column, the machine formats did not.
    assert aliquot_row["id"] == find_data["aliquot"]["id"]
    entity_row = by_id(rows, find_data["item"]["id"])
    assert entity_row["id"] == find_data["item"]["id"]

    json_result = invoke(ledger, "ZEB", "--columns", columns, "--json")
    assert json_result.exit_code == 0, json_result.output
    json_rows = json.loads(json_result.output)
    json_aliquot = by_id(json_rows, find_data["aliquot"]["id"])
    assert json_aliquot["stock_id"] == find_data["lot"]["id"]
    assert json_aliquot["entity_id"] == find_data["item"]["id"]
    assert json_aliquot["box_id"] == find_data["box"]["id"]
    assert by_id(json_rows, find_data["item"]["id"])["id"] == find_data["item"]["id"]


# ---------------------------------------------------------------------------
# Rewrite paths
# ---------------------------------------------------------------------------


@pytest.fixture
def rewrite_data(ledger_factory, dolt_env, cli_env) -> dict[str, Any]:
    """A ledger whose ``find.rewrites`` maps ``old-<x>`` to ``<x>``."""
    ledger = ledger_factory([str(PRESETS / "base")], name="find-columns-rewrite")
    alpha = ledger.entities.add(
        "item",
        name="alpha",
        values={"category": "reagent", "notes": "rewrite-notes"},
    )
    path = ledger.path / "ledger.yaml"
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    payload["find"] = {
        "rewrites": [
            {
                "name": "strip-old",
                "pattern": r"^old-(?P<rest>.+)$",
                "replacement": r"\g<rest>",
            }
        ]
    }
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    ledger.close()
    reopened = open_ledger(ledger.path, env=dolt_env)
    return {"ledger": reopened, "alpha": alpha}


def test_columns_work_with_rewrite(rewrite_data: dict[str, Any]) -> None:
    ledger = rewrite_data["ledger"]
    result = invoke(
        ledger,
        "old-alpha",
        "--with-rewrite",
        "--columns",
        "notes,name,rewrite",
        "--json",
    )

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    row = by_id(rows, rewrite_data["alpha"]["id"])
    assert row["notes"] == "rewrite-notes"
    assert row["name"] == "alpha"
    assert row["rewrite"] == {"rule": "strip-old", "query": "alpha"}


def test_columns_work_with_rewrite_fallback(rewrite_data: dict[str, Any]) -> None:
    ledger = rewrite_data["ledger"]
    result = invoke(ledger, "old-alpha", "--columns", "notes", "--json")

    assert result.exit_code == 0, result.output
    # The fallback hint is printed before the JSON body (CliRunner merges it).
    assert "no match for 'old-alpha'" in result.output
    rows = json.loads(result.output[result.output.index("[") :])
    row = by_id(rows, rewrite_data["alpha"]["id"])
    assert row["notes"] == "rewrite-notes"


# ---------------------------------------------------------------------------
# --available-only and filter-only --where
# ---------------------------------------------------------------------------


def test_columns_work_with_available_only(find_data: dict[str, Any]) -> None:
    ledger = find_data["ledger"]
    result = invoke(ledger, "ZEB", "--available-only", "--columns", "status", "--json")

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    ids = {row["id"] for row in rows}
    # The consumed stock, its aliquot and the entity that only owns it are out.
    assert find_data["gone"]["id"] not in ids
    assert find_data["gone"]["aliquots"][0] not in ids
    assert find_data["beta"]["id"] not in ids
    # The available ones are in, including every box.
    assert find_data["lot"]["id"] in ids
    assert find_data["aliquot"]["id"] in ids
    assert find_data["box"]["id"] in ids
    for row in rows:
        assert "status" in row


def test_columns_work_with_where_filter_only(find_data: dict[str, Any]) -> None:
    ledger = find_data["ledger"]
    result = invoke(
        ledger, "--where", "strain=DH5a", "--columns", "strain,notes", "--json"
    )

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert [row["object"] for row in rows] == ["stock"]
    assert rows[0]["id"] == find_data["bacterial"]["id"]
    assert rows[0]["strain"] == "DH5a"
    assert rows[0]["notes"] == "bactnotes"


# ---------------------------------------------------------------------------
# Error cases: usage errors (exit code 2) before the search runs
# ---------------------------------------------------------------------------


def assert_usage_error(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch, *args: str
) -> None:
    ledger = find_data["ledger"]
    calls = count_queries(monkeypatch, ledger)
    result = invoke(ledger, "ZEB", *args)

    assert result.exception is not None, result.output
    assert isinstance(result.exception, UsageError)
    assert result.exception.exit_code == 2
    # Resolving the columns precedes the search: only opening the ledger read.
    assert len(calls) == 1, f"the search ran despite a bad column: {len(calls)}"


def test_unknown_column_is_a_usage_error(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert_usage_error(find_data, monkeypatch, "--columns", "nope")


def test_unknown_hidden_column_is_a_usage_error(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert_usage_error(find_data, monkeypatch, "--hide-columns", "nope")


def test_column_shown_and_hidden_is_a_usage_error(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert_usage_error(
        find_data, monkeypatch, "--columns", "notes", "--hide-columns", "notes"
    )


def test_hiding_every_column_is_a_usage_error(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert_usage_error(
        find_data, monkeypatch, "--hide-columns", ",".join(FIND_COLUMNS)
    )


def test_empty_column_name_is_a_usage_error(
    find_data: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert_usage_error(find_data, monkeypatch, "--columns", "notes,,name")
