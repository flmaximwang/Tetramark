"""``base`` and ``library``: geometry, fields and the end-to-end ledger shape.

``base`` owns the inventory kinds (the grid/rack geometry and the slotless
storage units) and ``library`` adds the book/copy pair on top of it.
"""

from __future__ import annotations

import pytest

from tetramark.schema.ddl import slot_rows
from tetramark.schema.loader import load_schema
from tetramark.schema.model import (
    FieldType,
    GeometryType,
    LedgerConfig,
    ObjectType,
)

from ._catalogue import MOLBIO_VERSIONS, commit_count, load_repo_preset, repo_preset


def test_base_geometry_and_fields() -> None:
    schema = load_repo_preset("base")

    item = schema.kinds["item"]
    assert item.object is ObjectType.entity
    assert set(item.fields) == {"name", "description", "category"}
    assert item.fields["name"].required and item.fields["name"].unique

    lot = schema.kinds["lot"]
    assert lot.object is ObjectType.stock
    assert lot.entity_kinds == ["item"]
    assert set(lot.fields) == {
        "supplier",
        "catalog_no",
        "received_on",
        "expires_on",
    }
    assert lot.fields["supplier"].required

    grid9 = schema.kinds["grid9x9"].geometry
    assert grid9 is not None and grid9.type is GeometryType.grid
    assert grid9.row_labels == list("ABCDEFGHJ")
    assert grid9.col_labels == [str(number) for number in range(1, 10)]
    assert len(grid9.labels) == 81
    assert grid9.labels[0] == "A1" and grid9.labels[-1] == "J9"

    grid8x12 = schema.kinds["grid8x12"].geometry
    assert grid8x12 is not None and len(grid8x12.labels) == 96
    assert grid8x12.labels[0] == "A1" and grid8x12.labels[-1] == "H12"

    rack = schema.kinds["rack"].geometry
    assert rack is not None and rack.type is GeometryType.named
    assert rack.labels == [str(number) for number in range(1, 11)]

    # Storage units are slotless and unbounded: how much a shelf, freezer,
    # drawer or incubator holds depends on the lab's hardware, not the kind.
    for name in ("shelf", "freezer", "drawer", "incubator"):
        geometry = schema.kinds[name].geometry
        assert geometry is not None
        assert geometry.type is GeometryType.slotless
        assert geometry.labels == []
        assert geometry.capacity is None


def test_library_book_and_copy() -> None:
    schema = load_repo_preset("library")

    book = schema.kinds["book"]
    assert book.object is ObjectType.entity
    assert book.fields["title"].required
    assert book.fields["isbn"].unique
    assert book.fields["isbn"].pattern == "^[0-9Xx][0-9Xx-]{8,16}$"
    assert book.fields["year"].type is FieldType.int

    copy = schema.kinds["copy"]
    assert copy.object is ObjectType.stock
    assert copy.entity_kinds == ["book"]
    assert copy.fields["condition"].values == ["new", "good", "fair", "poor"]
    assert copy.fields["acquired_on"].type is FieldType.date


def test_combining_base_with_molbio_is_deduplicated() -> None:
    combined = load_schema(
        LedgerConfig(
            name="demo",
            presets=[str(repo_preset("base")), str(repo_preset("molbio"))],
        )
    )
    alone = load_repo_preset("molbio")
    assert combined.fingerprint() == alone.fingerprint()
    assert combined.preset_versions == MOLBIO_VERSIONS


# ---------------------------------------------------------------------------
# library end-to-end (raw SQL: object operations arrive with ticket 10)
# ---------------------------------------------------------------------------


def test_library_add_book_copy_and_aliquot_in_a_box(ledger_factory) -> None:
    ledger = ledger_factory(["library"], name="library_e2e")
    geometry = ledger.schema.kind("grid8x12").geometry
    assert geometry is not None
    before = commit_count(ledger)

    with ledger.write("seed a book and a copy", verb="add", object="copy") as session:
        session.execute(
            "INSERT INTO `entity` (`id`, `kind`, `name`) VALUES (%s, %s, %s)",
            ("book-0001", "book", "The C Programming Language"),
        )
        session.execute(
            "INSERT INTO `entity_book` "
            "(`id`, `name`, `title`, `authors`, `isbn`, `year`, `publisher`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (
                "book-0001",
                "The C Programming Language",
                "The C Programming Language",
                "Brian W. Kernighan; Dennis M. Ritchie",
                "978-0-13-110362-7",
                1978,
                "Prentice Hall",
            ),
        )
        session.execute(
            "INSERT INTO `stock` (`id`, `kind`, `entity_id`) VALUES (%s, %s, %s)",
            ("CPY-0001", "copy", "book-0001"),
        )
        session.execute(
            "INSERT INTO `stock_copy` "
            "(`id`, `acquired_on`, `condition`, `source`, `price`) "
            "VALUES (%s, %s, %s, %s, %s)",
            ("CPY-0001", "2026-01-15", "good", "bookshop", 39.95),
        )
        session.execute(
            "INSERT INTO `box` (`id`, `name`, `kind`) VALUES (%s, %s, %s)",
            ("box-0001", "LIB-01", "grid8x12"),
        )
        for row in slot_rows("box-0001", geometry):
            session.execute(
                "INSERT INTO `slot` "
                "(`box_id`, `label`, `row_label`, `col_label`, `ordinal`) "
                "VALUES (%s, %s, %s, %s, %s)",
                (
                    row["box_id"],
                    row["label"],
                    row["row_label"],
                    row["col_label"],
                    row["ordinal"],
                ),
            )
        session.execute(
            "INSERT INTO `aliquot` "
            "(`id`, `stock_id`, `seq`, `box_id`, `slot`, `status`, "
            "`quantity`, `unit`, `label`) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            ("CPY-0001.1", "CPY-0001", 1, "box-0001", "A1", "stored", 1, "copy", "first copy"),
        )

    assert commit_count(ledger) == before + 1
    latest = ledger.driver.query(
        "SELECT message FROM dolt_log ORDER BY date DESC, commit_order DESC LIMIT 1"
    )[0]
    assert latest["message"] == "add(copy): seed a book and a copy"

    slot = ledger.driver.query(
        "SELECT * FROM v_box_slots WHERE box_name = %s AND slot = %s",
        ("LIB-01", "A1"),
    )[0]
    assert slot["occupant_type"] == "aliquot"
    assert slot["occupant_id"] == "CPY-0001.1"
    assert slot["stock_id"] == "CPY-0001"
    assert slot["entity_id"] == "book-0001"
    # v_box_slots reports the derived stock status since spec 4.
    assert slot["status"] == "active"
    assert slot["aliquots_in_stock"] == 1
    assert slot["aliquots_total"] == 1

    location = ledger.driver.query(
        "SELECT * FROM v_aliquot_location WHERE aliquot_id = %s",
        ("CPY-0001.1",),
    )[0]
    assert location["box_path"] == "LIB-01"
    assert location["location"] == "LIB-01:A1"

    status = ledger.driver.query(
        "SELECT * FROM v_stock_status WHERE stock_id = %s", ("CPY-0001",)
    )[0]
    assert status["status"] == "active"
    assert status["aliquots_in_stock"] == 1
    assert status["aliquots_total"] == 1

    book = ledger.driver.query(
        "SELECT * FROM v_entity_book WHERE id = %s", ("book-0001",)
    )[0]
    assert book["title"] == "The C Programming Language"
    assert book["isbn"] == "978-0-13-110362-7"


pytestmark = pytest.mark.embedded
