"""The list scope flags: ``stock list`` shows every stock, ``--available-only`` narrows.

A stock's derived ``status`` is ``empty`` when it has no aliquots, ``depleted``
when every aliquot has left stock (a tube that was never moved into a box is
*not* in stock) and ``active`` while at least one aliquot is still in stock.
The listing prints every status by default; ``--available-only`` keeps only the
``active`` rows, and ``ledger.stocks.ls(available_only=True)`` mirrors it.

The same shape holds for the other two lists: ``tm aliquot list`` prints every
tube by default and ``--available-only`` keeps the tubes whose status counts as
in stock for their kind, combining with ``--status`` as an intersection and
refused together with ``--not-in-stock``; ``tm entity list`` prints every entity
by default and ``--available-only`` keeps the ones with at least one tube in
stock.  The box listing has no availability notion and gains no flag.

``status`` is a derived view column, not a ``--where`` field: the usage error
for ``--where status=active`` is pinned in both scopes.

Everything that opens the ledger is real Dolt and stays in the full lane; only
the help-text test is Dolt-free and carries the ``fast`` marker.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator
from typing import Any

import pytest
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import Ledger, init_ledger
from tetramark.errors import UsageError

from conftest import FACTORY_AUTHOR, PRESETS, isolated_env

#: The three stock kinds the ``full`` preset declares: ``bacterial`` includes
#: ``chain`` (and ``base``), ``lot`` comes from ``base``; ``prep`` is the third.
FULL = PRESETS / "full"

#: Explicit datecode ids keep the table and JSON row order stable run to run.
ACTIVE_LOT = "7701AB01"
EMPTY_LOT = "7701AB02"
DEPLETED_LOT = "7701AB03"
ACTIVE_BACTERIAL = "7701AC01"
EMPTY_BACTERIAL = "7701AC02"
DEPLETED_BACTERIAL = "7701AC03"
DEPLETED_PREP = "7701AD01"
EMPTY_PREP = "7701AD02"

#: Kinds are visited in sorted order (bacterial, lot, prep) and each kind's
#: rows keep the query's ``ORDER BY id``.
ALL_IDS = [
    ACTIVE_BACTERIAL,
    EMPTY_BACTERIAL,
    DEPLETED_BACTERIAL,
    ACTIVE_LOT,
    EMPTY_LOT,
    DEPLETED_LOT,
    DEPLETED_PREP,
    EMPTY_PREP,
]
#: ``--available-only`` keeps the ``active`` rows of that same order.
AVAILABLE_IDS = [ACTIVE_BACTERIAL, ACTIVE_LOT]
LOT_IDS = [ACTIVE_LOT, EMPTY_LOT, DEPLETED_LOT]
BACTERIAL_IDS = [ACTIVE_BACTERIAL, EMPTY_BACTERIAL, DEPLETED_BACTERIAL]
PREP_IDS = [DEPLETED_PREP, EMPTY_PREP]

#: Every tube of the fixture, in listing order (stock id, then seq): the two
#: placed tubes are ``stored`` and the four unplaced ones are ``pending``.
ALIQUOT_IDS = [
    f"{ACTIVE_LOT}.1",
    f"{ACTIVE_LOT}.2",
    f"{DEPLETED_LOT}.1",
    f"{ACTIVE_BACTERIAL}.1",
    f"{DEPLETED_BACTERIAL}.1",
    f"{DEPLETED_PREP}.1",
]
STORED_TUBES = [f"{ACTIVE_LOT}.1", f"{ACTIVE_BACTERIAL}.1"]
PENDING_TUBES = [
    f"{ACTIVE_LOT}.2",
    f"{DEPLETED_LOT}.1",
    f"{DEPLETED_BACTERIAL}.1",
    f"{DEPLETED_PREP}.1",
]

STOCK_COLUMNS = [
    "id",
    "kind",
    "entity_id",
    "entity_name",
    "aliquots_in_stock",
    "status",
    "notes",
]


# ---------------------------------------------------------------------------
# The one fixture: active, empty and depleted stocks across two kinds
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def scope_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """The isolated Dolt environment the module's ledger and CLI share."""
    root = tmp_path_factory.mktemp("stock-scope-env")
    return {
        **isolated_env(root / "dolt-root", root / "home"),
        # Module fixtures are set up before the per-test backend fixture runs;
        # pin the backend so the ledger and the CLI always agree on it.
        "TETRAMARK_DRIVER": "server",
    }


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, scope_env: dict[str, str]) -> None:
    """Run the CLI in the same isolated Dolt environment as the ledger."""
    for key, value in scope_env.items():
        monkeypatch.setenv(key, value)


@pytest.fixture(scope="module")
def scope_ledger(
    tmp_path_factory: pytest.TempPathFactory,
    dolt_binary: str,
    scope_env: dict[str, str],
) -> Iterator[dict[str, Any]]:
    """One ledger with every status in ``lot`` and ``bacterial``.

    Built once per worker and only read afterwards, like the other read-only
    modules in the suite.  ``prep`` has only empty/depleted stocks, which
    makes it the natural "no available rows" listing.  The returned mapping
    carries the entity ids the ``--where`` core-column test needs.
    """
    del dolt_binary  # the fixture only skips the module when dolt is missing
    root = tmp_path_factory.mktemp("stock-scope")
    ledger = init_ledger(
        root / "ledger",
        "stock-scope",
        [FULL],
        id_prefix="77",
        author=FACTORY_AUTHOR,
        env=scope_env,
    )
    rows = build_rows(ledger)
    try:
        yield rows
    finally:
        ledger.close()


def build_rows(ledger: Ledger) -> dict[str, Any]:
    """The fixture rows: every status in two kinds, and a kind without any."""
    item = ledger.entities.add("item", name="alpha", values={"category": "lab"})
    thing = ledger.entities.add("everything", name="thing")
    ledger.boxes.add("grid96", "G-1")
    ledger.boxes.add("rack", "R-1")

    # lot: active (one of two tubes moved into G-1 A1), empty, depleted.
    lot_active = ledger.stocks.add(
        "lot",
        id=ACTIVE_LOT,
        entity=item["id"],
        values={"supplier": "acme"},
        aliquots=2,
    )
    ledger.aliquots.move(
        lot_active["aliquots"][0], box="G-1", slot="A1", message="moved"
    )
    ledger.stocks.add(
        "lot",
        id=EMPTY_LOT,
        entity=item["id"],
        values={"supplier": "solo"},
        aliquots=0,
    )
    ledger.stocks.add(
        "lot",
        id=DEPLETED_LOT,
        entity=item["id"],
        values={"supplier": "acme"},
        aliquots=1,
    )

    # bacterial: active, empty, depleted.
    bacterial_active = ledger.stocks.add(
        "bacterial",
        id=ACTIVE_BACTERIAL,
        entity=item["id"],
        values={"strain": "DH5a"},
        aliquots=1,
    )
    ledger.aliquots.move(
        bacterial_active["aliquots"][0], box="G-1", slot="B1", message="moved"
    )
    ledger.stocks.add(
        "bacterial",
        id=EMPTY_BACTERIAL,
        entity=item["id"],
        values={"strain": "BL21"},
        aliquots=0,
    )
    ledger.stocks.add(
        "bacterial",
        id=DEPLETED_BACTERIAL,
        entity=item["id"],
        values={"strain": "TOP10"},
        aliquots=1,
    )

    # prep: no active stock at all.
    ledger.stocks.add("prep", id=DEPLETED_PREP, entity=thing["id"], aliquots=1)
    ledger.stocks.add("prep", id=EMPTY_PREP, entity=thing["id"], aliquots=0)

    return {"ledger": ledger, "item": item["id"], "thing": thing["id"]}


def invoke(ledger, *args: str):
    """Run the CLI against one ledger."""
    return CliRunner().invoke(app, ["--ledger", str(ledger.path), *args])


def run_json(ledger, *args: str) -> list[dict]:
    """Run a list command with ``--json`` and return the payload."""
    result = invoke(ledger, *args, "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def ids(rows: list[dict]) -> list[str]:
    """The ids of the listed rows, in listing order."""
    return [str(row["id"]) for row in rows]


def table_ids(output: str) -> list[str]:
    """The first cell (the id) of every data line of a default table."""
    lines = output.splitlines()
    assert lines, "the table printed nothing"
    assert lines[0].split()[0] == "id", output
    return [line.split()[0] for line in lines[1:]]


def run_csv(ledger, *args: str) -> list[dict[str, str]]:
    """Run a list command with the global ``--format csv`` and parse it."""
    result = invoke(ledger, "--format", "csv", *args)
    assert result.exit_code == 0, result.output
    return list(csv.DictReader(io.StringIO(result.output)))


# ---------------------------------------------------------------------------
# Default scope: every stock, table, JSON and CSV alike
# ---------------------------------------------------------------------------


def test_default_scope_table_json_and_csv_show_every_stock(
    cli_env: None, scope_ledger
) -> None:
    ledger = scope_ledger["ledger"]

    table = invoke(ledger, "stock", "list")
    assert table.exit_code == 0, table.output
    assert table_ids(table.output) == ALL_IDS
    assert table.output.splitlines()[0].split() == STOCK_COLUMNS

    default_rows = run_json(ledger, "stock", "list")
    assert ids(default_rows) == ALL_IDS
    assert {row["status"] for row in default_rows} == {
        "active",
        "empty",
        "depleted",
    }
    total = ledger.driver.query("SELECT COUNT(*) AS n FROM `stock`")[0]["n"]
    assert int(total) == len(default_rows) == len(ALL_IDS) == 8

    csv_rows = run_csv(ledger, "stock", "list")
    assert ids(csv_rows) == ALL_IDS
    assert {row["status"] for row in csv_rows} == {"active", "empty", "depleted"}
    assert list(csv_rows[0]) == STOCK_COLUMNS

    # Each row carries the status its aliquots derive.
    status = {row["id"]: row["status"] for row in default_rows}
    assert status == {
        ACTIVE_BACTERIAL: "active",
        EMPTY_BACTERIAL: "empty",
        DEPLETED_BACTERIAL: "depleted",
        ACTIVE_LOT: "active",
        EMPTY_LOT: "empty",
        DEPLETED_LOT: "depleted",
        DEPLETED_PREP: "depleted",
        EMPTY_PREP: "empty",
    }
    in_stock = {row["id"]: row["aliquots_in_stock"] for row in default_rows}
    assert in_stock[ACTIVE_BACTERIAL] == 1
    assert in_stock[ACTIVE_LOT] == 1
    assert all(
        in_stock[stock_id] == 0
        for stock_id in (
            EMPTY_BACTERIAL,
            DEPLETED_BACTERIAL,
            EMPTY_LOT,
            DEPLETED_LOT,
            DEPLETED_PREP,
            EMPTY_PREP,
        )
    )


# ---------------------------------------------------------------------------
# --available-only: the active rows
# ---------------------------------------------------------------------------


def test_available_only_keeps_the_active_stocks(
    cli_env: None, scope_ledger
) -> None:
    ledger = scope_ledger["ledger"]

    table = invoke(ledger, "stock", "list", "--available-only")
    assert table.exit_code == 0, table.output
    assert table_ids(table.output) == AVAILABLE_IDS

    rows = run_json(ledger, "stock", "list", "--available-only")
    assert ids(rows) == AVAILABLE_IDS
    assert {row["status"] for row in rows} == {"active"}
    assert all(row["aliquots_in_stock"] > 0 for row in rows)

    csv_rows = run_csv(ledger, "stock", "list", "--available-only")
    assert ids(csv_rows) == AVAILABLE_IDS
    assert {row["status"] for row in csv_rows} == {"active"}

    # The Python facade mirrors the flag.
    assert [row["id"] for row in ledger.stocks.ls(available_only=True)] == (
        AVAILABLE_IDS
    )
    assert [row["id"] for row in ledger.stocks.ls()] == ALL_IDS


# ---------------------------------------------------------------------------
# --all is gone: the CLI rejects it outright
# ---------------------------------------------------------------------------


def test_all_option_is_rejected_on_the_list_commands(
    cli_env: None, scope_ledger
) -> None:
    ledger = scope_ledger["ledger"]

    for args in (
        ("stock", "list"),
        ("aliquot", "list"),
    ):
        rejected = invoke(ledger, *args, "--all")
        assert rejected.exit_code == 2, rejected.output
        assert "--all" in rejected.output

    # The box listing has no availability notion: it still lists, and gains
    # no flag in either spelling.
    for args in (
        ("box", "list"),
        ("entity", "list"),
    ):
        listed = invoke(ledger, *args)
        assert listed.exit_code == 0, listed.output
    for args in (
        ("box", "list", "--available-only"),
        ("box", "list", "--all"),
        ("entity", "list", "--all"),
    ):
        rejected = invoke(ledger, *args)
        assert rejected.exit_code == 2, rejected.output


# ---------------------------------------------------------------------------
# The KIND positional argument, with the default and --available-only
# ---------------------------------------------------------------------------


def test_kind_argument_with_default_and_available_only(
    cli_env: None, scope_ledger
) -> None:
    ledger = scope_ledger["ledger"]

    lot_table = invoke(ledger, "stock", "list", "lot")
    assert lot_table.exit_code == 0, lot_table.output
    assert table_ids(lot_table.output) == LOT_IDS

    lot_available = invoke(ledger, "stock", "list", "lot", "--available-only")
    assert lot_available.exit_code == 0, lot_available.output
    assert table_ids(lot_available.output) == [ACTIVE_LOT]

    assert ids(run_json(ledger, "stock", "list", "bacterial")) == BACTERIAL_IDS
    assert ids(
        run_json(ledger, "stock", "list", "bacterial", "--available-only")
    ) == [ACTIVE_BACTERIAL]


# ---------------------------------------------------------------------------
# --available-only combined with --where, --json and the global --format csv
# ---------------------------------------------------------------------------


def test_available_only_combined_with_where_json_and_csv(
    cli_env: None, scope_ledger
) -> None:
    ledger = scope_ledger["ledger"]

    # A kind field: only ``lot`` declares ``supplier``; both acme lots print by
    # default, and only the active one with --available-only.
    assert ids(
        run_json(ledger, "stock", "list", "--where", "supplier=acme")
    ) == [ACTIVE_LOT, DEPLETED_LOT]
    assert ids(
        run_json(
            ledger, "stock", "list", "--available-only", "--where", "supplier=acme"
        )
    ) == [ACTIVE_LOT]

    # A core column: every row that belongs to the item entity, then active.
    entity_filter = f"entity_id={scope_ledger['item']}"
    assert ids(run_json(ledger, "stock", "list", "--where", entity_filter)) == [
        ACTIVE_BACTERIAL,
        EMPTY_BACTERIAL,
        DEPLETED_BACTERIAL,
        ACTIVE_LOT,
        EMPTY_LOT,
        DEPLETED_LOT,
    ]
    assert ids(
        run_json(
            ledger, "stock", "list", "--available-only", "--where", entity_filter
        )
    ) == AVAILABLE_IDS

    # The global --format csv honours the scope and --where like the table does.
    assert ids(run_csv(ledger, "stock", "list", "--available-only")) == (
        AVAILABLE_IDS
    )
    assert ids(
        run_csv(
            ledger, "stock", "list", "--available-only", "--where", "supplier=acme"
        )
    ) == [ACTIVE_LOT]
    assert ids(
        run_csv(
            ledger, "stock", "list", "--available-only", "--where", "strain=DH5a"
        )
    ) == [ACTIVE_BACTERIAL]
    assert run_csv(
        ledger, "stock", "list", "--available-only", "--where", "supplier=solo"
    ) == []


# ---------------------------------------------------------------------------
# status is not a --where field, in either scope
# ---------------------------------------------------------------------------


def test_where_status_is_still_an_unknown_field(cli_env: None, scope_ledger) -> None:
    ledger = scope_ledger["ledger"]

    for args in (
        ("stock", "list", "--where", "status=active"),
        ("stock", "list", "--available-only", "--where", "status=active"),
    ):
        result = invoke(ledger, *args)
        # The CLI translates a UsageError to exit 2 (the same convention as
        # tests/test_where_empty.py: CliRunner surfaces the exception).
        assert isinstance(result.exception, UsageError)
        assert result.exception.exit_code == 2
        message = str(result.exception)
        assert "unknown field" in message
        assert "status" in message

    # The Python facade reports the same usage error before any row is read,
    # in both scopes.
    for available_only in (False, True):
        with pytest.raises(UsageError, match="unknown field.*status"):
            ledger.stocks.ls(
                where=["status=active"], available_only=available_only
            )


# ---------------------------------------------------------------------------
# An empty available set is the existing empty output, not an error
# ---------------------------------------------------------------------------


def test_empty_available_set_exits_zero_with_the_existing_empty_output(
    cli_env: None, scope_ledger
) -> None:
    ledger = scope_ledger["ledger"]

    # ``prep`` has stocks, but none is active: --available-only is empty.
    table = invoke(ledger, "stock", "list", "prep", "--available-only")
    assert table.exit_code == 0, table.output
    assert table.output.strip() == "(none)"

    csv_rows = run_csv(ledger, "stock", "list", "prep", "--available-only")
    assert csv_rows == []
    csv_text = invoke(
        ledger, "--format", "csv", "stock", "list", "prep", "--available-only"
    )
    assert csv_text.exit_code == 0, csv_text.output
    assert csv_text.output.splitlines() == [",".join(STOCK_COLUMNS)]

    json_rows = run_json(ledger, "stock", "list", "prep", "--available-only")
    assert json_rows == []
    empty_json = invoke(
        ledger, "stock", "list", "prep", "--available-only", "--json"
    )
    assert empty_json.output.strip() == "[]"

    # The rows exist: the default listing prints the depleted and empty prep
    # stocks, and the facade agrees.
    assert ids(run_json(ledger, "stock", "list", "prep")) == PREP_IDS
    assert ledger.stocks.ls("prep", available_only=True) == []


# ---------------------------------------------------------------------------
# The Python facade mirrors both scopes
# ---------------------------------------------------------------------------


def test_python_facade_matches_the_cli_scopes(cli_env: None, scope_ledger) -> None:
    ledger = scope_ledger["ledger"]

    default_ids = ids(run_json(ledger, "stock", "list"))
    available_ids = ids(run_json(ledger, "stock", "list", "--available-only"))

    assert [row["id"] for row in ledger.stocks.ls()] == default_ids
    assert [row["id"] for row in ledger.stocks.ls(available_only=True)] == (
        available_ids
    )
    assert default_ids == ALL_IDS
    assert available_ids == AVAILABLE_IDS

    # The kind positional forwards the same scope switch.
    assert [row["id"] for row in ledger.stocks.ls("lot")] == LOT_IDS
    assert [
        row["id"] for row in ledger.stocks.ls("lot", available_only=True)
    ] == [ACTIVE_LOT]


# ---------------------------------------------------------------------------
# entity list: every entity by default, --available-only the stocked ones
# ---------------------------------------------------------------------------


def test_entity_list_available_only_keeps_entities_with_tubes_in_stock(
    cli_env: None, scope_ledger
) -> None:
    ledger = scope_ledger["ledger"]

    # Both entities print by default, including the one whose only stocks are
    # empty or depleted.
    entity_rows = run_json(ledger, "entity", "list")
    assert {row["id"] for row in entity_rows} == {
        scope_ledger["item"],
        scope_ledger["thing"],
    }

    available = run_json(ledger, "entity", "list", "--available-only")
    assert [row["id"] for row in available] == [scope_ledger["item"]]
    assert available[0]["aliquots_in_stock"] == 2
    assert available[0]["stocks_available"] == 2

    assert [
        row["id"]
        for row in ledger.entities.ls(available_only=True)
    ] == [scope_ledger["item"]]
    # The kind positional forwards the flag too.
    assert ledger.entities.ls("everything", available_only=True) == []
    assert [
        row["id"] for row in ledger.entities.ls("item", available_only=True)
    ] == [scope_ledger["item"]]


# ---------------------------------------------------------------------------
# aliquot list: every tube by default, --available-only the in-stock ones
# ---------------------------------------------------------------------------


def test_aliquot_list_scope_default_available_only_and_status_intersection(
    cli_env: None, scope_ledger
) -> None:
    ledger = scope_ledger["ledger"]

    # Every tube by default, stored or not.
    assert ids(run_json(ledger, "aliquot", "list")) == ALIQUOT_IDS
    assert {row["id"] for row in run_json(ledger, "aliquot", "list")} == set(
        ALIQUOT_IDS
    )

    # --available-only keeps the tubes whose status is in their kind's set.
    available = run_json(ledger, "aliquot", "list", "--available-only")
    assert ids(available) == STORED_TUBES
    assert all(row["in_stock"] is True for row in available)

    assert ids(
        run_json(ledger, "aliquot", "list", "--not-in-stock")
    ) == PENDING_TUBES

    # --status narrows the same listing; with --available-only it is the
    # intersection, so a status outside the kind's in-stock set is empty.
    assert ids(
        run_json(ledger, "aliquot", "list", "--status", "stored")
    ) == STORED_TUBES
    assert ids(
        run_json(
            ledger, "aliquot", "list", "--available-only", "--status", "stored"
        )
    ) == STORED_TUBES
    assert (
        run_json(
            ledger, "aliquot", "list", "--available-only", "--status", "pending"
        )
        == []
    )
    assert (
        run_json(ledger, "aliquot", "list", "--available-only", "--status", "consumed")
        == []
    )
    assert ids(
        run_json(ledger, "aliquot", "list", "--status", "pending")
    ) == PENDING_TUBES

    # The two scopes are complements and cannot be combined.
    both = invoke(
        ledger, "aliquot", "list", "--available-only", "--not-in-stock"
    )
    assert isinstance(both.exception, UsageError)
    assert both.exception.exit_code == 2
    assert "--available-only and --not-in-stock" in str(both.exception)
    with pytest.raises(UsageError, match="--available-only and --not-in-stock"):
        ledger.aliquots.ls(available_only=True, in_stock=False)

    # The Python facade mirrors the flags.
    assert [row["id"] for row in ledger.aliquots.ls()] == ALIQUOT_IDS
    assert [row["id"] for row in ledger.aliquots.ls(available_only=True)] == (
        STORED_TUBES
    )
    assert [
        row["id"]
        for row in ledger.aliquots.ls(available_only=True, status=("pending",))
    ] == []


# ---------------------------------------------------------------------------
# Dolt-free: the CLI help documents the new default and the flags
# ---------------------------------------------------------------------------


@pytest.mark.fast
def test_list_help_documents_every_default_and_available_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A wide console keeps rich from eliding the help text mid-sentence.
    monkeypatch.setenv("COLUMNS", "200")

    stock_help = CliRunner().invoke(app, ["stock", "list", "--help"])
    assert stock_help.exit_code == 0, stock_help.output
    text = " ".join(stock_help.output.split())
    assert "--available-only" in text
    assert "--all" not in text
    assert "every stock by default" in text
    assert "Only active stocks (at least one aliquot in stock)." in text

    aliquot_help = CliRunner().invoke(app, ["aliquot", "list", "--help"])
    assert aliquot_help.exit_code == 0, aliquot_help.output
    text = " ".join(aliquot_help.output.split())
    assert "--available-only" in text
    assert "--all" not in text
    assert "every status by default" in text
    assert "--not-in-stock" in text

    entity_help = CliRunner().invoke(app, ["entity", "list", "--help"])
    assert entity_help.exit_code == 0, entity_help.output
    text = " ".join(entity_help.output.split())
    assert "--available-only" in text
    assert "--all" not in text
    assert "Only entities with at least one aliquot in stock." in text

    # The box listing gains no such option.
    box_help = CliRunner().invoke(app, ["box", "list", "--help"])
    assert box_help.exit_code == 0, box_help.output
    assert "--available-only" not in box_help.output
