"""Cross-preset invariants: discovery, shape, kinds, rules and attribution.

These tests walk every shipped preset and assert the properties the catalogue
in ``._catalogue`` promises: discoverability, repo files (not package data), the
include graph, each part/bundle loading with its expected kinds, versions and
rules, the fixed status model, and descriptions (kind, field and BioManager
attribution).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from tetramark.schema.loader import list_presets, load_preset
from tetramark.schema.model import (
    FIXED_STATUS_SET,
    ObjectType,
    StatusModel,
)

from conftest import REPO_PRESETS

from ._catalogue import (
    BUNDLES,
    BUNDLE_INCLUDE,
    BUNDLE_OWN_KINDS,
    EXPECTED_KINDS,
    EXPECTED_RULES,
    EXPECTED_VERSIONS,
    LOADABLE_PARTS,
    ORGANISM_PARTS,
    PARTS,
    PART_INCLUDE,
    PART_KINDS,
    PART_RULES,
    commit_count,
    load_repo_preset,
    preset_document,
    repo_preset,
    table_names,
)


def test_bundled_presets_and_parts_are_discoverable_in_the_repo() -> None:
    assert set(list_presets(REPO_PRESETS)) == set(EXPECTED_VERSIONS)


def test_presets_are_repo_files_not_package_data() -> None:
    for name in (*BUNDLES, *PARTS):
        assert repo_preset(name).is_file(), name
        document = preset_document(name)
        assert document["version"] == EXPECTED_VERSIONS[name], name
        assert document["preset"] == name

    assert not (REPO_PRESETS / "base").exists()
    package_root = Path(__file__).resolve().parents[2] / "src" / "tetramark"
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
    document = preset_document("molbio")
    assert document["preset"] == "molbio"
    assert document["version"] == EXPECTED_VERSIONS["molbio"]
    assert document["include"] == list(BUNDLE_INCLUDE["molbio"])
    for key in ("kinds", "mixins", "rules", "status_sets"):
        assert key not in document, key
    # Every part is a flat file in presets/, never a directory.
    for part in PARTS:
        assert repo_preset(part).is_file(), part
        assert not (REPO_PRESETS / part).exists(), part


def test_parts_include_only_parts_never_a_bundle() -> None:
    """The include graph: nucleic_acids pulls proteins; no part includes molbio."""
    for part, include in PART_INCLUDE.items():
        document = preset_document(part)
        assert document["include"] == list(include), part
        for name in document["include"]:
            assert name not in BUNDLE_INCLUDE, (part, name)
    # The part that owns ``protein_construct`` supplies the shared mixin,
    # because it is the deepest part plasmid (via nucleic_acids) also loads.
    proteins = preset_document("proteins")
    assert "sequence_fields" in proteins["mixins"]


@pytest.mark.parametrize("name", BUNDLES)
def test_preset_loads_with_expected_kinds_and_rules(name: str) -> None:
    schema = load_repo_preset(name)

    assert set(schema.kinds) == EXPECTED_KINDS[name]
    assert schema.preset_versions[name] == EXPECTED_VERSIONS[name]
    # A bundle that owns no kinds or rules of its own takes them from its
    # parts; ``library`` is a bundle that does own both.
    if name != "base":
        assert schema.preset_versions["base"] == EXPECTED_VERSIONS["base"]
    if name in BUNDLE_INCLUDE and not BUNDLE_OWN_KINDS.get(name):
        document = preset_document(name)
        for key in ("kinds", "mixins", "rules", "status_sets"):
            assert key not in document, (name, key)
        # No rule may be lost in the split: the expected ids (computed from the
        # parts' definitions) all reach the bundle.
        assert set(EXPECTED_RULES[name]) <= {rule.id for rule in schema.rules}
        if name == "angenet":
            # Ticket 29: the organism parts add no validation rules of their own.
            for part in ORGANISM_PARTS:
                assert PART_RULES[part] == ()
                assert "rules" not in preset_document(part), part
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
    assert schema.preset_versions["base"] == EXPECTED_VERSIONS["base"]
    assert all(rule.sql.strip().upper().startswith("SELECT") for rule in schema.rules)
    # Each part's description says what it covers and which bundles include it.
    description = preset_document(name)["description"]
    assert "Included by the" in description
    assert description.strip().endswith("Adapted from BioManager (MIT).")


def test_no_shipped_preset_declares_a_status_vocabulary() -> None:
    """Spec 6: the repository presets are the fixed model, with no exceptions.

    A preset that still carried a ``status_sets:`` block or a ``statuses:``
    key would put the whole closure back into the legacy model, so none of
    them may.
    """
    for name in EXPECTED_VERSIONS:
        document = preset_document(name)
        assert "status_sets" not in document, name
        for kind_name, kind in (document.get("kinds") or {}).items():
            assert "statuses" not in kind, (name, kind_name)

    # ... and the closure of every bundle loads with the fixed model.
    for name in BUNDLES:
        schema = load_repo_preset(name)
        assert schema.status_model is StatusModel.fixed, name
        assert schema.status_sets == {}, name
        for kind_name, kind in schema.kinds.items():
            if kind.object is ObjectType.stock:
                assert schema.status_set(kind_name) is FIXED_STATUS_SET, kind_name


@pytest.mark.parametrize("name", BUNDLES)
def test_every_kind_and_field_has_a_description(name: str) -> None:
    schema = load_repo_preset(name)
    for kind_name, kind in schema.kinds.items():
        assert kind.description and kind.description.strip(), kind_name
        for field_name, field in kind.fields.items():
            assert field.description and field.description.strip(), (
                kind_name,
                field_name,
            )


@pytest.mark.parametrize("name", BUNDLES)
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
