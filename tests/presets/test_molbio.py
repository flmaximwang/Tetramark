"""``molbio``: the bundle and its biological parts.

Covers ``proteins`` (including ``protein_lyophilized`` and rules MB06-MB08),
``nucleic_acids`` (the oligo pair and the IUPAC patterns), ``bacteria``,
``cell_culture`` (the parental self-reference) and the fresh-init shape.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.errors import UsageError
from tetramark.schema.model import (
    FIXED_STATUSES,
    FieldType,
    ObjectType,
)

from ._catalogue import (
    AMINO_ACID_PATTERN,
    EXPECTED_KINDS,
    EXPECTED_VERSIONS,
    MOLBIO_VERSIONS,
    NUCLEOTIDE_PATTERN,
    PART_RULES,
    load_repo_preset,
    preset_document,
    table_names,
)


def test_oligo_and_oligo_stock_follow_the_design() -> None:
    """Design §2.1: the one new non-organism pair of ticket 27."""
    schema = load_repo_preset("molbio")

    oligo = schema.kinds["oligo"]
    assert oligo.object is ObjectType.entity
    assert oligo.mixins == ["named_fields"]
    assert set(oligo.fields) == {
        "name",
        "description",
        "sequence",
        "direction",
        "target",
        "modification",
        "purification",
        "tm_c",
        "length_nt",
        "gc_pct",
    }
    assert oligo.fields["sequence"].type is FieldType.sequence
    assert oligo.fields["sequence"].unique is False  # the same primer may be re-ordered
    assert oligo.fields["direction"].values == ["fwd", "rev"]
    assert oligo.fields["target"].type is FieldType.string
    assert oligo.fields["tm_c"].type is FieldType.decimal
    length = oligo.fields["length_nt"]
    assert length.type is FieldType.computed and length.expr == "CHAR_LENGTH(sequence)"
    gc = oligo.fields["gc_pct"]
    assert gc.type is FieldType.computed
    assert "REPLACE(sequence, 'G', '')" in (gc.expr or "")
    assert "REPLACE(sequence, 'C', '')" in (gc.expr or "")
    assert (gc.decimal_precision, gc.decimal_scale) == (5, 2)
    assert oligo.description.strip().endswith("Adapted from BioManager (MIT).")

    stock = schema.kinds["oligo_stock"]
    assert stock.object is ObjectType.stock
    assert stock.entity_kinds == ["oligo"]
    # Spec 6: the tube's own status set is gone; every aliquot uses the fixed
    # set, so an oligo tube has the same four statuses as any other tube.
    assert schema.statuses_for("oligo_stock") == list(FIXED_STATUSES)
    assert set(stock.fields) == {"concentration_um", "solvent"}
    assert stock.description.strip().endswith("Adapted from BioManager (MIT).")


def test_bundled_sequence_fields_carry_the_iupac_patterns() -> None:
    """The three shipped sequence fields name exactly the bead's regexes."""
    proteins = load_repo_preset("proteins")
    nucleic = load_repo_preset("nucleic_acids")

    construct = proteins.kinds["protein_construct"]
    # Version 4: the construct's sequence is amino acids and carries its own
    # pattern; the shared (nucleotide) mixin is now loaded by ``plasmid`` only.
    assert construct.fields["sequence"].pattern == AMINO_ACID_PATTERN
    assert construct.fields["mature_sequence"].pattern == AMINO_ACID_PATTERN
    assert "sequence_fields" not in construct.mixins
    assert construct.fields["length_aa"].expr == "CHAR_LENGTH(sequence)"
    assert "length_bp" not in construct.fields
    assert "sequence_fields" in preset_document("proteins")["mixins"]
    assert nucleic.kinds["plasmid"].fields["sequence"].pattern == NUCLEOTIDE_PATTERN
    assert nucleic.kinds["plasmid"].fields["length_bp"].expr == "CHAR_LENGTH(sequence)"
    assert nucleic.kinds["oligo"].fields["sequence"].pattern == NUCLEOTIDE_PATTERN
    assert proteins.preset_versions["proteins"] == EXPECTED_VERSIONS["proteins"]
    assert nucleic.preset_versions["nucleic_acids"] == EXPECTED_VERSIONS["nucleic_acids"]


def test_iupac_patterns_validate_rows_in_a_new_ledger(ledger_factory) -> None:
    """Valid IUPAC codes pass the API; a non-alphabet letter is a UsageError."""
    ledger = ledger_factory(["molbio"], name="iupac")
    construct = ledger.entities.add(
        "protein_construct",
        name="c-iupac",
        values={
            "sequence": "ACGTURYKMSWBDHVN",
            "mature_sequence": "ACDEFGHIKLMNPQRSTVWYXBZUO*",
            "molecular_weight_da": 12345.67,
        },
    )
    ledger.entities.add(
        "plasmid",
        name="p-iupac",
        values={"sequence": "acgtn", "construct": construct["id"]},
    )
    oligo = ledger.entities.add(
        "oligo", name="o-iupac", values={"sequence": "acgtur ykms"}
    )
    # The app normalises before it checks the pattern: lowercase/whitespace is
    # stripped and uppercased, then matched in full.
    assert ledger.driver.query(
        "SELECT `sequence` FROM `entity_oligo` WHERE `id` = %s", (oligo["id"],)
    ) == [{"sequence": "ACGTURYKMS"}]
    assert ledger.check().passed

    with pytest.raises(UsageError, match="does not match the pattern"):
        ledger.entities.add(
            "protein_construct", name="c-bad", values={"sequence": "ACGT1"}
        )
    with pytest.raises(UsageError, match="does not match the pattern"):
        ledger.entities.add(
            "oligo", name="o-bad", values={"sequence": "ZACGT"}
        )
    with pytest.raises(UsageError, match="does not match the pattern"):
        ledger.entities.add(
            "protein_construct",
            name="c-bad-mature",
            values={"sequence": "ACGT", "mature_sequence": "MKW."},
        )
    with pytest.raises(UsageError, match="does not match the pattern"):
        ledger.entities.add(
            "plasmid", name="p-bad", values={"sequence": "ACGT1"}
        )


def test_molbio_rules_moved_to_the_part_owning_their_tables() -> None:
    """MB01-MB08 keep their ids and live with the table they query."""
    for part, rule_ids in PART_RULES.items():
        if not rule_ids:
            continue
        assert [rule["id"] for rule in preset_document(part)["rules"]] == list(
            rule_ids
        ), part
    # molbio itself carries no rules any more.
    assert "rules" not in preset_document("molbio")


def test_molbio_derives_construct_fields_from_zsqlab08() -> None:
    schema = load_repo_preset("molbio")

    construct = schema.kinds["protein_construct"]
    assert construct.object is ObjectType.entity
    assert construct.fields["sequence"].type is FieldType.sequence
    assert construct.fields["sequence"].unique
    assert construct.fields["length_aa"].type is FieldType.computed
    assert construct.fields["length_aa"].expr == "CHAR_LENGTH(sequence)"
    assert construct.fields["molecular_weight_da"].type is FieldType.decimal

    reduced = construct.fields["extinction_coefficient_reduced_0p1pct"]
    oxidized = construct.fields["extinction_coefficient_oxidized_0p1pct"]
    assert reduced.type is FieldType.computed
    assert oxidized.type is FieldType.computed
    assert "extinction_coefficient_reduced_m1cm1" in (reduced.expr or "")
    assert "extinction_coefficient_oxidized_m1cm1" in (oxidized.expr or "")
    assert "molecular_weight_da" in (reduced.expr or "")
    assert reduced.decimal_precision == 12 and reduced.decimal_scale == 8

    plasmid = schema.kinds["plasmid"]
    assert plasmid.fields["construct"].type is FieldType.ref
    assert plasmid.fields["construct"].to == "protein_construct"
    assert plasmid.fields["sequence"].type is FieldType.sequence
    assert plasmid.fields["backbone"].type is FieldType.string
    assert plasmid.fields["resistance"].values == ["amp", "kan", "cm", "spec", "tet"]

    strain = schema.kinds["bacterial_strain"]
    assert strain.object is ObjectType.entity
    assert set(strain.fields) >= {"name", "description", "genotype", "species"}

    # The eukaryotic kind: a stable/derived line is its own entity that
    # points at its parent line, and the loader accepts the self-reference.
    cell_line = schema.kinds["cell_line"]
    assert cell_line.object is ObjectType.entity
    assert cell_line.mixins == ["named_fields"]
    assert set(cell_line.fields) == {
        "name",
        "description",
        "species",
        "cell_type",
        "source",
        "genotype",
        "parental",
    }
    assert cell_line.fields["parental"].type is FieldType.ref
    assert cell_line.fields["parental"].to == "cell_line"


def test_molbio_stock_kinds_match_the_old_ledgers() -> None:
    schema = load_repo_preset("molbio")

    # Sugar in the name: neither "bacterial" nor "pellet" is a suffix of the
    # renamed kind, so a short name cannot be mistaken for the old table.
    bacterial = schema.kinds["bacterial_glycerol"]
    assert bacterial.object is ObjectType.stock
    assert bacterial.entity_kinds == ["plasmid", "bacterial_strain"]
    assert bacterial.fields["strain"].required
    # The tube property is a stock field now; molbio has no aliquot fields.
    glycerol = bacterial.fields["glycerol_pct"]
    assert glycerol.type is FieldType.decimal
    assert (glycerol.decimal_precision, glycerol.decimal_scale) == (5, 2)
    assert glycerol.default == 15

    assert schema.kinds["plasmid_solution"].entity_kinds == ["plasmid"]
    assert "concentration_ng_ul" in schema.kinds["plasmid_solution"].fields
    assert "prep_method" in schema.kinds["plasmid_solution"].fields

    assert schema.kinds["protein_solution"].entity_kinds == ["protein_construct"]
    assert "concentration_mg_ml" in schema.kinds["protein_solution"].fields
    assert "buffer" in schema.kinds["protein_solution"].fields
    assert "purification_id" in schema.kinds["protein_solution"].fields

    lyo = schema.kinds["protein_lyophilized"]
    assert lyo.object is ObjectType.stock
    assert lyo.entity_kinds == ["protein_construct"]
    assert set(lyo.fields) == {
        "original_protein_conc_mg_ml",
        "purification_id",
        "purity_pct",
        "formulation",
        "reconstitution_solvent",
        "lyophilized_on",
        "supplier",
        "catalog_no",
        "lot_no",
        "expires_on",
    }
    assert all(not field.required for field in lyo.fields.values())
    orig_conc = lyo.fields["original_protein_conc_mg_ml"]
    assert orig_conc.type is FieldType.decimal
    assert (orig_conc.decimal_precision, orig_conc.decimal_scale) == (10, 3)
    purity = lyo.fields["purity_pct"]
    assert purity.type is FieldType.decimal
    assert (purity.decimal_precision, purity.decimal_scale) == (5, 2)
    assert lyo.fields["lyophilized_on"].type is FieldType.date
    assert lyo.fields["expires_on"].type is FieldType.date
    # Dry mass per vial lives in the core aliquot quantity/unit (e.g. mg, ug).

    pellet = schema.kinds["bacterial_pellet"]
    assert pellet.entity_kinds == ["plasmid", "bacterial_strain"]
    assert {"culture_volume_ml", "od600", "induction"} <= set(pellet.fields)
    # Pellet volumes live in the core aliquot quantity, not in an extension table.

    vial = schema.kinds["cell_vial"]
    assert vial.object is ObjectType.stock
    assert vial.entity_kinds == ["cell_line"]
    assert set(vial.fields) == {
        "passage",
        "medium",
        "freezing_medium",
        "cells_per_vial",
        "dmso_pct",
        # Ticket 28 (cell_culture 2): BioManager's cell-line extras.
        "selection",
        "mycoplasma",
        "mycoplasma_tested_on",
    }
    assert vial.fields["dmso_pct"].default == 10
    assert vial.fields["mycoplasma"].default == "not_tested"

    cell_pellet = schema.kinds["cell_pellet"]
    assert cell_pellet.entity_kinds == ["cell_line", "plasmid"]
    assert set(cell_pellet.fields) == {
        "cell_count",
        "passage",
        "transfection",
        "harvested_on",
    }


def test_molbio_v3_fresh_init_has_every_kind_table_and_part_version(
    ledger_factory,
) -> None:
    """Verify bullet 1: ``tm init --preset molbio`` produces the v3 shape."""
    ledger = ledger_factory(["molbio"], name="molbio_tables", real_init=True)
    tables = table_names(ledger)
    for table in (
        "entity_protein_construct",
        "entity_bacterial_strain",
        "entity_cell_line",
        "stock_bacterial_glycerol",
        "stock_bacterial_pellet",
        "stock_cell_vial",
        "stock_cell_pellet",
        # Ticket 27: the new oligo pair and base v3's box kind.
        "entity_oligo",
        "stock_oligo_stock",
        "box_incubator",
        "v_entity_oligo",
        "v_stock_oligo_stock",
    ):
        assert table in tables, table
    for gone in (
        "aliquot_bacterial",
        "entity_construct",
        "entity_strain",
        "stock_bacterial",
        "stock_pellet",
    ):
        assert gone not in tables, gone
    # An aliquot is a generic tube: no per-stock-kind extension tables.
    assert {name for name in tables if name.startswith("aliquot_")} == {
        "aliquot_event"
    }

    columns = {
        str(row["name"])
        for row in ledger.driver.query(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_schema = DATABASE() "
            "AND table_name = 'stock_bacterial_glycerol'"
        )
    }
    assert {"strain", "medium", "batch", "glycerol_pct"} <= columns
    construct_columns = {
        str(row["name"])
        for row in ledger.driver.query(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_schema = DATABASE() "
            "AND table_name = 'entity_protein_construct'"
        )
    }
    assert {
        "length_aa",
        "extinction_coefficient_reduced_0p1pct",
        "extinction_coefficient_oxidized_0p1pct",
        "sequence_sha256",
    } <= construct_columns

    # ``preset_versions`` records the bundle and every part's version.
    assert json.loads(ledger.meta["preset_versions"]) == MOLBIO_VERSIONS
    assert set(ledger.schema.kinds) == EXPECTED_KINDS["molbio"]
    # The molbio v2 kind tables plus oligo/oligo_stock/incubator, and ticket
    # 28's cell_biosample (cell_culture 2).
    kind_tables = {
        f"{kind.object.value}_{name}" for name, kind in ledger.schema.kinds.items()
    }
    assert kind_tables <= tables

    # The generated tests come from v3 and hold on the fresh ledger.
    report = ledger.check()
    assert report.passed, [result.name for result in report.failures]
    assert {"rule_MB01", "rule_MB02", "rule_MB05"} <= {
        result.name for result in report.results
    }
    checked = CliRunner().invoke(
        app,
        [
            "--ledger",
            str(ledger.path),
            "check",
        ],
    )
    assert checked.exit_code == 0, checked.output
    assert "FAIL" not in checked.output
    assert "OK:" in checked.output


def test_molbio_cell_line_parental_self_reference_is_usable(
    ledger_factory,
) -> None:
    """``cell_line.parental`` is a self-ref: the loader and the FK accept it."""
    ledger = ledger_factory(["molbio"], name="molbio_cell_line")
    parent = ledger.entities.add(
        "cell_line",
        name="HEK293T",
        values={"species": "Homo sapiens", "cell_type": "epithelial"},
    )
    child = ledger.entities.add(
        "cell_line",
        name="HEK293T-EGFR",
        values={"parental": parent["id"], "genotype": "EGFR overexpression"},
    )
    links = {
        row["id"]: row["parental"]
        for row in ledger.driver.query(
            "SELECT `id`, `parental` FROM `entity_cell_line`"
        )
    }
    assert links == {parent["id"]: None, child["id"]: parent["id"]}

    ledger.boxes.add("freezer", "CRYO")
    voucher = ledger.stocks.add(
        "cell_vial",
        entity=child["id"],
        values={
            "passage": 7,
            "medium": "DMEM + 10% FBS",
            "freezing_medium": "90% FBS + 10% DMSO",
            "cells_per_vial": 1_000_000,
            "dmso_pct": 10,
        },
        aliquots=1,
        box="CRYO",
        quantity=1,
        unit="vial",
    )
    row = ledger.driver.query(
        "SELECT `passage`, `dmso_pct`, `cells_per_vial` "
        "FROM `stock_cell_vial` WHERE `id` = %s",
        (voucher["id"],),
    )[0]
    assert (row["passage"], float(row["dmso_pct"]), row["cells_per_vial"]) == (
        7,
        10.0,
        1_000_000,
    )
    report = ledger.check()
    assert report.passed, [result.name for result in report.failures]


def test_protein_lyophilized_mass_aliquots_lineage_and_rules(
    ledger_factory,
) -> None:
    """``protein_lyophilized`` supports mass aliquots, lineage, and MB06-MB08."""
    ledger = ledger_factory(["proteins"], name="protein_lyo")
    construct = ledger.entities.add(
        "protein_construct",
        name="GFP-His6",
        values={"sequence": "MSKGEELFTG", "molecular_weight_da": 27000.0},
    )
    ledger.boxes.add("freezer", "M80")

    # 1. Liquid solution -> lyophilized powder (--parent) with mg aliquots.
    prep = ledger.stocks.add(
        "protein_solution",
        entity=construct["id"],
        values={
            "concentration_mg_ml": "2.500",
            "buffer": "PBS pH 7.4, 5% trehalose",
            "purification_id": "PUR-042",
            "purity_pct": "96.50",
        },
        aliquots=1,
        box="M80",
        quantity=500,
        unit="uL",
    )
    lyo = ledger.stocks.add(
        "protein_lyophilized",
        entity=construct["id"],
        parent=prep["id"],
        values={
            "original_protein_conc_mg_ml": "2.500",
            "purification_id": "PUR-042",
            "purity_pct": "96.50",
            "formulation": "PBS pH 7.4, 5% trehalose",
            "reconstitution_solvent": "ddH2O",
            "lyophilized_on": "2026-04-01",
            "expires_on": "2028-04-01",
        },
        aliquots=2,
        box="M80",
        quantity=5,
        unit="mg",
    )
    # Also verify a commercial powder stock with ug aliquots and no in-house fields.
    commercial = ledger.stocks.add(
        "protein_lyophilized",
        entity=construct["id"],
        values={
            "supplier": "Acme Biotech",
            "catalog_no": "AC-1001",
            "lot_no": "L2026A",
            "reconstitution_solvent": "20 mM Tris pH 8.0",
            "expires_on": "2027-12-31",
        },
        aliquots=1,
        box="M80",
        quantity=100,
        unit="ug",
    )

    view_rows = {
        row["id"]: row
        for row in ledger.driver.query(
            "SELECT `id`, `parent_stock_id`, `quantity_in_stock`, `unit`, "
            "`original_protein_conc_mg_ml`, `supplier` "
            "FROM `v_stock_protein_lyophilized`"
        )
    }
    assert view_rows[lyo["id"]]["parent_stock_id"] == prep["id"]
    assert float(view_rows[lyo["id"]]["quantity_in_stock"]) == pytest.approx(10.0)
    assert view_rows[lyo["id"]]["unit"] == "mg"
    assert float(view_rows[lyo["id"]]["original_protein_conc_mg_ml"]) == pytest.approx(2.5)
    assert float(view_rows[commercial["id"]]["quantity_in_stock"]) == pytest.approx(100.0)
    assert view_rows[commercial["id"]]["unit"] == "ug"
    assert view_rows[commercial["id"]]["supplier"] == "Acme Biotech"

    # 2. Reconstitute one lyophilized vial into a new protein_solution (--source-aliquot)
    #    and deplete the powder vial via aliquots.use.
    vial_id = lyo["aliquots"][0]
    reconstituted = ledger.stocks.add(
        "protein_solution",
        entity=construct["id"],
        parent=lyo["id"],
        source_aliquot=vial_id,
        values={"concentration_mg_ml": "2.500", "buffer": "PBS pH 7.4, 5% trehalose"},
        aliquots=1,
        box="M80",
        quantity=2000,
        unit="uL",
    )
    reconst_row = ledger.driver.query(
        "SELECT `parent_stock_id`, `source_aliquot_id` FROM `stock` WHERE `id` = %s",
        (reconstituted["id"],),
    )[0]
    assert reconst_row == {
        "parent_stock_id": lyo["id"],
        "source_aliquot_id": vial_id,
    }
    ledger.aliquots.use(vial_id, 5, "mg", message="reconstituted in 2 mL ddH2O")
    assert ledger.aliquots.show(vial_id)["status"] == "consumed"

    report = ledger.check()
    assert report.passed, [result.name for result in report.failures]
    assert {"rule_MB06", "rule_MB07", "rule_MB08"} <= {
        result.name for result in report.results
    }

    # 3. MB06, MB07, MB08 fail on invalid values.
    bad_purity_low = ledger.stocks.add(
        "protein_lyophilized",
        entity=construct["id"],
        values={"purity_pct": "0"},
        aliquots=1,
        box="M80",
        quantity=1,
        unit="mg",
    )
    bad_purity_high = ledger.stocks.add(
        "protein_lyophilized",
        entity=construct["id"],
        values={"purity_pct": "105.00"},
        aliquots=1,
        box="M80",
        quantity=1,
        unit="mg",
    )
    bad_dates = ledger.stocks.add(
        "protein_lyophilized",
        entity=construct["id"],
        values={"lyophilized_on": "2026-05-01", "expires_on": "2026-04-01"},
        aliquots=1,
        box="M80",
        quantity=1,
        unit="mg",
    )
    bad_conc = ledger.stocks.add(
        "protein_lyophilized",
        entity=construct["id"],
        values={"original_protein_conc_mg_ml": "-1.000"},
        aliquots=1,
        box="M80",
        quantity=1,
        unit="mg",
    )
    assert bad_purity_low["id"] and bad_purity_high["id"]
    assert bad_dates["id"] and bad_conc["id"]

    failed = ledger.check()
    assert not failed.passed
    failed_names = {result.name for result in failed.failures}
    assert {"rule_MB06", "rule_MB07", "rule_MB08"} <= failed_names


pytestmark = pytest.mark.embedded
