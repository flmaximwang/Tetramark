"""``tm find`` literal and ``-E`` queries, aliquot event messages, and filters.

The search features sit on top of the literal search and share the filter
module (Tetramark-6ms.1):

* the literal search and ``-E``/``--regex`` match ids, aliases, names, kind
  ``string``/``text`` fields and aliquot event messages, case-insensitively,
  with the tiers id > alias > name > field (``-E`` has one score per tier, the
  literal search splits name and field into exact/prefix/contains);
* ``--where``/``-w`` applies the listing filters to every hit; with no query it
  lists every matching object (``match == "filter"``).  Entity/stock/box kinds
  and aliquots take part, and each type must have every filtered field: a kind
  that lacks one contributes nothing, and so does an aliquot, whose own core
  columns (id, status, box_id, slot, quantity, created_at, stock_notes, ...)
  are the fields it can express.

Everything runs against the real ``dolt`` binary, like the rest of the suite.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from support.read_asserts import assert_single_read_process
from tetramark.cli.app import app
from tetramark.driver.embedded import EmbeddedDriver
from tetramark.errors import LedgerError, UsageError
from tetramark.ops import find as find_module
from tetramark.ops.find import find, search

from conftest import PRESETS
from support.read_asserts import assert_single_read_process

FULL = [str(PRESETS / "full")]


@pytest.fixture
def regex_ledger(ledger_factory):
    """A full-preset ledger whose datecode stock ids start with ``pUC``."""
    return ledger_factory(FULL, name="find-regex", id_prefix="pUC")


@pytest.fixture
def where_ledger(ledger_factory):
    """A full-preset ledger with every entity/stock/box kind available."""
    return ledger_factory(FULL, name="find-where")


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, dolt_env: dict[str, str]) -> None:
    """Run the CLI with the same isolated Dolt/Git environment as the ledger."""
    for key, value in dolt_env.items():
        monkeypatch.setenv(key, value)


def run_cli(ledger, *args: str):
    return CliRunner().invoke(app, ["--ledger", str(ledger.path), *args])


# ---------------------------------------------------------------------------
# -E/--regex
# ---------------------------------------------------------------------------


def test_regex_search_ranks_id_alias_name_field(regex_ledger) -> None:
    ledger = regex_ledger
    host = ledger.entities.add("item", name="host")
    # ``aliquots=0`` keeps the stock id the only id-tier hit.
    stock = ledger.stocks.add(
        "lot", entity=host["id"], values={"supplier": "acme"}, aliquots=0
    )
    by_alias = ledger.entities.add("item", name="alias-holder")
    ledger.aliases.add("entity", by_alias["id"], "pUC18")
    by_name = ledger.entities.add("plasmid", name="pUC57")
    by_field = ledger.entities.add(
        "item", name="field-holder", values={"description": "pUC9 vector"}
    )

    hits = ledger.find(r"^pUC\d+", regex=True)

    assert [row["match"] for row in hits] == ["id", "alias", "name", "field"]
    assert [row["id"] for row in hits] == [
        stock["id"],
        by_alias["id"],
        by_name["id"],
        by_field["id"],
    ]
    assert [row["score"] for row in hits] == [1000, 900, 800, 500]
    assert [row["rank"] for row in hits] == [1, 2, 3, 4]

    # The regex is case-insensitive: the same lowercase pattern matches the
    # mixed-case ids, aliases and names above.
    assert [row["id"] for row in ledger.find(r"^puc\d+", regex=True)] == [
        row["id"] for row in hits
    ]


def test_regex_search_covers_aliquot_ids(regex_ledger) -> None:
    ledger = regex_ledger
    host = ledger.entities.add("item", name="host")
    stock = ledger.stocks.add("lot", entity=host["id"], values={"supplier": "acme"})
    aliquot = stock["aliquots"][0]

    hits = ledger.find(r"\.1$", regex=True)

    assert [row["id"] for row in hits] == [aliquot]
    assert hits[0]["match"] == "id"
    assert hits[0]["object"] == "aliquot"


def test_regex_search_covers_aliases_of_every_object_type(regex_ledger) -> None:
    ledger = regex_ledger
    item = ledger.entities.add("item", name="host")
    stock = ledger.stocks.add("lot", entity=item["id"], values={"supplier": "acme"})
    box = ledger.boxes.add("shelf", "SHELF")
    objects = [
        ("entity", item["id"]),
        ("stock", stock["id"]),
        ("aliquot", stock["aliquots"][0]),
        ("box", box["id"]),
    ]
    for index, (object_type, object_id) in enumerate(objects):
        ledger.aliases.add(object_type, object_id, f"tagged-{index}")

    hits = ledger.find(r"^TAGGED-\d$", regex=True)

    # One alias tier, then the usual object-type order for the tie.
    assert [row["match"] for row in hits] == ["alias"] * 4
    assert [row["object"] for row in hits] == ["entity", "stock", "aliquot", "box"]
    assert [row["id"] for row in hits] == [object_id for _, object_id in objects]


def test_an_invalid_regex_is_a_usage_error_without_a_fallback(regex_ledger) -> None:
    ledger = regex_ledger
    ledger.entities.add("item", name="pUC19")

    with pytest.raises(UsageError) as error:
        ledger.find("pUC(", regex=True)

    message = str(error.value)
    assert message.startswith("invalid regex 'pUC('")
    assert "not a valid regular expression" in message

    # The same text without -E is still the literal search and matches nothing.
    assert ledger.find("pUC(") == []


def test_the_literal_search_is_unchanged(regex_ledger) -> None:
    ledger = regex_ledger
    underscore = ledger.entities.add("item", name="under_score")
    ledger.entities.add("item", name="underXscore")

    # ``_`` is a literal character, not a regex wildcard, and the search is
    # still case-insensitive.
    assert [row["id"] for row in ledger.find("under_")] == [underscore["id"]]
    assert [row["id"] for row in ledger.find("UNDER_SCORE")] == [underscore["id"]]


# ---------------------------------------------------------------------------
# Aliquot event messages
# ---------------------------------------------------------------------------


def seed_message_tubes(ledger) -> dict[str, str]:
    """Three tubes of one stock that pin the event-message rules.

    ``talkative`` carries two matching event messages (a ``move`` and a
    ``use``), so a matched tube is deduplicated; ``unrelated`` has an edit
    message the tests search for on its own; ``silent`` keeps only its
    ``create`` event, whose ``message`` is NULL.  The stock's note is
    ``fragile cold stock`` so a ``stock_notes`` filter has a value.
    """
    host = ledger.entities.add("item", name="host")
    box = ledger.boxes.add("grid96", "GRID")
    stock = ledger.stocks.add(
        "lot",
        entity=host["id"],
        aliquots=3,
        quantity=50,
        unit="ul",
        values={"notes": "fragile cold stock"},
    )
    talkative, unrelated, silent = stock["aliquots"]
    ledger.aliquots.move(
        talkative, box="GRID", slot="A1", message="cold shelf prep"
    )
    ledger.aliquots.use(talkative, "10", "ul", message="cold shelf top-up")
    ledger.aliquots.edit(unrelated, values=["quantity=5"], message="bench recount")
    return {
        "entity": host["id"],
        "box": box["id"],
        "stock": stock["id"],
        "talkative": talkative,
        "unrelated": unrelated,
        "silent": silent,
    }


def test_the_literal_search_covers_aliquot_event_messages(where_ledger) -> None:
    """An event message is one more field: substring, case-insensitive."""
    ledger = where_ledger
    rows = seed_message_tubes(ledger)

    hits = ledger.find("cold shelf")

    # Two matching events on the one tube are still one hit.
    assert [row["object"] for row in hits] == ["aliquot"]
    assert [row["id"] for row in hits] == [rows["talkative"]]
    assert [row["match"] for row in hits] == ["field"]
    assert [row["score"] for row in hits] == [400]

    # Case is folded, and an exact message is the field's exact tier.
    assert [row["id"] for row in ledger.find("COLD SHELF")] == [rows["talkative"]]
    exact = ledger.find("cold shelf top-up")
    assert [row["id"] for row in exact] == [rows["talkative"]]
    assert [row["score"] for row in exact] == [500]

    # The scan reads ``message``, not the event name: the silent tube's
    # ``create`` events never match, and its NULL message is not ``''``.
    assert [row["id"] for row in ledger.find("bench recount")] == [
        rows["unrelated"]
    ]
    assert ledger.find("create") == []


def test_aliquot_message_hits_rank_in_the_field_tier(regex_ledger) -> None:
    """Below id, alias and name: an event message is a field, not a name."""
    ledger = regex_ledger
    host = ledger.entities.add("item", name="host")
    stock = ledger.stocks.add(
        "lot", entity=host["id"], aliquots=1, quantity=1, unit="ml"
    )
    tube = stock["aliquots"][0]
    ledger.aliquots.use(tube, message="cold prep tube")
    by_alias = ledger.entities.add("item", name="alias holder")
    ledger.aliases.add("entity", by_alias["id"], "cold-tag")
    by_name = ledger.entities.add("item", name="cold vector")

    hits = ledger.find(r"^cold", regex=True)

    # The message tier is the field tier: alias and name outrank it.
    assert [row["match"] for row in hits] == ["alias", "name", "field"]
    assert [row["score"] for row in hits] == [900, 800, 500]
    assert [row["object"] for row in hits] == ["entity", "entity", "aliquot"]
    assert [row["id"] for row in hits] == [by_alias["id"], by_name["id"], tube]

    # An id hit still tops the ladder at 1000, above the message's 500.
    by_id = ledger.find(stock["id"])
    assert [row["match"] for row in by_id] == ["id"]
    assert [row["score"] for row in by_id] == [1000]
    assert by_id[0]["score"] > hits[0]["score"]

    # The literal tiers keep the same order: name prefix, alias prefix, field.
    literal = ledger.find("cold")
    assert [row["match"] for row in literal] == ["name", "alias", "field"]
    assert [row["score"] for row in literal] == [700, 690, 400]
    assert literal[-1]["id"] == tube


def test_regex_search_covers_aliquot_event_messages(regex_ledger) -> None:
    """``-E`` matches event messages too, with the one flat field tier."""
    ledger = regex_ledger
    rows = seed_message_tubes(ledger)

    hits = ledger.find(r"cold\s+shelf", regex=True)

    assert [row["id"] for row in hits] == [rows["talkative"]]
    assert hits[0]["match"] == "field"
    assert hits[0]["score"] == 500
    assert [
        row["id"] for row in ledger.find(r"COLD\s+SHELF", regex=True)
    ] == [rows["talkative"]]

    # A regex has no exact/prefix/contains sub-tiers: one field score each.
    # (An edit message is stored prefixed with the change text, so the
    # alternation here is unanchored on purpose.)
    both = ledger.find(r"shelf|bench", regex=True)
    assert [row["id"] for row in both] == [rows["talkative"], rows["unrelated"]]
    assert [row["match"] for row in both] == ["field", "field"]
    assert [row["score"] for row in both] == [500, 500]

    # A NULL message is not an empty string: an empty-match regex finds no
    # tube, so the silent tube's NULL messages stay out.
    assert ledger.find(r"^$", regex=True) == []


# ---------------------------------------------------------------------------
# --where
# ---------------------------------------------------------------------------


def test_where_filters_query_hits(where_ledger) -> None:
    ledger = where_ledger
    plasmid = ledger.entities.add("plasmid", name="pUC19")
    item = ledger.entities.add("item", name="pUC19-item")
    ledger.aliases.add("entity", item["id"], "pUC19-ALIAS")

    hits = ledger.find("pUC19", where=["kind=plasmid"])

    # The item matches the query by name prefix and by alias, but not the
    # filter: only the plasmid contributes.
    assert [row["id"] for row in hits] == [plasmid["id"]]
    assert hits[0]["match"] == "name"

    assert ledger.find("pUC19-ALIAS", where=["kind=plasmid"]) == []
    assert ledger.find("pUC19-ALIAS")[0]["id"] == item["id"]

    # A regex query is filtered the same way.
    assert [
        row["id"]
        for row in ledger.find(r"^pUC\d+$", regex=True, where=["kind=plasmid"])
    ] == [plasmid["id"]]


def test_where_keeps_positive_id_and_alias_hits(where_ledger) -> None:
    ledger = where_ledger
    host = ledger.entities.add("item", name="host")
    stock = ledger.stocks.add(
        "lot", entity=host["id"], values={"supplier": "acme"}
    )
    plasmid = ledger.entities.add("plasmid", name="pUC19")
    ledger.aliases.add("entity", plasmid["id"], "pUC-ALIAS")

    # A positive id hit survives the filter and keeps the id tier.
    by_id = ledger.find(stock["id"], where=["kind=lot"])
    assert [row["id"] for row in by_id] == [stock["id"]]
    assert [row["match"] for row in by_id] == ["id"]
    assert [row["score"] for row in by_id] == [1000]
    assert [row["rank"] for row in by_id] == [1]

    # So does a positive alias hit, at the alias tier.
    by_alias = ledger.find("pUC-ALIAS", where=["kind=plasmid"])
    assert [row["id"] for row in by_alias] == [plasmid["id"]]
    assert [row["match"] for row in by_alias] == ["alias"]
    assert [row["score"] for row in by_alias] == [900]
    assert [row["rank"] for row in by_alias] == [1]


def test_where_filters_on_a_stock_kind_field(where_ledger) -> None:
    ledger = where_ledger
    item = ledger.entities.add("item", name="host")
    acme = ledger.stocks.add(
        "lot", entity=item["id"], values={"supplier": "acme"}
    )
    ledger.stocks.add("lot", entity=item["id"], values={"supplier": "other"})

    hits = ledger.find(where=["supplier=acme"])

    assert [row["id"] for row in hits] == [acme["id"]]
    assert hits[0]["object"] == "stock"
    assert hits[0]["kind"] == "lot"
    assert hits[0]["match"] == "filter"

    # A kind field composes with a query and with a regex filter as well.
    assert [
        row["id"] for row in ledger.find("acme", where=["supplier~^ac"])
    ] == [acme["id"]]


def test_where_alone_lists_every_matching_object(where_ledger) -> None:
    ledger = where_ledger
    first = ledger.entities.add("item", name="pUC19")
    second = ledger.entities.add("plasmid", name="pUC57")
    ledger.entities.add("item", name="alpha")
    box = ledger.boxes.add("shelf", "pUC-box")

    hits = ledger.find(where=["name~^pUC"])

    # Sorted by object type, kind, id; every hit says it came from the filter.
    assert [row["match"] for row in hits] == ["filter"] * 3
    assert [row["score"] for row in hits] == [0, 0, 0]
    assert [row["rank"] for row in hits] == [1, 2, 3]
    assert [row["object"] for row in hits] == ["entity", "entity", "box"]
    assert [row["kind"] for row in hits] == ["item", "plasmid", "shelf"]
    assert [row["id"] for row in hits] == [first["id"], second["id"], box["id"]]
    # The usual enrichment still applies.
    assert hits[0]["summary"].startswith("item pUC19")
    assert hits[2]["name"] == "pUC-box"


def test_where_keeps_aliquots_by_their_own_fields(where_ledger) -> None:
    """An aliquot takes part when it has every --where field, and not otherwise."""
    ledger = where_ledger
    item = ledger.entities.add("item", name="host")
    box = ledger.boxes.add("grid96", "BOX")
    stock = ledger.stocks.add(
        "lot",
        entity=item["id"],
        aliquots=1,
        quantity=25,
        unit="ul",
        values={"notes": "cold stock note"},
        box="BOX",
        slots=("A1",),
    )
    aliquot = stock["aliquots"][0]
    ledger.aliases.add("aliquot", aliquot, "pUC-tube")

    # Without a filter the aliquot resolves by id and by alias ...
    assert ledger.find(aliquot)[0]["object"] == "aliquot"
    assert ledger.find("pUC-tube")[0]["object"] == "aliquot"

    # ... and a filter every entity/stock/box kind has but no aliquot column
    # does (``kind``) still excludes it -- with a query and alone.
    assert ledger.find(aliquot, where=["kind~."]) == []
    assert ledger.find("pUC-tube", where=["kind~."]) == []
    assert {row["object"] for row in ledger.find(where=["kind~."])} == {
        "entity",
        "stock",
        "box",
    }

    # An aliquot column, on the other hand, keeps a hit -- with a query ...
    assert [
        row["id"] for row in ledger.find(aliquot, where=["status=stored"])
    ] == [aliquot]
    assert [
        row["id"] for row in ledger.find("pUC-tube", where=["status=stored"])
    ] == [aliquot]
    assert ledger.find(aliquot, where=["status=pending"]) == []
    # ``active`` is a derived *stock* status, not one of the fixed aliquot
    # statuses: it matches no tube.
    assert ledger.find("pUC-tube", where=["status=active"]) == []
    for where in (
        [f"box_id={box['id']}"],
        ["slot=A1"],
        ["quantity>1"],
        ["created_at>=2000-01-01"],
        ["stock_notes~cold"],
        [r"id~\.1$"],
    ):
        assert [row["id"] for row in ledger.find("pUC-tube", where=where)] == [
            aliquot
        ], where

    # ... and in filter-only mode, where the hit is a plain filter hit.
    for where in (
        ["status=stored"],
        [f"box_id={box['id']}"],
        ["slot=A1"],
        ["quantity>1"],
        ["stock_notes~cold"],
        [r"id~\.1$"],
    ):
        hits = ledger.find(where=where)
        assert [row["id"] for row in hits] == [aliquot], where
        assert [row["match"] for row in hits] == ["filter"], where
        assert [row["score"] for row in hits] == [0], where

    # ``created_at`` is a core column of every participating type, so the
    # filter-only listing keeps the whole family -- the tube included.
    created = ledger.find(where=["created_at>=2000-01-01"])
    assert {row["object"] for row in created} == {
        "entity",
        "stock",
        "aliquot",
        "box",
    }
    assert aliquot in {row["id"] for row in created}


def test_where_narrows_aliquot_message_hits(where_ledger) -> None:
    """A message hit is filtered by the same aliquot columns as any other."""
    ledger = where_ledger
    rows = seed_message_tubes(ledger)

    # The one matching tube stays for each of its own columns ...
    assert [
        row["id"]
        for row in ledger.find("cold shelf", where=["status=stored"])
    ] == [rows["talkative"]]
    assert [
        row["id"]
        for row in ledger.find("cold shelf", where=[f"box_id={rows['box']}"])
    ] == [rows["talkative"]]
    assert [
        row["id"]
        for row in ledger.find("cold shelf", where=["slot=A1"])
    ] == [rows["talkative"]]
    assert [
        row["id"]
        for row in ledger.find("cold shelf", where=["quantity>10"])
    ] == [rows["talkative"]]
    assert [
        row["id"]
        for row in ledger.find("cold shelf", where=["stock_notes~fragile"])
    ] == [rows["talkative"]]
    # ... and goes when the column does not match, or when the filter is one
    # no aliquot column can express.
    assert ledger.find("cold shelf", where=["status=pending"]) == []
    assert ledger.find("cold shelf", where=["kind~."]) == []

    # --where-any keeps the message hit through one matching alternative.
    assert [
        row["id"]
        for row in ledger.find(
            "cold shelf", where_any=[f"box_id={rows['box']}", "kind=item"]
        )
    ] == [rows["talkative"]]
    assert ledger.find("cold shelf", where_any=["status=pending"]) == []

    # A regex message hit is filtered the same way.
    assert [
        row["id"]
        for row in ledger.find(
            r"cold\s+shelf", regex=True, where=["status=stored"]
        )
    ] == [rows["talkative"]]

    # Filter-only mode lists the tubes by their columns, whether their event
    # messages are unrelated or NULL.
    assert [
        row["id"] for row in ledger.find(where=["status=stored"])
    ] == [rows["talkative"]]
    assert {row["id"] for row in ledger.find(where=["status=pending"])} == {
        rows["unrelated"],
        rows["silent"],
    }
    assert [
        row["id"]
        for row in ledger.find(where=[f"box_id={rows['box']}"])
    ] == [rows["talkative"]]
    assert {row["id"] for row in ledger.find(where=["quantity>10"])} == {
        rows["talkative"],
        rows["silent"],
    }
    assert {row["id"] for row in ledger.find(where=["stock_notes~fragile"])} == {
        rows["talkative"],
        rows["unrelated"],
        rows["silent"],
    }
    assert [row["match"] for row in ledger.find(where=["status=stored"])] == [
        "filter"
    ]


def test_a_where_field_no_kind_has_contributes_nothing(where_ledger) -> None:
    ledger = where_ledger
    ledger.entities.add("item", name="alpha", values={"description": "text"})
    ledger.entities.add("plasmid", name="beta")

    # ``description`` is an item field and ``sequence`` a plasmid field: no
    # entity/stock/box kind has both, so nothing matches.
    assert ledger.find(where=["description~.", "sequence~."]) == []
    assert ledger.find("alpha", where=["description~.", "sequence~."]) == []

    # An invalid pattern is still reported instead of silently matching none.
    with pytest.raises(UsageError) as error:
        ledger.find(where=["description~[", "sequence~."])
    assert "description~[" in str(error.value)


def test_an_unknown_where_field_lists_the_valid_ones(where_ledger) -> None:
    ledger = where_ledger
    ledger.entities.add("item", name="alpha")

    with pytest.raises(UsageError) as error:
        ledger.find("alpha", where=["bogus~x"])

    message = str(error.value)
    assert "unknown field(s) 'bogus'" in message
    assert "valid fields" in message
    # Core columns and fields of every entity/stock/box kind are listed ...
    for name in ("name", "kind", "entity_id", "sequence", "supplier", "batch"):
        assert name in message
    # ... and the aliquot's own columns are too.
    for name in (
        "status",
        "stock_id",
        "seq",
        "box_id",
        "slot",
        "quantity",
        "unit",
        "label",
        "created_at",
        "stock_notes",
    ):
        assert name in message

    # The OR group reports the same set.
    with pytest.raises(UsageError) as error:
        ledger.find(where_any=["bogus~x"])
    assert "stock_notes" in str(error.value)


def test_where_uses_the_shared_filter_syntax_and_errors(where_ledger) -> None:
    ledger = where_ledger
    alpha = ledger.entities.add("item", name="alpha")

    # A mapping is equality only, exactly like the listings.
    assert [row["id"] for row in ledger.find(where={"name": "alpha"})] == [
        alpha["id"]
    ]

    with pytest.raises(UsageError, match="appears twice"):
        ledger.find(where=["name=alpha", "name=beta"])
    with pytest.raises(UsageError, match="both"):
        ledger.find(where=["name=alpha", "name~beta"])
    with pytest.raises(UsageError, match="must not be empty"):
        ledger.find(where=["name~"])

    # An invalid pattern names the filter to fix, not a raw driver error.
    with pytest.raises(UsageError) as error:
        ledger.find("alpha", where=["name~["])
    message = str(error.value)
    assert "name~[" in message
    assert "--where" in message


def test_neither_a_query_nor_a_filter_is_a_usage_error(where_ledger) -> None:
    ledger = where_ledger

    with pytest.raises(UsageError, match="--where"):
        ledger.find()
    with pytest.raises(UsageError, match="must not be empty"):
        ledger.find("")
    with pytest.raises(UsageError, match="--where"):
        ledger.find(where=[])


# ---------------------------------------------------------------------------
# --where-any (Tetramark-d0x.2)
# ---------------------------------------------------------------------------


def test_where_any_narrows_every_query_hit(where_ledger) -> None:
    """The one OR group is ANDed with the search, exactly like --where."""
    ledger = where_ledger
    plasmid = ledger.entities.add("plasmid", name="pUC19")
    item = ledger.entities.add("item", name="pUC19-item")
    ledger.entities.add("plasmid", name="pUC57")

    hits = ledger.find("pUC19", where_any=["kind=plasmid", "kind=item"])

    assert [row["id"] for row in hits] == [plasmid["id"], item["id"]]
    # One alternative is enough to keep a hit; the other kinds are unaffected.
    assert [row["id"] for row in ledger.find("pUC19", where_any=["kind=item"])] == [
        item["id"]
    ]
    # The AND group composes with the OR group.
    assert [
        row["id"]
        for row in ledger.find(
            "pUC19",
            where=["name!~item"],
            where_any=["kind=plasmid", "kind=item"],
        )
    ] == [plasmid["id"]]
    # A regex query is filtered the same way.
    assert [
        row["id"]
        for row in ledger.find(
            r"^pUC19$", regex=True, where_any=["kind=plasmid"]
        )
    ] == [plasmid["id"]]


def test_where_any_alone_lists_every_matching_object(where_ledger) -> None:
    ledger = where_ledger
    first = ledger.entities.add("item", name="pUC19")
    second = ledger.entities.add("plasmid", name="pUC57")
    ledger.entities.add("item", name="alpha")
    box = ledger.boxes.add("shelf", "pUC-box")

    hits = ledger.find(where_any=["name~^pUC"])

    assert [row["match"] for row in hits] == ["filter"] * 3
    assert [row["score"] for row in hits] == [0, 0, 0]
    assert [row["rank"] for row in hits] == [1, 2, 3]
    assert [row["object"] for row in hits] == ["entity", "entity", "box"]
    assert [row["id"] for row in hits] == [first["id"], second["id"], box["id"]]
    # The usual enrichment still applies.
    assert hits[0]["summary"].startswith("item pUC19")
    assert hits[2]["name"] == "pUC-box"


def test_where_any_keeps_aliquots_by_their_own_fields(where_ledger) -> None:
    """One matching OR alternative is enough -- for aliquots too."""
    ledger = where_ledger
    item = ledger.entities.add("item", name="host")
    box = ledger.boxes.add("grid96", "BOX")
    stock = ledger.stocks.add(
        "lot",
        entity=item["id"],
        aliquots=1,
        quantity=25,
        unit="ul",
        values={"notes": "cold stock note"},
        box="BOX",
        slots=("A1",),
    )
    aliquot = stock["aliquots"][0]
    ledger.aliases.add("aliquot", aliquot, "pUC-tube")

    # Without a filter the aliquot resolves by id and by alias ...
    assert ledger.find(aliquot)[0]["object"] == "aliquot"
    assert ledger.find("pUC-tube")[0]["object"] == "aliquot"

    # ... and an alternative no aliquot can satisfy (``kind``) excludes it --
    # with a query and alone.
    assert ledger.find(aliquot, where_any=["kind~."]) == []
    assert ledger.find("pUC-tube", where_any=["kind~."]) == []
    assert {row["object"] for row in ledger.find(where_any=["kind~."])} == {
        "entity",
        "stock",
        "box",
    }

    # An aliquot column keeps a hit, even when every other alternative misses.
    assert [
        row["id"]
        for row in ledger.find(
            "pUC-tube", where_any=["status=stored", "kind=item"]
        )
    ] == [aliquot]
    assert ledger.find(
        "pUC-tube", where_any=["status=pending", "kind=item"]
    ) == []
    assert [
        row["id"] for row in ledger.find("pUC-tube", where_any=["slot=A1"])
    ] == [aliquot]
    assert [row["id"] for row in ledger.find("pUC-tube", where_any=[r"id~\.1$"])] == [
        aliquot
    ]

    # Filter-only mode lists it for the same columns.
    for where_any in (
        ["status=stored"],
        [f"box_id={box['id']}"],
        ["slot=A1"],
        ["quantity>1"],
        ["stock_notes~cold"],
    ):
        hits = ledger.find(where_any=where_any)
        assert [row["id"] for row in hits] == [aliquot], where_any
        assert [row["match"] for row in hits] == ["filter"], where_any


def test_where_any_errors_name_the_option(where_ledger) -> None:
    ledger = where_ledger
    ledger.entities.add("item", name="alpha")

    with pytest.raises(UsageError) as error:
        ledger.find(where_any=["bogus~x"])
    message = str(error.value)
    assert "unknown field(s) 'bogus' in --where-any" in message
    assert "valid fields" in message

    with pytest.raises(UsageError) as error:
        ledger.find("alpha", where_any=["name~["])
    message = str(error.value)
    assert "invalid regular expression in the --where-any filter" in message
    assert "name~[" in message

    # Repeating a field is the one rule the OR group drops.
    with pytest.raises(UsageError, match="appears twice"):
        ledger.find(where=["name=alpha", "name=beta"])


def test_the_no_input_error_mentions_both_filter_groups(where_ledger) -> None:
    ledger = where_ledger

    with pytest.raises(UsageError) as error:
        ledger.find()
    message = str(error.value)
    assert "--where or --where-any filter" in message
    with pytest.raises(UsageError, match="--where-any"):
        find(ledger, "")


def test_the_python_facade_takes_a_list_and_a_mapping(
    cli_env: None, where_ledger
) -> None:
    ledger = where_ledger
    alpha = ledger.entities.add("item", name="alpha", values={"category": "lab"})
    ledger.entities.add("item", name="beta", values={"category": "cold"})

    listed = ledger.find(where_any=["category=lab"])
    mapped = ledger.find(where_any={"category": "lab"})
    cli = json.loads(
        run_cli(ledger, "find", "--where-any", "category=lab", "--json").output
    )
    assert [row["id"] for row in listed] == [alpha["id"]]
    assert [row["id"] for row in mapped] == [alpha["id"]]
    assert [row["id"] for row in cli] == [alpha["id"]]
    assert [row["match"] for row in listed] == ["filter"]

    # ``search`` accepts the group directly too.
    assert [
        row["id"] for row in search(ledger, "alpha", where_any=["kind=item"])
    ] == [alpha["id"]]

# The other --where operators (Tetramark-d0x.1)
# ---------------------------------------------------------------------------


def seed_operator_rows(ledger) -> dict[str, str]:
    """Create the rows the ``!=``/``!~``/ordered find tests read.

    ``pUC19``, ``pUC57`` and ``pUC-box`` are the query hits; the two
    ``everything`` rows carry the ``count``/``legacy`` values the filters
    address, and the ``prep`` stock gives the search an aliquot to exclude.
    """
    puc19 = ledger.entities.add("plasmid", name="pUC19")
    puc57 = ledger.entities.add("item", name="pUC57")
    box = ledger.boxes.add("shelf", "pUC-box")
    vector = ledger.entities.add(
        "everything",
        name="vector",
        values={"code": "AAA", "count": 1, "legacy": "L1"},
    )
    carrier = ledger.entities.add(
        "everything",
        name="pUC-vec",
        values={"code": "BBB", "count": 5, "legacy": "M1"},
    )
    stock = ledger.stocks.add(
        "prep", entity=carrier["id"], values={"batch": "pUC-batch"}
    )
    aliquot = stock["aliquots"][0]
    ledger.aliases.add("aliquot", aliquot, "pUC-tube")
    created = {
        "puc19": puc19["id"],
        "puc57": puc57["id"],
        "box": box["id"],
        "vector": vector["id"],
        "carrier": carrier["id"],
        "stock": stock["id"],
        "aliquot": aliquot,
    }
    return {name: str(value) for name, value in created.items()}


def test_where_filters_with_the_negated_and_ordered_operators(where_ledger) -> None:
    """``!=``, ``!~`` and an ordered comparison narrow the find hits."""
    ledger = where_ledger
    rows = seed_operator_rows(ledger)

    # ``!=`` is the complement of ``=``: the filter-only listing keeps every
    # entity and box whose name differs (stock kinds have no name column).
    not_equals = ledger.find(where=["name!=pUC19"])
    assert {row["id"] for row in not_equals} == {
        rows["puc57"],
        rows["vector"],
        rows["carrier"],
        rows["box"],
    }
    assert {row["match"] for row in not_equals} == {"filter"}
    assert {row["object"] for row in not_equals} == {"entity", "box"}

    # ``!~`` is the complement of ``~``: only the everything kind declares
    # ``legacy``, and the row whose value starts with L stays out.
    negated = ledger.find(where=["legacy!~^L"])
    assert [row["id"] for row in negated] == [rows["carrier"]]
    assert negated[0]["match"] == "filter"

    # An ordered comparison keeps the rows whose value is in range.
    ordered = ledger.find(where=["count>=4"])
    assert [row["id"] for row in ordered] == [rows["carrier"]]
    assert ordered[0]["match"] == "filter"

    # The same filters narrow a QUERY's hits instead of listing everything.
    narrowed = ledger.find("pUC", where=["name!=pUC19"])
    assert {row["id"] for row in narrowed} == {
        rows["puc57"],
        rows["box"],
        rows["carrier"],
    }
    assert {row["match"] for row in narrowed} == {"name"}

    ordered_query = ledger.find("pUC", where=["count>=4"])
    assert [row["id"] for row in ordered_query] == [rows["carrier"]]
    assert ordered_query[0]["match"] == "name"

    negated_query = ledger.find("pUC", where=["legacy!~^L"])
    assert [row["id"] for row in negated_query] == [rows["carrier"]]

    # An invalid ``!~`` pattern is the shared usage error, like ``~``.
    with pytest.raises(UsageError) as error:
        ledger.find("pUC", where=["name!~["])
    assert "invalid regular expression in the --where filter 'name!~['" in str(
        error.value
    )

    # Aliquots lack ``batch`` (only the prep stock kind declares it), so they
    # stay out: the filter-only listing keeps the one matching stock and never
    # lists its tube; without a filter the id and alias still resolve.
    listed = ledger.find(where=["batch!=zzz"])
    assert [row["object"] for row in listed] == ["stock"]
    assert [row["id"] for row in listed] == [rows["stock"]]
    assert ledger.find(rows["aliquot"], where=["batch!=zzz"]) == []
    assert ledger.find("pUC-tube", where=["batch!=zzz"]) == []
    assert ledger.find(rows["aliquot"])[0]["object"] == "aliquot"
    assert ledger.find("pUC-tube")[0]["object"] == "aliquot"

    # The operators do work on aliquot columns: a pending tube is kept by
    # ``!=``, an ordered comparison and a negated pattern.
    assert [
        row["id"] for row in ledger.find(where=["status!=stored"])
    ] == [rows["aliquot"]]
    assert [
        row["id"]
        for row in ledger.find(rows["aliquot"], where=["status!=stored"])
    ] == [rows["aliquot"]]
    assert [
        row["id"] for row in ledger.find("pUC-tube", where=["unit!=ml"])
    ] == [rows["aliquot"]]
    assert [
        row["id"]
        for row in ledger.find("pUC-tube", where=["created_at>=2000-01-01"])
    ] == [rows["aliquot"]]
    assert [
        row["id"] for row in ledger.find("pUC-tube", where=["unit!~^ml"])
    ] == [rows["aliquot"]]
    # A ``kind`` filter is the field no aliquot has: it still excludes it.
    assert ledger.find("pUC-tube", where=["kind!=entity"]) == []


def test_cli_where_with_the_negated_and_ordered_operators(
    cli_env: None, where_ledger
) -> None:
    """The CLI passes ``!=``, ``!~`` and ordered comparisons to the search."""
    ledger = where_ledger
    rows = seed_operator_rows(ledger)

    listed = run_cli(ledger, "find", "--where", "count>=4", "--json")
    assert listed.exit_code == 0, listed.output
    listed_payload = json.loads(listed.output)
    assert [row["id"] for row in listed_payload] == [rows["carrier"]]
    assert listed_payload[0]["match"] == "filter"
    assert listed_payload[0]["score"] == 0
    assert listed_payload[0]["rank"] == 1

    narrowed = run_cli(ledger, "find", "pUC", "--where", "name!=pUC19", "--json")
    assert narrowed.exit_code == 0, narrowed.output
    narrowed_payload = json.loads(narrowed.output)
    assert {row["id"] for row in narrowed_payload} == {
        rows["puc57"],
        rows["box"],
        rows["carrier"],
    }
    assert {row["match"] for row in narrowed_payload} == {"name"}

    negated = run_cli(ledger, "find", "pUC", "--where", "legacy!~^L", "--json")
    assert negated.exit_code == 0, negated.output
    assert [row["id"] for row in json.loads(negated.output)] == [rows["carrier"]]

    batches = run_cli(ledger, "find", "--where", "batch!=zzz", "--json")
    assert batches.exit_code == 0, batches.output
    batches_payload = json.loads(batches.output)
    assert [row["object"] for row in batches_payload] == ["stock"]
    assert [row["id"] for row in batches_payload] == [rows["stock"]]

    # ``batch`` is a prep-stock field and no aliquot column: its id and alias
    # match the query, but no entity/stock/box object does, so the CLI reports
    # a miss.  An aliquot column keeps the hit instead.
    for query in (rows["aliquot"], "pUC-tube"):
        excluded = run_cli(ledger, "find", query, "--where", "batch!=zzz")
        assert isinstance(excluded.exception, LedgerError)
        assert "no match" in str(excluded.exception)

    kept = run_cli(
        ledger, "find", "pUC-tube", "--where", "status!=stored", "--json"
    )
    assert kept.exit_code == 0, kept.output
    kept_payload = json.loads(kept.output)
    assert [row["id"] for row in kept_payload] == [rows["aliquot"]]
    assert kept_payload[0]["match"] == "alias"

    # Filter-only mode lists the tube for an aliquot column as well.
    listed_tubes = run_cli(
        ledger, "find", "--where", "status!=stored", "--json"
    )
    assert listed_tubes.exit_code == 0, listed_tubes.output
    listed_payload = json.loads(listed_tubes.output)
    assert [row["id"] for row in listed_payload] == [rows["aliquot"]]
    assert listed_payload[0]["match"] == "filter"
    assert listed_payload[0]["score"] == 0


# ---------------------------------------------------------------------------
# The search() seam (Tetramark-53r.1)
# ---------------------------------------------------------------------------


def test_search_is_the_pure_one_pass_seam(where_ledger) -> None:
    """``search`` is one unranked pass with no rewrite fallback of its own."""
    ledger = where_ledger
    plasmid = ledger.entities.add("plasmid", name="pUC19")

    hits = search(ledger, r"^puc\d+$", regex=True)

    assert [row["id"] for row in hits] == [plasmid["id"]]
    assert hits[0]["match"] == "name"
    assert hits[0]["score"] == 800
    # Ranks belong to the orchestration, not to the pure pass.
    assert "rank" not in hits[0]

    # A miss is an empty list: no rewrite fallback lives in search().
    assert search(ledger, "no-such-object") == []

    # The where syntax is accepted directly as well.
    filtered = search(ledger, "pUC19", where=["kind=plasmid"])
    assert [row["id"] for row in filtered] == [plasmid["id"]]
    assert "rank" not in filtered[0]


def test_search_runs_one_pass_and_find_delegates_to_it(
    where_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = where_ledger
    ledger.entities.add("item", name="alpha")
    scans: list[tuple[str, bool, bool]] = []

    def fake_pass(
        ledger_arg,
        text,
        *,
        regex,
        filters,
        any_filters=(),
        available_only=False,
    ):
        scans.append((text, regex, available_only))
        return []

    monkeypatch.setattr(find_module, "_search_pass", fake_pass)
    assert (
        search(
            ledger,
            "alpha",
            regex=True,
            where=["kind=item"],
            available_only=True,
        )
        == []
    )
    assert scans == [("alpha", True, True)]

    # find()'s query branch goes through search() with the parsed filters.
    delegated: list[dict[str, object]] = []

    def fake_search(ledger_arg, query, **kwargs):
        delegated.append({"query": query, **kwargs})
        return [
            {
                "object": "entity",
                "kind": "item",
                "id": "x",
                "name": None,
                "score": 10,
                "match": "name",
                "summary": "",
                "location": "",
                "aliases": [],
            }
        ]

    monkeypatch.setattr(find_module, "search", fake_search)
    rows = find(ledger, "alpha", where=["kind=item"])

    assert delegated[0]["query"] == "alpha"
    assert delegated[0]["regex"] is False
    assert delegated[0]["filters"]  # parsed once, passed as Filter objects
    assert delegated[0]["available_only"] is False
    assert rows[0]["rank"] == 1


# ---------------------------------------------------------------------------
# The CLI
# ---------------------------------------------------------------------------


def test_cli_regex_json_and_table(cli_env: None, regex_ledger) -> None:
    ledger = regex_ledger
    item = ledger.entities.add("item", name="pUC19")

    result = run_cli(ledger, "find", "-E", r"^pUC\d+$", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload[0]["id"] == item["id"]
    assert payload[0]["match"] == "name"
    assert payload[0]["score"] == 800
    assert payload[0]["rank"] == 1

    table = run_cli(ledger, "find", "--regex", r"^pUC\d+$")
    assert table.exit_code == 0, table.output
    assert "rank" in table.output
    assert "pUC19" in table.output


def test_cli_invalid_regex_is_a_usage_error(cli_env: None, regex_ledger) -> None:
    ledger = regex_ledger
    ledger.entities.add("item", name="pUC19")

    result = run_cli(ledger, "find", "-E", "pUC(")
    assert isinstance(result.exception, UsageError)
    assert result.exception.exit_code == 2
    assert "invalid regex" in str(result.exception)
    assert "pUC(" in str(result.exception)

    # Without -E the same text is a literal search: no match, not a usage error.
    literal = run_cli(ledger, "find", "pUC(")
    assert isinstance(literal.exception, LedgerError)
    assert not isinstance(literal.exception, UsageError)
    assert "no match" in str(literal.exception).lower()


def test_cli_where_with_and_without_a_query(cli_env: None, where_ledger) -> None:
    ledger = where_ledger
    plasmid = ledger.entities.add("plasmid", name="pUC19")
    item = ledger.entities.add("item", name="pUC19-item")

    filtered = run_cli(
        ledger, "find", "pUC19", "--where", "kind=plasmid", "--json"
    )
    assert filtered.exit_code == 0, filtered.output
    filtered_payload = json.loads(filtered.output)
    assert [row["id"] for row in filtered_payload] == [plasmid["id"]]
    assert filtered_payload[0]["match"] == "name"
    assert filtered_payload[0]["score"] == 800
    assert filtered_payload[0]["rank"] == 1

    listed = run_cli(ledger, "find", "--where", "name~^pUC", "--json")
    assert listed.exit_code == 0, listed.output
    payload = json.loads(listed.output)
    # Both entities match the filter, sorted by object type, kind and id.
    assert [row["id"] for row in payload] == [item["id"], plasmid["id"]]
    assert [row["match"] for row in payload] == ["filter", "filter"]
    assert [row["score"] for row in payload] == [0, 0]
    assert [row["rank"] for row in payload] == [1, 2]


def test_cli_find_matches_aliquot_event_messages(
    cli_env: None, where_ledger
) -> None:
    """The CLI surfaces message hits and composes them with the filters."""
    ledger = where_ledger
    rows = seed_message_tubes(ledger)

    literal = run_cli(ledger, "find", "cold shelf", "--json")
    assert literal.exit_code == 0, literal.output
    literal_payload = json.loads(literal.output)
    assert [row["id"] for row in literal_payload] == [rows["talkative"]]
    assert literal_payload[0]["object"] == "aliquot"
    assert literal_payload[0]["match"] == "field"
    assert literal_payload[0]["score"] == 400

    regex = run_cli(ledger, "find", "-E", r"cold\s+shelf", "--json")
    assert regex.exit_code == 0, regex.output
    regex_payload = json.loads(regex.output)
    assert [row["id"] for row in regex_payload] == [rows["talkative"]]
    assert regex_payload[0]["match"] == "field"
    assert regex_payload[0]["score"] == 500

    # The message hit composes with both filter groups.
    for option in ("--where", "--where-any"):
        kept = run_cli(
            ledger, "find", "cold shelf", option, "status=stored", "--json"
        )
        assert kept.exit_code == 0, kept.output
        assert [row["id"] for row in json.loads(kept.output)] == [
            rows["talkative"]
        ]

    # A filter that contradicts the tube, or that it cannot express, misses.
    for where in ("status=pending", "kind~."):
        dropped = run_cli(ledger, "find", "cold shelf", "--where", where)
        assert isinstance(dropped.exception, LedgerError)
        assert "no match for 'cold shelf'" in str(dropped.exception)

    # Filter-only mode lists the tube with a filter hit.
    listed = run_cli(ledger, "find", "--where", "status=stored", "--json")
    assert listed.exit_code == 0, listed.output
    listed_payload = json.loads(listed.output)
    assert [row["id"] for row in listed_payload] == [rows["talkative"]]
    assert listed_payload[0]["match"] == "filter"
    assert listed_payload[0]["score"] == 0

    # The table output names the matched tube too.
    table = run_cli(ledger, "find", "cold shelf")
    assert table.exit_code == 0, table.output
    assert rows["talkative"] in table.output


def test_cli_empty_query_and_short_where_are_filter_mode(
    cli_env: None, where_ledger
) -> None:
    ledger = where_ledger
    plasmid = ledger.entities.add("plasmid", name="pUC19")
    item = ledger.entities.add("item", name="pUC19-item")

    # An explicitly empty QUERY with --where is the no-query filter mode.
    empty = run_cli(ledger, "find", "", "--where", "name~^pUC", "--json")
    assert empty.exit_code == 0, empty.output
    payload = json.loads(empty.output)
    assert [row["id"] for row in payload] == [item["id"], plasmid["id"]]
    assert [row["match"] for row in payload] == ["filter", "filter"]

    # The -w short option is the same option.
    short = run_cli(ledger, "find", "-w", "kind=plasmid", "--json")
    assert short.exit_code == 0, short.output
    short_payload = json.loads(short.output)
    assert [row["id"] for row in short_payload] == [plasmid["id"]]
    assert short_payload[0]["score"] == 0
    assert short_payload[0]["rank"] == 1


def test_cli_where_reports_unknown_fields_and_no_matches(
    cli_env: None, where_ledger
) -> None:
    ledger = where_ledger
    ledger.entities.add("item", name="alpha")

    unknown = run_cli(ledger, "find", "--where", "bogus=x")
    assert isinstance(unknown.exception, UsageError)
    assert "valid fields" in str(unknown.exception)

    missing = run_cli(ledger, "find", "--where", "name~nothing-like-this")
    assert isinstance(missing.exception, LedgerError)
    assert "no objects match" in str(missing.exception)


def test_cli_bare_find_is_a_usage_error(cli_env: None, where_ledger) -> None:
    result = run_cli(where_ledger, "find")

    assert isinstance(result.exception, UsageError)
    assert "--where" in str(result.exception)
    assert "--where-any" in str(result.exception)


def test_cli_where_any_with_and_without_a_query(cli_env: None, where_ledger) -> None:
    ledger = where_ledger
    plasmid = ledger.entities.add("plasmid", name="pUC19")
    item = ledger.entities.add("item", name="pUC19-item")

    filtered = run_cli(
        ledger, "find", "pUC19", "--where-any", "kind=plasmid", "--json"
    )
    assert filtered.exit_code == 0, filtered.output
    payload = json.loads(filtered.output)
    assert [row["id"] for row in payload] == [plasmid["id"]]
    assert payload[0]["match"] == "name"

    listed = run_cli(
        ledger,
        "find",
        "--where-any",
        "kind=item",
        "--where-any",
        "kind=plasmid",
        "--json",
    )
    assert listed.exit_code == 0, listed.output
    payload = json.loads(listed.output)
    # Filter-only mode: sorted by object type, kind and id, match == filter.
    assert [row["id"] for row in payload] == [item["id"], plasmid["id"]]
    assert [row["match"] for row in payload] == ["filter", "filter"]


def test_cli_where_any_messages_and_aliquots(cli_env: None, where_ledger) -> None:
    ledger = where_ledger
    item = ledger.entities.add("item", name="host")
    stock = ledger.stocks.add("lot", entity=item["id"], values={"supplier": "acme"})
    aliquot = stock["aliquots"][0]
    ledger.aliases.add("aliquot", aliquot, "pUC-tube")

    # The alias hits an aliquot, but ``kind`` is no aliquot column: no match.
    miss = run_cli(ledger, "find", "pUC-tube", "--where-any", "kind~.")
    assert isinstance(miss.exception, LedgerError)
    assert "no match for 'pUC-tube'" in str(miss.exception)

    # An aliquot column in the OR group keeps the alias hit instead.
    kept = run_cli(
        ledger, "find", "pUC-tube", "--where-any", "status=pending", "--json"
    )
    assert kept.exit_code == 0, kept.output
    kept_payload = json.loads(kept.output)
    assert [row["id"] for row in kept_payload] == [aliquot]
    assert kept_payload[0]["match"] == "alias"
    assert kept_payload[0]["score"] == 900

    # Filter-only mode lists the tube for the same field.
    listed = run_cli(ledger, "find", "--where-any", "status=pending", "--json")
    assert listed.exit_code == 0, listed.output
    listed_payload = json.loads(listed.output)
    assert [row["id"] for row in listed_payload] == [aliquot]
    assert listed_payload[0]["match"] == "filter"
    assert listed_payload[0]["score"] == 0

    # A filter-only miss with --where-any names both groups.
    empty = run_cli(ledger, "find", "--where-any", "name~nothing-like-this")
    assert isinstance(empty.exception, LedgerError)
    assert "no objects match the --where/--where-any filters" in str(
        empty.exception
    )

    # With only --where the message stays exactly what it always was.
    only_where = run_cli(ledger, "find", "--where", "name~nothing-like-this")
    assert isinstance(only_where.exception, LedgerError)
    assert "no objects match the --where filters" in str(only_where.exception)
    assert "--where-any" not in str(only_where.exception)

    # An unknown --where-any field is a usage error naming the option.
    unknown = run_cli(ledger, "find", "--where-any", "bogus=1")
    assert isinstance(unknown.exception, UsageError)
    assert unknown.exception.exit_code == 2
    assert "'bogus' in --where-any" in str(unknown.exception)


# ---------------------------------------------------------------------------
# The read budget
# ---------------------------------------------------------------------------


@pytest.mark.embedded_driver
def test_regex_and_where_keep_one_read_batch(
    regex_ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both features ride in the one batch the literal search already builds."""
    ledger = regex_ledger
    item = ledger.entities.add("item", name="pUC19")

    query_many_calls: list[list[tuple[str, object]]] = []
    invoke_calls: list[str] = []
    original_query_many = EmbeddedDriver.query_many
    original_invoke = EmbeddedDriver._invoke

    def counted_query_many(
        self: EmbeddedDriver, statements: list[tuple[str, object]]
    ) -> list[list[dict[str, object]]]:
        query_many_calls.append(list(statements))
        return original_query_many(self, statements)

    def counted_invoke(self: EmbeddedDriver, sql: str, result_format: str) -> str:
        invoke_calls.append(result_format)
        return original_invoke(self, sql, result_format)

    monkeypatch.setattr(EmbeddedDriver, "query_many", counted_query_many)
    monkeypatch.setattr(EmbeddedDriver, "_invoke", counted_invoke)

    assert [row["id"] for row in ledger.find(r"^puc\d+$", regex=True)] == [
        item["id"]
    ]
    assert len(query_many_calls) == 1
    assert_single_read_process(invoke_calls)

    query_many_calls.clear()
    invoke_calls.clear()
    assert [row["id"] for row in ledger.find(where=["name~^pUC"])] == [
        item["id"]
    ]
    assert len(query_many_calls) == 1
    assert_single_read_process(invoke_calls)

    query_many_calls.clear()
    invoke_calls.clear()
    assert [row["id"] for row in ledger.find("pUC", where=["kind=item"])] == [
        item["id"]
    ]
    assert len(query_many_calls) == 1
    assert_single_read_process(invoke_calls)
    # The batch really carries the search, the filter queries and the maps.
    assert len(query_many_calls[0]) >= 10

    # The OR group rides in the same one batch, with or without a query.
    query_many_calls.clear()
    invoke_calls.clear()
    assert [row["id"] for row in ledger.find(where_any=["kind=item"])] == [
        item["id"]
    ]
    assert len(query_many_calls) == 1
    assert_single_read_process(invoke_calls)

    query_many_calls.clear()
    invoke_calls.clear()
    assert [
        row["id"]
        for row in ledger.find("pUC", where_any=["kind=item", "kind=plasmid"])
    ] == [item["id"]]
    assert len(query_many_calls) == 1
    assert_single_read_process(invoke_calls)


# ---------------------------------------------------------------------------
# Core ``notes`` column (entity, stock, box)
# ---------------------------------------------------------------------------


def test_find_matches_core_notes_on_entity_stock_and_box(
    where_ledger, cli_env
) -> None:
    """``tm find`` searches the core ``notes`` column of entity, stock and box."""
    ledger = where_ledger
    entity = ledger.entities.add(
        "item",
        name="probe-entity",
        values={"notes": "Entity linked to 590ae2c8-3b19-4f6d-b579-f9a80e7d5a37"},
    )
    stock = ledger.stocks.add(
        "lot",
        entity=entity["id"],
        values={"notes": "Prepared in 590ae2c8-3b19-4f6d-b579-f9a80e7d5a37"},
        aliquots=0,
    )
    box = ledger.boxes.add(
        "grid96",
        "EXP-BOX",
        notes="Box holding 590ae2c8-3b19-4f6d-b579-f9a80e7d5a37 samples",
    )

    # Literal substring (case-insensitive) matches all three in the field tier.
    hits = ledger.find("590ae2c8")
    assert {(row["object"], row["id"]) for row in hits} == {
        ("entity", entity["id"]),
        ("stock", stock["id"]),
        ("box", box["id"]),
    }
    assert all(row["match"] == "field" and row["score"] == 400 for row in hits)

    # Case-insensitive uppercase query matches the same objects.
    upper_hits = ledger.find("590AE2C8")
    assert [(row["object"], row["id"]) for row in upper_hits] == [
        (row["object"], row["id"]) for row in hits
    ]

    # Exact match on core ``notes`` gets the field_exact score (500).
    exact_hits = ledger.find("Prepared in 590ae2c8-3b19-4f6d-b579-f9a80e7d5a37")
    assert [(row["object"], row["id"], row["match"], row["score"]) for row in exact_hits] == [
        ("stock", stock["id"], "field", 500)
    ]

    # Regex ``-E`` also searches core ``notes`` in the field tier.
    regex_hits = ledger.find(r"590ae2c8-[0-9a-f]{4}", regex=True)
    assert {(row["object"], row["id"]) for row in regex_hits} == {
        ("entity", entity["id"]),
        ("stock", stock["id"]),
        ("box", box["id"]),
    }
    assert all(row["match"] == "field" and row["score"] == 500 for row in regex_hits)

    # CLI ``tm find 590ae2c8`` succeeds and returns the stock id.
    cli_result = run_cli(ledger, "find", "590ae2c8", "--json")
    assert cli_result.exit_code == 0, cli_result.output
    rows = json.loads(cli_result.stdout)
    assert stock["id"] in {row["id"] for row in rows}

