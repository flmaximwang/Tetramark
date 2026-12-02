"""``tm find`` locations for every box geometry and ``--available-only``.

Two behaviours are pinned here (Tetramark-7zn.1):

* every aliquot reports a location whatever its box geometry: a grid box adds
  its slot (``FR-1/GridBox:A1``), a named box adds its slot name, and a
  slotless box reports its path alone (``FR-1/SH-1/Bag``).  Stock and entity
  rows aggregate the locations of their aliquots (sorted, deduplicated,
  comma-joined), and an unplaced aliquot stays empty;
* ``available_only`` (``--available-only``) keeps in-stock aliquots, stocks
  with at least one of them, entities owning such a stock, and every box.  The
  in-stock predicate comes from the stock kind's declared status set, never
  from a hard-coded ``stored``.

Everything runs against the real ``dolt`` binary, like the rest of the suite.
"""

from __future__ import annotations

import json

import pytest
import yaml
from typer.testing import CliRunner

from conftest import PRESETS
from tetramark.cli.app import app
from tetramark.core.ledger import Ledger, open as open_ledger
from tetramark.errors import LedgerError, UsageError

BASE = [str(PRESETS / "base")]
LEGACY = [str(PRESETS / "legacy")]


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, dolt_env: dict[str, str]) -> None:
    """Run the CLI with the same isolated Dolt/Git environment as the ledger."""
    for key, value in dolt_env.items():
        monkeypatch.setenv(key, value)


def run_cli(ledger: Ledger, *args: str):
    return CliRunner().invoke(
        app, ["--ledger", str(ledger.path), "find", *args]
    )


def ids(rows: list[dict]) -> list[str]:
    return [row["id"] for row in rows]


def only(rows: list[dict], object_type: str) -> dict:
    """The one row of ``object_type`` in a result (the search must be exact)."""
    matches = [row for row in rows if row["object"] == object_type]
    assert len(matches) == 1, rows
    return matches[0]


def tag(ledger: Ledger, pairs: list[tuple[str, str]], text: str) -> None:
    for object_type, object_id in pairs:
        ledger.aliases.add(object_type, object_id, text)


# ---------------------------------------------------------------------------
# Locations: grid, named and slotless boxes
# ---------------------------------------------------------------------------


def test_find_location_covers_grid_named_and_slotless_boxes(
    ledger_factory,
) -> None:
    ledger = ledger_factory(BASE, name="find-location")
    ledger.boxes.add("shelf", "FR-1")
    ledger.boxes.add("shelf", "SH-1", parent="FR-1")
    ledger.boxes.add("shelf", "Bag", parent="SH-1")
    ledger.boxes.add("grid96", "GridBox", parent="FR-1")
    ledger.boxes.add("rack", "Rack", parent="SH-1")

    alpha = ledger.entities.add("item", name="alpha")
    beta = ledger.entities.add("item", name="beta")

    grid_stock = ledger.stocks.add(
        "lot",
        entity=alpha["id"],
        values={"supplier": "acme"},
        box="GridBox",
        slots=("A1",),
    )
    bag_stock = ledger.stocks.add(
        "lot",
        entity=alpha["id"],
        values={"supplier": "acme"},
        box="Bag",
    )
    unplaced_stock = ledger.stocks.add(
        "lot", entity=alpha["id"], values={"supplier": "acme"}
    )
    # Two aliquots of one stock in two geometries: the stock aggregates both.
    multi_stock = ledger.stocks.add(
        "lot",
        entity=alpha["id"],
        values={"supplier": "acme"},
        aliquots=0,
    )
    ledger.aliquots.add(multi_stock["id"], box="GridBox", slots=("A2",))
    ledger.aliquots.add(multi_stock["id"], box="Rack", slots=("top",))
    rack_stock = ledger.stocks.add(
        "lot",
        entity=beta["id"],
        values={"supplier": "acme"},
        box="Rack",
        slots=("middle",),
    )

    # Grid: path and slot.
    assert (
        only(ledger.find(grid_stock["aliquots"][0]), "aliquot")["location"]
        == "FR-1/GridBox:A1"
    )
    # Slotless: the path alone, with no trailing colon.
    assert (
        only(ledger.find(bag_stock["aliquots"][0]), "aliquot")["location"]
        == "FR-1/SH-1/Bag"
    )
    # Named: path and slot name.
    assert (
        only(ledger.find(rack_stock["aliquots"][0]), "aliquot")["location"]
        == "FR-1/SH-1/Rack:middle"
    )
    # Unplaced: still blank.
    unplaced_aliquot = unplaced_stock["aliquots"][0]
    assert only(ledger.find(unplaced_aliquot), "aliquot")["location"] == ""

    # Stock rows aggregate their aliquots (sorted, deduplicated).
    assert only(ledger.find(grid_stock["id"]), "stock")["location"] == (
        "FR-1/GridBox:A1"
    )
    assert only(ledger.find(bag_stock["id"]), "stock")["location"] == (
        "FR-1/SH-1/Bag"
    )
    assert only(ledger.find(multi_stock["id"]), "stock")["location"] == (
        "FR-1/GridBox:A2, FR-1/SH-1/Rack:top"
    )
    assert only(ledger.find(unplaced_stock["id"]), "stock")["location"] == ""

    # Entity rows aggregate every placed aliquot of every owned stock.
    assert only(ledger.find(alpha["id"]), "entity")["location"] == (
        "FR-1/GridBox:A1, FR-1/GridBox:A2, FR-1/SH-1/Bag, "
        "FR-1/SH-1/Rack:top"
    )
    assert only(ledger.find(beta["id"]), "entity")["location"] == (
        "FR-1/SH-1/Rack:middle"
    )
    # Boxes keep their path.
    assert only(ledger.find("GridBox"), "box")["location"] == "FR-1/GridBox"


def test_find_location_stays_blank_for_out_of_stock_unplaced_tubes(
    ledger_factory,
) -> None:
    ledger = ledger_factory(BASE, name="find-location-out-of-stock")
    item = ledger.entities.add("item", name="spent-item")
    spent = ledger.stocks.add(
        "lot",
        entity=item["id"],
        values={"supplier": "acme"},
        status="consumed",
    )

    aliquot = only(ledger.find(spent["aliquots"][0]), "aliquot")
    assert aliquot["location"] == ""
    assert only(ledger.find(spent["id"]), "stock")["location"] == ""
    assert only(ledger.find(item["id"]), "entity")["location"] == ""


# ---------------------------------------------------------------------------
# available_only: all four object types
# ---------------------------------------------------------------------------


def test_find_available_only_filters_every_object_type(ledger_factory) -> None:
    ledger = ledger_factory(BASE, name="find-available")
    active = ledger.entities.add("item", name="active-item")
    spent = ledger.entities.add("item", name="spent-item")
    pending = ledger.entities.add("item", name="pending-item")
    shelf_box = ledger.boxes.add("grid96", "OnShelfBox")
    spare_box = ledger.boxes.add("shelf", "SpareShelf")

    active_stock = ledger.stocks.add(
        "lot",
        entity=active["id"],
        values={"supplier": "acme"},
        box="OnShelfBox",
        slots=("A1",),
    )
    spent_stock = ledger.stocks.add(
        "lot",
        entity=spent["id"],
        values={"supplier": "acme"},
        status="consumed",
    )
    pending_stock = ledger.stocks.add(
        "lot",
        entity=pending["id"],
        values={"supplier": "acme"},
        status="pending",
    )
    # A stock with one in-stock and one consumed aliquot is still active.
    mixed = ledger.entities.add("item", name="mixed-item")
    mixed_stock = ledger.stocks.add(
        "lot",
        entity=mixed["id"],
        values={"supplier": "acme"},
        box="OnShelfBox",
        slots=("B1",),
    )
    ledger.aliquots.add(mixed_stock["id"], status="consumed")

    tag(
        ledger,
        [
            ("entity", active["id"]),
            ("stock", active_stock["id"]),
            ("aliquot", active_stock["aliquots"][0]),
            ("box", shelf_box["id"]),
        ],
        "on-shelf",
    )
    tag(
        ledger,
        [
            ("entity", spent["id"]),
            ("stock", spent_stock["id"]),
            ("aliquot", spent_stock["aliquots"][0]),
            ("box", spare_box["id"]),
        ],
        "used-up",
    )
    tag(
        ledger,
        [
            ("entity", pending["id"]),
            ("stock", pending_stock["id"]),
            ("aliquot", pending_stock["aliquots"][0]),
        ],
        "pending-only",
    )

    expected = {
        ("entity", active["id"]),
        ("stock", active_stock["id"]),
        ("aliquot", active_stock["aliquots"][0]),
        ("box", shelf_box["id"]),
    }
    # Default: every match, available or not.
    assert {
        (row["object"], row["id"]) for row in ledger.find("on-shelf")
    } == expected
    assert {
        (row["object"], row["id"])
        for row in ledger.find("on-shelf", available_only=True)
    } == expected

    # Consumed and pending objects are dropped; the box is kept regardless.
    assert len(ledger.find("used-up")) == 4
    assert [(row["object"], row["id"]) for row in ledger.find(
        "used-up", available_only=True
    )] == [("box", spare_box["id"])]
    assert ledger.find("pending-only", available_only=True) == []

    # Direct refs behave the same, including the box and the mixed stock.
    assert ledger.find(spent_stock["aliquots"][0], available_only=True) == []
    assert ids(ledger.find(mixed_stock["id"], available_only=True)) == [
        mixed_stock["id"]
    ]
    assert ids(ledger.find(mixed["id"], available_only=True)) == [mixed["id"]]
    assert ids(ledger.find("SpareShelf", available_only=True)) == [
        spare_box["id"]
    ]


def test_find_available_only_reads_the_kind_status_set(ledger_factory) -> None:
    """Legacy statuses prove availability is schema-driven, not ``stored``."""
    ledger = ledger_factory(LEGACY, name="find-available-legacy")
    strain = ledger.entities.add("worm_strain", name="N2")
    dead_strain = ledger.entities.add("worm_strain", name="dead")
    ledger.boxes.add("freezer", "FR-1")

    growing = ledger.stocks.add(
        "worm_culture", entity=strain["id"], box="FR-1", status="growing"
    )
    starved = ledger.stocks.add(
        "worm_culture", entity=strain["id"], box="FR-1", status="starved"
    )
    contaminated = ledger.stocks.add(
        "worm_culture", entity=dead_strain["id"], status="contaminated"
    )

    # ``growing`` and ``starved`` count as in stock though neither is ``stored``.
    for stock in (growing, starved):
        assert ids(
            ledger.find(stock["aliquots"][0], available_only=True)
        ) == [stock["aliquots"][0]]
        assert ids(ledger.find(stock["id"], available_only=True)) == [
            stock["id"]
        ]
    # ``contaminated`` is a valid status but not in stock.
    for stock in (contaminated,):
        assert ledger.find(stock["aliquots"][0], available_only=True) == []
        assert ledger.find(stock["id"], available_only=True) == []
    # An entity stays when any of its aliquots is in stock.
    assert ids(ledger.find(strain["id"], available_only=True)) == [strain["id"]]
    assert ledger.find(dead_strain["id"], available_only=True) == []
    # Default still shows every match.
    assert ids(ledger.find(strain["id"])) == [strain["id"]]
    assert ids(ledger.find(dead_strain["id"])) == [dead_strain["id"]]


# ---------------------------------------------------------------------------
# available_only with rewrites
# ---------------------------------------------------------------------------


SPENT_TO_ACTIVE = {
    "name": "spent-to-active",
    "pattern": r"^spent-(?P<rest>.+)$",
    "replacement": r"avail-\g<rest>",
}
DEMO_PREFIX = {
    "name": "prefix",
    "pattern": r"^demo-(?P<rest>.+)$",
    "replacement": r"\g<rest>",
}


@pytest.fixture
def available_rewrite_ledger(ledger_factory, dolt_env) -> Ledger:
    ledger = ledger_factory(BASE, name="find-available-rewrites")
    active = ledger.entities.add("item", name="avail-item")
    spent = ledger.entities.add("item", name="spent-item")
    ledger.boxes.add("grid96", "RewriteBox")
    ledger.stocks.add(
        "lot",
        entity=active["id"],
        values={"supplier": "acme"},
        box="RewriteBox",
        slots=("A1",),
    )
    ledger.stocks.add(
        "lot",
        entity=spent["id"],
        values={"supplier": "acme"},
        status="consumed",
    )

    path = ledger.path / "ledger.yaml"
    payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    payload["find"] = {"rewrites": [SPENT_TO_ACTIVE, DEMO_PREFIX]}
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    reopened = open_ledger(ledger.path, env=dolt_env)
    yield reopened
    reopened.close()


def test_available_only_applies_to_the_rewrite_fallback(
    available_rewrite_ledger: Ledger,
) -> None:
    ledger = available_rewrite_ledger

    # Zero literal hits: the rewrite runs and its active hit is kept.
    hits = ledger.find("demo-avail-item", available_only=True)
    assert [(row["object"], row["match"]) for row in hits] == [
        ("entity", "name via prefix")
    ]

    # The literal query hits only an out-of-stock entity, so the filter empties
    # the literal pass and the zero-hit fallback rewrites to the active item.
    assert [row["object"] for row in ledger.find("spent-item")] == ["entity"]
    hits = ledger.find("spent-item", available_only=True)
    assert [(row["object"], row["match"]) for row in hits] == [
        ("entity", "name via spent-to-active")
    ]
    assert hits[0]["rewrite"] == {
        "rule": "spent-to-active",
        "query": "avail-item",
    }

    # With --with-rewrite the same filtering keeps the literal group empty.
    combined = ledger.find("spent-item", with_rewrite=True, available_only=True)
    assert [(row["object"], row["match"]) for row in combined] == [
        ("entity", "name via spent-to-active")
    ]

    # A zero-hit rewrite whose own hit is filtered out stays zero.
    assert ledger.find("demo-spent-item", available_only=True) == []
    default = ledger.find("demo-spent-item")
    assert [(row["object"], row["match"]) for row in default] == [
        ("entity", "name via prefix")
    ]


def test_cli_available_only_rewrite_fallback_and_usage(
    available_rewrite_ledger: Ledger, cli_env: None
) -> None:
    ledger = available_rewrite_ledger

    hit = run_cli(ledger, "spent-item", "--available-only", "--json")
    assert hit.exit_code == 0, hit.output
    payload = json.loads(hit.stdout)
    assert [row["object"] for row in payload] == ["entity"]
    assert payload[0]["match"] == "name via spent-to-active"

    combined = run_cli(
        ledger, "spent-item", "--available-only", "--with-rewrite", "--json"
    )
    assert combined.exit_code == 0, combined.output
    payload = json.loads(combined.stdout)
    assert [row["object"] for row in payload] == ["entity"]
    assert payload[0]["match"] == "name via spent-to-active"

    miss = run_cli(ledger, "demo-spent-item", "--available-only")
    assert miss.exit_code == 1
    assert isinstance(miss.exception, LedgerError)
    assert "no match" in str(miss.exception)

    empty = run_cli(ledger, "--available-only")
    assert isinstance(empty.exception, UsageError)
    assert empty.exception.exit_code == 2


# ---------------------------------------------------------------------------
# available_only with regex and filters
# ---------------------------------------------------------------------------


@pytest.fixture
def available_where_ledger(ledger_factory) -> Ledger:
    ledger = ledger_factory(BASE, name="find-available-where")
    active = ledger.entities.add("item", name="probe-active")
    spent = ledger.entities.add("item", name="probe-spent")
    pending = ledger.entities.add("item", name="probe-pending")
    ledger.boxes.add("grid96", "probebox")

    active_stock = ledger.stocks.add(
        "lot",
        entity=active["id"],
        values={"supplier": "acme"},
        box="probebox",
        slots=("A1",),
    )
    spent_stock = ledger.stocks.add(
        "lot",
        entity=spent["id"],
        values={"supplier": "acme"},
        status="consumed",
    )
    pending_stock = ledger.stocks.add(
        "lot",
        entity=pending["id"],
        values={"supplier": "acme"},
        status="pending",
    )
    return ledger


def test_available_only_with_regex_and_filters(available_where_ledger) -> None:
    ledger = available_where_ledger
    entity_ids = {
        row["id"]
        for row in ledger.find(r"^probe-", regex=True)
        if row["object"] == "entity"
    }
    active_id = next(
        row["id"] for row in ledger.find("probe-active") if row["object"] == "entity"
    )
    active_aliquot = next(
        row["id"]
        for row in ledger.find(where=["status=stored"])
        if row["object"] == "aliquot"
    )
    spent_aliquot = next(
        row["id"]
        for row in ledger.find(where=["status=consumed"])
        if row["object"] == "aliquot"
    )

    # -E/--regex: all three entity names match, only the active one survives.
    assert len(entity_ids) == 3
    assert ids(ledger.find(r"^probe-", regex=True, available_only=True)) == [
        active_id
    ]

    # --where with a QUERY: the where matches, availability still says no.
    assert ids(
        ledger.find(
            active_aliquot,
            where=["status=stored"],
            available_only=True,
        )
    ) == [active_aliquot]
    assert ledger.find(
        spent_aliquot, where=["status=consumed"], available_only=True
    ) == []
    assert ids(ledger.find(spent_aliquot, where=["status=consumed"])) == [
        spent_aliquot
    ]

    # --where without a QUERY (filter-only): same predicate.
    assert ids(ledger.find(where=["status=stored"], available_only=True)) == [
        active_aliquot
    ]
    assert ledger.find(where=["status=consumed"], available_only=True) == []

    # --where-any: the group keeps the consumed aliquot, availability drops it.
    assert ids(
        ledger.find(
            where_any=["status=stored", "status=consumed"],
            available_only=True,
        )
    ) == [active_aliquot]
    assert (
        ledger.find(
            where_any=["status=consumed", "status=pending"],
            available_only=True,
        )
        == []
    )

    # Filter-only across types: inactive entities are dropped, the empty box
    # (a container) is always kept.
    listing = ledger.find(where=["name~probe"], available_only=True)
    assert {row["object"] for row in listing} == {"entity", "box"}
    assert ids([row for row in listing if row["object"] == "entity"]) == [
        active_id
    ]


def test_cli_available_only_with_regex_and_filters(
    available_where_ledger, cli_env: None
) -> None:
    ledger = available_where_ledger
    active_id = next(
        row["id"] for row in ledger.find("probe-active") if row["object"] == "entity"
    )
    active_aliquot = next(
        row["id"]
        for row in ledger.find(where=["status=stored"])
        if row["object"] == "aliquot"
    )

    regex = run_cli(
        ledger, "-E", "^probe-", "--available-only", "--json"
    )
    assert regex.exit_code == 0, regex.output
    assert ids(json.loads(regex.stdout)) == [active_id]

    stored = run_cli(
        ledger, "--available-only", "--where", "status=stored", "--json"
    )
    assert stored.exit_code == 0, stored.output
    assert ids(json.loads(stored.stdout)) == [active_aliquot]

    consumed = run_cli(
        ledger, "--available-only", "--where", "status=consumed", "--json"
    )
    assert consumed.exit_code == 1
    assert isinstance(consumed.exception, LedgerError)
    assert "no objects match" in str(consumed.exception)

    any_group = run_cli(
        ledger,
        "--available-only",
        "--where-any",
        "status=stored",
        "--where-any",
        "status=consumed",
        "--json",
    )
    assert any_group.exit_code == 0, any_group.output
    assert ids(json.loads(any_group.stdout)) == [active_aliquot]

    query_and_where = run_cli(
        ledger,
        active_aliquot,
        "--available-only",
        "--where",
        "status=stored",
        "--json",
    )
    assert query_and_where.exit_code == 0, query_and_where.output
    assert ids(json.loads(query_and_where.stdout)) == [active_aliquot]

    no_argument = run_cli(ledger, "--available-only")
    assert isinstance(no_argument.exception, UsageError)
    assert no_argument.exception.exit_code == 2
