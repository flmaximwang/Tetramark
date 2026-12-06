"""The repository presets (tickets 07, 20): loading, copying, rules and a walkthrough.

Presets live in the repository's ``presets/`` directory and ``tm init`` copies
them (and their include closure) into each ledger.  Like the rest of the suite
these tests run against a real ``dolt`` binary and a workspace whose Dolt/Git
configuration lives under ``tmp_path``.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from tetramark.cli.app import app

from tetramark.core.ledger import init_ledger, open as open_ledger
from tetramark.errors import LedgerError, UsageError
from tetramark.schema.ddl import slot_rows
from tetramark.schema.loader import (
    PresetFile,
    expand_presets,
    list_presets,
    load_ledger_schema,
    load_preset,
    load_schema,
    preset_copy_files,
    resolve_preset_spec,
)
from tetramark.schema.model import (
    FIXED_STATUS_SET,
    FIXED_STATUSES,
    FieldType,
    GeometryType,
    LedgerConfig,
    ObjectType,
    SchemaError,
    StatusModel,
)

from conftest import FACTORY_AUTHOR, PRESETS, REPO_PRESETS

BUNDLED = ("base", "molbio", "library", "cellbio", "angenet")

#: The parts; each includes the ones it references and no bundle.  ``biosamples``
#: names the organism line kinds of ticket 29's parts, so it cannot be loaded on
#: its own yet (``cell_biosample`` in ``cell_culture`` is the cell-side half);
#: ticket 28 records that choice in ``presets/README.md``.
PARTS = (
    "nucleic_acids",
    "bacteria",
    "proteins",
    "cell_culture",
    "immuno",
    "viral_vectors",
    "biosamples",
    # Ticket 29's organism parts: each includes base and owns one organism's
    # line, stock and box kinds.
    "drosophila",
    "c_elegans",
    "zebrafish",
    "mouse",
)

#: The parts whose ``include:`` closure loads without any organism part.
LOADABLE_PARTS = tuple(part for part in PARTS if part != "biosamples")

#: Current preset versions.  Tetramark-epn.4 dropped the status vocabulary from
#: every part that declared one, so those parts are one version further on:
#: base 6 (the slotless shelf/freezer/drawer capacity removal of v6, the
#: grid96 -> grid8x12 rename of v4 plus the spec-6 status change),
#: library 3, nucleic_acids 3, proteins 5 (v5 adds protein_lyophilized +
#: MB06-MB08), cell_culture 3, bacteria 2, immuno 2,
#: viral_vectors 2, biosamples 2, drosophila 2, c_elegans 2, zebrafish 2 and
#: mouse 2.  The bundles keep their versions (molbio 3, a bundle of parts,
#: ticket 27; cellbio 1, ticket 28; angenet 1) because their ``include:`` lists
#: did not change.
EXPECTED_VERSIONS = {
    "base": 6,
    "molbio": 3,
    "library": 3,
    "cellbio": 1,
    "nucleic_acids": 3,
    "bacteria": 2,
    "proteins": 5,
    "cell_culture": 3,
    "immuno": 2,
    "viral_vectors": 2,
    "biosamples": 2,
    "drosophila": 2,
    "c_elegans": 2,
    "zebrafish": 2,
    "mouse": 2,
    "angenet": 1,
}

#: The kinds ``base`` owns (v4 renames ``grid96`` to ``grid8x12``).
BASE_KINDS = {
    "item",
    "lot",
    "grid9x9",
    "grid8x12",
    "rack",
    "shelf",
    "freezer",
    "drawer",
    "incubator",
}

PROTEIN_KINDS = {"protein_construct", "protein_prep", "protein_lyophilized"}
NUCLEIC_KINDS = {
    "plasmid",
    "plasmid_prep",
    "oligo",
    "oligo_stock",
}
BACTERIA_KINDS = {"bacterial_strain", "bacterial_glycerol", "bacterial_pellet"}
CELL_KINDS = {"cell_line", "cell_vial", "cell_pellet", "cell_biosample"}
IMMUNO_KINDS = {"antibody", "antibody_lot"}
VIRAL_KINDS = {"virus", "virus_prep"}
ANIMAL_BIOSAMPLE_KINDS = {"animal_biosample"}

#: Ticket 29's organism parts: the line entity, its living/frozen stocks and
#: (mouse) the cage box kind.  ``cage`` lives in ``mouse``, not in base.
DROSOPHILA_KINDS = {"fly_line", "fly_culture"}
C_ELEGANS_KINDS = {"worm_strain", "worm_culture", "worm_cryo"}
ZEBRAFISH_KINDS = {
    "fish_line",
    "fish_group",
    "fish_clutch",
    "fish_sperm_cryo",
}
MOUSE_KINDS = {
    "mouse_strain",
    "mouse_cohort",
    "mouse_sperm_cryo",
    "mouse_embryo_cryo",
    "cage",
}
ORGANISM_KINDS = (
    DROSOPHILA_KINDS | C_ELEGANS_KINDS | ZEBRAFISH_KINDS | MOUSE_KINDS
)

EXPECTED_KINDS = {
    "base": BASE_KINDS,
    "molbio": BASE_KINDS
    | PROTEIN_KINDS
    | NUCLEIC_KINDS
    | BACTERIA_KINDS
    | CELL_KINDS,
    "cellbio": BASE_KINDS
    | PROTEIN_KINDS
    | NUCLEIC_KINDS
    | CELL_KINDS
    | IMMUNO_KINDS
    | VIRAL_KINDS,
    "library": BASE_KINDS | {"book", "copy"},
    # Ticket 29: a bundle over base, nucleic_acids (+ proteins), biosamples and
    # the four organism parts; no cell kinds.
    "angenet": BASE_KINDS
    | PROTEIN_KINDS
    | NUCLEIC_KINDS
    | ANIMAL_BIOSAMPLE_KINDS
    | ORGANISM_KINDS,
}

#: What every part loads (its own kinds plus the includes it reaches).
PART_KINDS = {
    "proteins": BASE_KINDS | PROTEIN_KINDS,
    "nucleic_acids": BASE_KINDS | PROTEIN_KINDS | NUCLEIC_KINDS,
    "bacteria": BASE_KINDS
    | PROTEIN_KINDS
    | NUCLEIC_KINDS
    | BACTERIA_KINDS,
    "cell_culture": BASE_KINDS | PROTEIN_KINDS | NUCLEIC_KINDS | CELL_KINDS,
    "immuno": BASE_KINDS | IMMUNO_KINDS,
    "viral_vectors": BASE_KINDS | PROTEIN_KINDS | NUCLEIC_KINDS | VIRAL_KINDS,
    # Loaded together with the organism parts that own its entity kinds.
    "biosamples": BASE_KINDS | ANIMAL_BIOSAMPLE_KINDS,
    "drosophila": BASE_KINDS | DROSOPHILA_KINDS,
    "c_elegans": BASE_KINDS | C_ELEGANS_KINDS,
    "zebrafish": BASE_KINDS | ZEBRAFISH_KINDS,
    "mouse": BASE_KINDS | MOUSE_KINDS,
}

#: ``preset_versions`` a ``--preset molbio`` ledger records (loader order).
MOLBIO_VERSIONS = {
    "base": 6,
    "proteins": 5,
    "nucleic_acids": 3,
    "bacteria": 2,
    "cell_culture": 3,
    "molbio": 3,
}

#: ``preset_versions`` a ``--preset cellbio`` ledger records (loader order).
CELLBIO_VERSIONS = {
    "base": 6,
    "proteins": 5,
    "nucleic_acids": 3,
    "cell_culture": 3,
    "immuno": 2,
    "viral_vectors": 2,
    "cellbio": 1,
}


def repo_preset(name: str) -> Path:
    return REPO_PRESETS / f"{name}.yaml"


def load_repo_preset(name: str):
    return load_schema(LedgerConfig(name="preset_test", presets=[str(repo_preset(name))]))


def read_tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def commit_count(ledger) -> int:
    return int(ledger.driver.query("SELECT COUNT(*) AS n FROM dolt_log")[0]["n"])


def table_names(ledger) -> set[str]:
    rows = ledger.driver.query(
        "SELECT table_name AS name FROM information_schema.tables "
        "WHERE table_schema = DATABASE()"
    )
    return {str(row["name"]) for row in rows}


# ---------------------------------------------------------------------------
# Discovery and shape
# ---------------------------------------------------------------------------


def test_bundled_presets_and_parts_are_discoverable_in_the_repo() -> None:
    assert set(list_presets(REPO_PRESETS)) == set(EXPECTED_VERSIONS)


def test_presets_are_repo_files_not_package_data() -> None:
    for name in (*BUNDLED, *PARTS):
        assert repo_preset(name).is_file(), name
        document = yaml.safe_load(repo_preset(name).read_text(encoding="utf-8"))
        assert document["version"] == EXPECTED_VERSIONS[name], name
        assert document["preset"] == name

    assert not (REPO_PRESETS / "base").exists()
    package_root = (
        Path(__file__).resolve().parents[1] / "src" / "tetramark"
    )
    assert not (package_root / "presets").exists()
    assert importlib.util.find_spec("tetramark.presets") is None


def test_repo_molbio_resolves_its_include_chain() -> None:
    preset = load_preset(str(repo_preset("molbio")))
    assert preset.preset == "molbio"
    # A bundle has no kinds of its own: "item" comes from base and "plasmid"
    # from nucleic_acids, both through the include chain.
    assert {"item", "plasmid", "oligo", "incubator"} <= set(preset.kinds)
    assert preset.include == []


def test_molbio_is_a_bundle_of_parts_with_no_content_of_its_own() -> None:
    """Ticket 27: ``molbio`` keeps its name for existing ledgers, as a bundle."""
    document = yaml.safe_load(repo_preset("molbio").read_text(encoding="utf-8"))
    assert document["preset"] == "molbio"
    assert document["version"] == 3
    assert document["include"] == [
        "base",
        "nucleic_acids",
        "bacteria",
        "proteins",
        "cell_culture",
    ]
    for key in ("kinds", "mixins", "rules", "status_sets"):
        assert key not in document, key
    # Every part is a flat file in presets/, never a directory.
    for part in PARTS:
        assert repo_preset(part).is_file(), part
        assert not (REPO_PRESETS / part).exists(), part


def test_parts_include_only_parts_never_a_bundle() -> None:
    """The include graph: nucleic_acids pulls proteins; no part includes molbio."""
    expected = {
        "proteins": ["base"],
        "nucleic_acids": ["base", "proteins"],
        "bacteria": ["base", "nucleic_acids"],
        "cell_culture": ["base", "nucleic_acids"],
        "immuno": ["base"],
        "viral_vectors": ["base", "nucleic_acids"],
        # ``biosamples`` reaches only base: it is loaded with the organism
        # parts angenet lists (they own the entity kinds it names), never alone.
        "biosamples": ["base"],
        # Ticket 29: each organism part references only base (named_fields and
        # the status sets); the dam/sire refs name the core aliquot table.
        "drosophila": ["base"],
        "c_elegans": ["base"],
        "zebrafish": ["base"],
        "mouse": ["base"],
    }
    for part, include in expected.items():
        document = yaml.safe_load(repo_preset(part).read_text(encoding="utf-8"))
        assert document["include"] == include, part
        for name in document["include"]:
            assert name not in ("molbio", "library", "cellbio", "angenet"), (part, name)
    # The part that owns ``protein_construct`` supplies the shared mixin,
    # because it is the deepest part plasmid (via nucleic_acids) also loads.
    proteins = yaml.safe_load(repo_preset("proteins").read_text(encoding="utf-8"))
    assert "sequence_fields" in proteins["mixins"]


@pytest.mark.parametrize("name", BUNDLED)
def test_preset_loads_with_expected_kinds_and_rules(name: str) -> None:
    schema = load_repo_preset(name)

    assert set(schema.kinds) == EXPECTED_KINDS[name]
    assert schema.preset_versions[name] == EXPECTED_VERSIONS[name]
    # A bundle owns no kinds or rules of its own; its parts do.
    if name != "base":
        assert schema.preset_versions["base"] == 6
    if name in ("molbio", "cellbio", "angenet"):
        document = yaml.safe_load(repo_preset(name).read_text(encoding="utf-8"))
        for key in ("kinds", "mixins", "rules", "status_sets"):
            assert key not in document, (name, key)
    if name == "molbio":
        # No rule may be lost in the split: the molbio rules keep their
        # ids, wherever they now live (v5 of proteins adds MB06-MB08).
        assert {rule.id for rule in schema.rules} >= {
            "MB01",
            "MB02",
            "MB03",
            "MB04",
            "MB05",
            "MB06",
            "MB07",
            "MB08",
        }
    elif name == "cellbio":
        # Ticket 28: the cellbio rules keep their ids in the part that owns
        # their table, and the shared molbio rules come along.
        assert {rule.id for rule in schema.rules} >= {
            "MB01",
            "MB05",
            "IMM01",
            "VIR01",
        }
    elif name == "angenet":
        # Ticket 29: a bundle again, so every rule comes from base or
        # nucleic_acids; the organism parts add no validation rules of their own.
        assert {rule.id for rule in schema.rules} >= {"BASE01", "MB01"}
        for part in ("drosophila", "c_elegans", "zebrafish", "mouse"):
            document = yaml.safe_load(repo_preset(part).read_text(encoding="utf-8"))
            assert "rules" not in document, part
    else:
        own_prefix = {"base": "BASE", "library": "LIB"}[name]
        own_rules = [rule for rule in schema.rules if rule.id.startswith(own_prefix)]
        assert 2 <= len(own_rules) <= 5
        assert {rule.severity.value for rule in own_rules} == {"fail", "info"}
    assert all(rule.sql.strip().upper().startswith("SELECT") for rule in schema.rules)


@pytest.mark.parametrize("name", LOADABLE_PARTS)
def test_part_loads_with_its_kinds_version_and_owner_rules(name: str) -> None:
    schema = load_repo_preset(name)

    assert set(schema.kinds) == PART_KINDS[name]
    assert schema.preset_versions[name] == EXPECTED_VERSIONS[name]
    assert schema.preset_versions["base"] == 6
    assert all(rule.sql.strip().upper().startswith("SELECT") for rule in schema.rules)
    # Each part's description says what it covers and which bundles include it.
    document = yaml.safe_load(repo_preset(name).read_text(encoding="utf-8"))
    description = document["description"]
    assert "Included by the" in description
    assert description.strip().endswith("Adapted from BioManager (MIT).")


def test_no_shipped_preset_declares_a_status_vocabulary() -> None:
    """Spec 6: the repository presets are the fixed model, with no exceptions.

    A preset that still carried a ``status_sets:`` block or a ``statuses:``
    key would put the whole closure back into the legacy model, so none of
    them may.
    """
    for name in EXPECTED_VERSIONS:
        document = yaml.safe_load(repo_preset(name).read_text(encoding="utf-8"))
        assert "status_sets" not in document, name
        for kind_name, kind in (document.get("kinds") or {}).items():
            assert "statuses" not in kind, (name, kind_name)

    # ... and the closure of every bundle loads with the fixed model.
    for name in BUNDLED:
        schema = load_repo_preset(name)
        assert schema.status_model is StatusModel.fixed, name
        assert schema.status_sets == {}, name
        for kind_name, kind in schema.kinds.items():
            if kind.object is ObjectType.stock:
                assert schema.status_set(kind_name) is FIXED_STATUS_SET, kind_name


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


#: Ticket rq9: the bundled sequence fields validate their IUPAC alphabet.
NUCLEOTIDE_PATTERN = "[ACGTURYKMSWBDHVN]+"
AMINO_ACID_PATTERN = "[ACDEFGHIKLMNPQRSTVWYXBZUO*]+"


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
    assert "sequence_fields" in yaml.safe_load(
        repo_preset("proteins").read_text(encoding="utf-8")
    )["mixins"]
    assert nucleic.kinds["plasmid"].fields["sequence"].pattern == NUCLEOTIDE_PATTERN
    assert nucleic.kinds["plasmid"].fields["length_bp"].expr == "CHAR_LENGTH(sequence)"
    assert nucleic.kinds["oligo"].fields["sequence"].pattern == NUCLEOTIDE_PATTERN
    assert proteins.preset_versions["proteins"] == 5
    assert nucleic.preset_versions["nucleic_acids"] == 3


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
    owned = {
        "nucleic_acids": ["MB01"],
        "bacteria": ["MB02"],
        "proteins": ["MB03", "MB04", "MB06", "MB07", "MB08"],
        "cell_culture": ["MB05"],
    }
    for part, rule_ids in owned.items():
        document = yaml.safe_load(repo_preset(part).read_text(encoding="utf-8"))
        assert [rule["id"] for rule in document["rules"]] == rule_ids, part
    # molbio itself carries no rules any more.
    assert "rules" not in yaml.safe_load(
        repo_preset("molbio").read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("name", BUNDLED)
def test_every_kind_and_field_has_a_description(name: str) -> None:
    schema = load_repo_preset(name)
    for kind_name, kind in schema.kinds.items():
        assert kind.description and kind.description.strip(), kind_name
        for field_name, field in kind.fields.items():
                assert field.description and field.description.strip(), (
                    kind_name,
                    field_name,
                )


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

    assert schema.kinds["plasmid_prep"].entity_kinds == ["plasmid"]
    assert "concentration_ng_ul" in schema.kinds["plasmid_prep"].fields
    assert "prep_method" in schema.kinds["plasmid_prep"].fields

    assert schema.kinds["protein_prep"].entity_kinds == ["protein_construct"]
    assert "concentration_mg_ml" in schema.kinds["protein_prep"].fields
    assert "buffer" in schema.kinds["protein_prep"].fields
    assert "purification_id" in schema.kinds["protein_prep"].fields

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
# Init against real Dolt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", BUNDLED)
def test_preset_inits_a_ledger_and_its_rules_hold(
    ledger_factory, name: str
) -> None:
    # This test asserts what init itself produces for each bundled preset, so
    # it deliberately opts out of the session templates.
    ledger = ledger_factory([name], name=f"preset_{name}", real_init=True)
    schema = ledger.schema

    assert set(schema.kinds) == EXPECTED_KINDS[name]
    assert ledger.meta["fingerprint"] == schema.fingerprint()
    versions = json.loads(ledger.meta["preset_versions"])
    assert versions[name] == EXPECTED_VERSIONS[name]

    tables = table_names(ledger)
    expected: set[str] = set()
    for kind_name, kind in schema.kinds.items():
        expected.add(f"{kind.object.value}_{kind_name}")
        # Spec 5: box kinds have no v_box_<kind> view; each box gets its own.
        if kind.object.value != "box":
            expected.add(f"v_{kind.object.value}_{kind_name}")
    missing = expected - tables
    assert not missing, f"missing generated objects: {sorted(missing)}"

    # Dolt init made one commit; tm init made exactly one more.
    assert commit_count(ledger) == 2
    assert ledger.driver.query("SELECT * FROM dolt_status") == []

    # Every repo-preset rule is valid SQL and holds on the empty ledger.
    for rule in schema.rules:
        rows = ledger.driver.query(rule.sql)
        assert rows, rule.id
        value = next(iter(rows[0].values()))
        assert rule.expect.kind == "single_value", rule.id
        assert int(value) == rule.expect.value, rule.id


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

    # 1. Liquid prep -> lyophilized powder (--parent) with mg aliquots.
    prep = ledger.stocks.add(
        "protein_prep",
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

    # 2. Reconstitute one lyophilized vial into a new protein_prep (--source-aliquot)
    #    and deplete the powder vial via aliquots.use.
    vial_id = lyo["aliquots"][0]
    reconstituted = ledger.stocks.add(
        "protein_prep",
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
# ---------------------------------------------------------------------------
# Ticket 20/P8: presets are copied into the ledger, which resolves only its copy
# ---------------------------------------------------------------------------


def preset_env(dolt_env: dict[str, str], directory: Path) -> dict[str, str]:
    """The isolated env with bare preset names resolving from ``directory`` (P8)."""
    return {**dolt_env, "TETRAMARK_PRESETS_DIR": str(directory)}


def test_init_name_copies_the_closure_byte_identical_and_reopens_without_source(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """``tm init --preset molbio`` copies the bundle + every part, byte for byte."""
    source = tmp_path / "presets-src"
    shutil.copytree(REPO_PRESETS, source)
    ledger_path = tmp_path / "data" / "copied"

    ledger = init_ledger(
        ledger_path,
        None,
        ["molbio"],
        author=FACTORY_AUTHOR,
        env=preset_env(dolt_env, source),
    )
    copies = ledger.path / "presets"
    for name in MOLBIO_VERSIONS:
        assert (copies / f"{name}.yaml").read_bytes() == (
            source / f"{name}.yaml"
        ).read_bytes(), name
    fingerprint = ledger.fingerprint
    assert ledger.schema.preset_versions == MOLBIO_VERSIONS
    assert yaml.safe_load((ledger.path / "ledger.yaml").read_text())["presets"] == [
        "molbio"
    ]
    ledger.close()

    # The ledger is self-contained: deleting the source directory changes nothing.
    shutil.rmtree(source)
    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert reopened.fingerprint == fingerprint
        assert {"plasmid", "oligo", "item"} <= set(reopened.schema.kinds)
        assert reopened.schema.preset_versions == MOLBIO_VERSIONS
    finally:
        reopened.close()


def test_molbio_and_cellbio_share_parts_once(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """Ticket 28 verify bullet: ``presets: [molbio, cellbio]`` loads.

    Two bundles listing the same part must load it once: no duplicate kind and
    no duplicate status-set error, one flat copy per part in the ledger, and
    the union of both bundles' kinds (cellbio adds immuno and viral_vectors;
    molbio adds bacteria).
    """
    source = tmp_path / "presets-src"
    shutil.copytree(REPO_PRESETS, source)
    ledger_path = tmp_path / "data" / "shared"

    ledger = init_ledger(
        ledger_path,
        None,
        ["molbio", "cellbio"],
        author=FACTORY_AUTHOR,
        env=preset_env(dolt_env, source),
    )
    try:
        # The shared parts appear once: the kind set is the union, not a
        # duplicate-kind error.
        assert set(ledger.schema.kinds) == (
            EXPECTED_KINDS["molbio"] | EXPECTED_KINDS["cellbio"]
        )
        assert ledger.schema.preset_versions == {
            **MOLBIO_VERSIONS,
            **CELLBIO_VERSIONS,
        }
        copies = ledger.path / "presets"
        assert sorted(item.name for item in copies.iterdir()) == [
            "bacteria.yaml",
            "base.yaml",
            "cell_culture.yaml",
            "cellbio.yaml",
            "immuno.yaml",
            "molbio.yaml",
            "nucleic_acids.yaml",
            "proteins.yaml",
            "viral_vectors.yaml",
        ]
        assert ledger.check().passed
        fingerprint = ledger.fingerprint
    finally:
        ledger.close()

    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert reopened.fingerprint == fingerprint
        assert set(reopened.schema.kinds) == (
            EXPECTED_KINDS["molbio"] | EXPECTED_KINDS["cellbio"]
        )
    finally:
        reopened.close()


def test_init_path_needs_no_presets_dir_and_copies_its_includes(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """A custom preset path works without a preset directory; includes are copied."""
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    shutil.copyfile(REPO_PRESETS / "base.yaml", custom_dir / "base.yaml")
    (custom_dir / "custom.yaml").write_text(
        """preset: custom
version: 1
description: A custom test preset.
include: [base]
kinds:
  widget:
    object: entity
    fields:
      size: {type: int}
""",
        encoding="utf-8",
    )
    ledger_path = tmp_path / "data" / "customled"

    ledger = init_ledger(
        ledger_path,
        None,
        [custom_dir / "custom.yaml"],
        author=FACTORY_AUTHOR,
        env=dolt_env,
    )
    try:
        copies = ledger.path / "presets"
        assert (copies / "custom.yaml").read_bytes() == (
            custom_dir / "custom.yaml"
        ).read_bytes()
        assert (copies / "base.yaml").read_bytes() == (
            custom_dir / "base.yaml"
        ).read_bytes()
        assert yaml.safe_load((ledger.path / "ledger.yaml").read_text())["presets"] == [
            "custom"
        ]
        assert "widget" in ledger.schema.kinds and "item" in ledger.schema.kinds
        fingerprint = ledger.fingerprint
    finally:
        ledger.close()

    shutil.rmtree(custom_dir)
    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert reopened.fingerprint == fingerprint
        assert reopened.schema.preset_versions == {"base": 6, "custom": 1}
    finally:
        reopened.close()


def test_init_copies_a_directory_preset_with_its_kinds_and_rules(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    ledger_path = tmp_path / "data" / "dirled"
    ledger = init_ledger(
        ledger_path,
        None,
        [PRESETS / "extras"],
        author=FACTORY_AUTHOR,
        env=dolt_env,
    )
    try:
        copies = ledger.path / "presets"
        assert (copies / "extras" / "preset.yaml").read_bytes() == (
            PRESETS / "extras" / "preset.yaml"
        ).read_bytes()
        assert (copies / "extras" / "kinds" / "more.yaml").is_file()
        assert (copies / "extras" / "rules" / "more.yaml").is_file()
        # The included directory preset is copied too.
        assert (copies / "base" / "preset.yaml").is_file()
        assert {"local_entity", "extra_box", "item"} <= set(ledger.schema.kinds)
        fingerprint = ledger.fingerprint
        # ``extras`` includes the tests/data base fixture, still version 2.
        assert ledger.schema.preset_versions == {"base": 2, "extras": 1}
    finally:
        ledger.close()

    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert reopened.fingerprint == fingerprint
        assert {"local_entity", "extra_box"} <= set(reopened.schema.kinds)
    finally:
        reopened.close()


def test_open_names_the_expected_file_when_the_ledger_copy_is_missing(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    ledger_path = tmp_path / "data" / "deleted"
    ledger = init_ledger(
        ledger_path, None, ["molbio"], author=FACTORY_AUTHOR, env=dolt_env
    )
    ledger.close()

    (ledger.path / "presets" / "molbio.yaml").unlink()
    with pytest.raises(SchemaError) as caught:
        open_ledger(ledger_path, env=dolt_env)
    message = str(caught.value)
    assert "presets/molbio.yaml" in message
    assert "migration/" in message
    assert "manual copy" in message
    # The env dir / bundled presets are not a fallback.
    assert "never from a search path" in message


def test_changing_the_source_preset_after_init_does_not_change_the_ledger(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    source = tmp_path / "presets-src"
    shutil.copytree(REPO_PRESETS, source)
    ledger_path = tmp_path / "data" / "frozen"
    ledger = init_ledger(
        ledger_path,
        None,
        ["molbio"],
        author=FACTORY_AUTHOR,
        env=preset_env(dolt_env, source),
    )
    fingerprint = ledger.fingerprint
    ledger.close()

    # Changing the source part after init must not change the ledger's copy.
    part = source / "nucleic_acids.yaml"
    document = yaml.safe_load(part.read_text(encoding="utf-8"))
    document["kinds"]["late_entity"] = {"object": "entity"}
    part.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert "late_entity" not in reopened.schema.kinds
        assert reopened.fingerprint == fingerprint
        assert reopened.check_fingerprint(warn=False)
    finally:
        reopened.close()


def test_init_bare_name_without_any_preset_directory_is_a_usage_error(
    tmp_path: Path, dolt_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """P8: no env dir and no bundled presets is one clear usage error."""
    monkeypatch.setattr(
        "tetramark.core.ledger.default_presets_dir",
        lambda *, env=None: None,
    )
    target = tmp_path / "data" / "nokey"
    with pytest.raises(UsageError, match="TETRAMARK_PRESETS_DIR"):
        init_ledger(target, None, ["molbio"], author=FACTORY_AUTHOR, env=dolt_env)
    assert not target.exists()


def test_init_path_must_exist(tmp_path: Path, dolt_env: dict[str, str]) -> None:
    target = tmp_path / "data" / "nofile"
    with pytest.raises((SchemaError, LedgerError), match="not found"):
        init_ledger(
            target,
            None,
            [tmp_path / "missing.yaml"],
            author=FACTORY_AUTHOR,
            env=dolt_env,
        )
    assert not target.exists()


def test_preset_helpers_resolve_names_and_paths(tmp_path: Path) -> None:
    spec = resolve_preset_spec("molbio", presets_dir=REPO_PRESETS)
    assert spec == PresetFile(
        name="molbio", path=(REPO_PRESETS / "molbio.yaml").resolve(), is_file=True
    )
    closure = expand_presets([spec.path])
    # Include-first order: base, then proteins (nucleic_acids pulls it in), ...
    assert [preset.name for preset in closure] == [
        "base",
        "proteins",
        "nucleic_acids",
        "bacteria",
        "cell_culture",
        "molbio",
    ]
    assert [copy.destination for preset in closure for copy in preset_copy_files(preset)] == [
        Path("base.yaml"),
        Path("proteins.yaml"),
        Path("nucleic_acids.yaml"),
        Path("bacteria.yaml"),
        Path("cell_culture.yaml"),
        Path("molbio.yaml"),
    ]

    custom = tmp_path / "custom.yaml"
    custom.write_text("preset: custom\nversion: 1\n", encoding="utf-8")
    path_spec = resolve_preset_spec(str(custom), presets_dir=None)
    assert path_spec.name == "custom" and path_spec.path == custom.resolve()


# ---------------------------------------------------------------------------
# Ticket-20 review fixes: preset names, self-contained includes, copy reload
# ---------------------------------------------------------------------------


def write_preset(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    "evil_name",
    ["../../lab1/presets/molbio", "/tmp/abs/presets/molbio", "..", "a/b", "1nope"],
)
def test_init_rejects_an_invalid_preset_name_and_writes_nothing_outside(
    tmp_path: Path, dolt_env: dict[str, str], evil_name: str
) -> None:
    """F1: a path-like ``preset:`` must not escape ``<ledger>/presets/``."""
    data = tmp_path / "data"
    victim = data / "lab1" / "presets"
    victim.mkdir(parents=True)
    (victim / "molbio.yaml").write_bytes(b"victim preset\n")
    evil = write_preset(
        tmp_path / "evil.yaml",
        {"preset": evil_name, "version": 1, "kinds": {"evil": {"object": "entity"}}},
    )

    with pytest.raises(UsageError, match="invalid preset name"):
        init_ledger(
            data / "labC", None, [evil], author=FACTORY_AUTHOR, env=dolt_env
        )

    assert not (data / "labC").exists()
    # Nothing outside the failed ledger was written or overwritten.
    assert (victim / "molbio.yaml").read_bytes() == b"victim preset\n"
    assert sorted(item.name for item in victim.iterdir()) == ["molbio.yaml"]


@pytest.mark.parametrize("bad_name", ["../evil", "..", "/tmp/abs/evil", "a/b"])
def test_preset_copy_destinations_cannot_escape_the_presets_dir(
    tmp_path: Path, bad_name: str
) -> None:
    """F1 defence in depth: the copy destination itself is checked too."""
    source = write_preset(tmp_path / "p.yaml", {"preset": "p", "version": 1})
    preset = PresetFile(name=bad_name, path=source, is_file=True)
    with pytest.raises(
        UsageError, match="outside <ledger>/presets/|invalid preset name"
    ):
        preset_copy_files(preset)


def test_init_rejects_an_include_given_by_path(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """F2: a path include cannot be reproduced by the flattened copy."""
    shared = tmp_path / "shared"
    shared.mkdir()
    shutil.copyfile(REPO_PRESETS / "base.yaml", shared / "base.yaml")
    preset = write_preset(
        tmp_path / "custom.yaml",
        {
            "preset": "custom",
            "version": 1,
            "include": ["./shared/base.yaml"],
            "kinds": {"widget": {"object": "entity"}},
        },
    )
    target = tmp_path / "data" / "pathinclude"

    with pytest.raises(SchemaError, match="is a path") as caught:
        init_ledger(
            target, None, [preset], author=FACTORY_AUTHOR, env=dolt_env
        )

    message = str(caught.value)
    assert "bare preset names" in message
    assert "own 'preset:' field" in message
    assert caught.value.path == "include"
    assert not target.exists()


def test_init_rejects_an_include_name_not_matching_the_preset_name(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """F2: including ``mybase`` while the target calls itself ``base`` would not reopen."""
    (tmp_path / "mybase.yaml").write_text(
        (REPO_PRESETS / "base.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    preset = write_preset(
        tmp_path / "custom.yaml",
        {
            "preset": "custom",
            "version": 1,
            "include": ["mybase"],
            "kinds": {"widget": {"object": "entity"}},
        },
    )
    target = tmp_path / "data" / "nameinclude"

    with pytest.raises(SchemaError, match="own name is 'base'") as caught:
        init_ledger(
            target, None, [preset], author=FACTORY_AUTHOR, env=dolt_env
        )

    assert "bare preset names" in str(caught.value)
    assert not target.exists()


def test_init_verifies_the_copy_reloads_and_rolls_back_when_it_cannot(
    tmp_path: Path, dolt_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2: init reloads the ledger from its own copy before doing any DB work."""
    target = tmp_path / "data" / "unverifiable"

    def boom(path: object) -> None:
        raise SchemaError("injected copy verification failure")

    monkeypatch.setattr("tetramark.core.ledger.load_ledger_schema", boom)
    with pytest.raises(LedgerError, match="do not reopen from the ledger itself") as caught:
        init_ledger(
            target, None, ["molbio"], author=FACTORY_AUTHOR, env=dolt_env
        )

    assert "injected copy verification failure" in str(caught.value)
    assert "self-contained" in str(caught.value)
    # The failed init left nothing behind (no half-initialised ledger).
    assert not target.exists()


def test_a_missing_include_copy_keeps_the_documented_hint(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """F7: deleting ``presets/base.yaml`` still points at migration/ + manual copy."""
    ledger_path = tmp_path / "data" / "falling_apart"
    ledger = init_ledger(
        ledger_path, None, ["molbio"], author=FACTORY_AUTHOR, env=dolt_env
    )
    fingerprint = ledger.fingerprint
    ledger.close()

    # The supported copy reloads exactly (this is what init now verifies).
    _config, reloaded = load_ledger_schema(ledger.path)
    assert reloaded.fingerprint() == fingerprint

    (ledger.path / "presets" / "base.yaml").unlink()
    with pytest.raises(SchemaError) as caught:
        open_ledger(ledger_path, env=dolt_env)
    message = str(caught.value)
    assert "presets/base.yaml" in message
    assert "migration/" in message
    assert "manual copy" in message
    assert caught.value.path == "include"


# This module intentionally keeps the embedded-driver path covered.
pytestmark = pytest.mark.embedded
