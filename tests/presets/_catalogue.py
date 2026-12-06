"""The repository presets in one place: versions, kinds, includes and rules.

Every test under ``tests/presets/`` imports its expectations from this module,
so bumping a shipped preset (**one** line, e.g. ``"proteins": 4 -> 5``) or
adding a kind to a part updates the bundle version dicts, the bundle kind sets
and the expected rule sets in the same edit.

Import caveat: the checkout keeps a ``presets/`` data directory at the repo
root, so inside this package always use relative imports
(``from ._catalogue import ...``), never ``from presets._catalogue import ...``.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.schema.loader import load_schema
from tetramark.schema.model import LedgerConfig

from conftest import REPO_PRESETS

# ---------------------------------------------------------------------------
# The catalogue: which presets exist and what each one is
# ---------------------------------------------------------------------------

#: The presets the suite walks as "bundles".  ``base`` is a standalone preset
#: (no ``include:``); the other four are bundles over parts.
BUNDLES = ("base", "molbio", "library", "cellbio", "angenet")

#: The parts; each includes the ones it references and no bundle.  ``biosamples``
#: names the organism line kinds of the organism parts, so it cannot be loaded
#: on its own (``cell_biosample`` in ``cell_culture`` is the cell-side half);
#: ``presets/README.md`` records that choice.
PARTS = (
    "nucleic_acids",
    "bacteria",
    "proteins",
    "cell_culture",
    "immuno",
    "viral_vectors",
    "biosamples",
    "drosophila",
    "c_elegans",
    "zebrafish",
    "mouse",
)

#: The organism parts: each includes base and owns one organism's line, stock
#: and box kinds.
ORGANISM_PARTS = ("drosophila", "c_elegans", "zebrafish", "mouse")

#: The parts whose ``include:`` closure loads without any organism part.
LOADABLE_PARTS = tuple(part for part in PARTS if part != "biosamples")

#: Current version of every preset that owns content (parts + base).  **This is
#: the one place to bump a part**: the bundle version dicts below are computed
#: from it.  Tetramark-epn.4 dropped the status vocabulary from every part that
#: declared one, so those parts are one version further on.
PART_VERSIONS = {
    "base": 6,
    "nucleic_acids": 4,
    "bacteria": 2,
    "proteins": 6,
    "cell_culture": 3,
    "immuno": 2,
    "viral_vectors": 2,
    "biosamples": 2,
    "drosophila": 2,
    "c_elegans": 2,
    "zebrafish": 2,
    "mouse": 2,
}

#: The bundles' own counters; a bundle has no content, so its version only
#: changes when its ``include:`` list does (molbio 3, library 3, cellbio 1,
#: angenet 1).
BUNDLE_VERSIONS = {"molbio": 3, "library": 3, "cellbio": 1, "angenet": 1}

PRESET_VERSIONS = {**PART_VERSIONS, **BUNDLE_VERSIONS}

#: Current preset versions (parts and bundles).
EXPECTED_VERSIONS = dict(PRESET_VERSIONS)

#: The include graph: each part includes only parts (never a bundle).
PART_INCLUDE = {
    "proteins": ("base",),
    "nucleic_acids": ("base", "proteins"),
    "bacteria": ("base", "nucleic_acids"),
    "cell_culture": ("base", "nucleic_acids"),
    "immuno": ("base",),
    "viral_vectors": ("base", "nucleic_acids"),
    # ``biosamples`` reaches only base: it is loaded with the organism parts
    # angenet lists (they own the entity kinds it names), never alone.
    "biosamples": ("base",),
    "drosophila": ("base",),
    "c_elegans": ("base",),
    "zebrafish": ("base",),
    "mouse": ("base",),
}

#: The bundle ``include:`` lists, in file order.
BUNDLE_INCLUDE = {
    "molbio": ("base", "nucleic_acids", "bacteria", "proteins", "cell_culture"),
    "library": ("base",),
    "cellbio": ("base", "nucleic_acids", "cell_culture", "immuno", "viral_vectors"),
    "angenet": (
        "base",
        "nucleic_acids",
        "biosamples",
        "drosophila",
        "c_elegans",
        "zebrafish",
        "mouse",
    ),
}

#: Every preset's ``include:`` list (``base`` includes nothing).
PRESET_INCLUDE = {"base": (), **PART_INCLUDE, **BUNDLE_INCLUDE}

# ---------------------------------------------------------------------------
# Kinds: one set per owner, closures computed from the include graph
# ---------------------------------------------------------------------------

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

PROTEIN_KINDS = {"protein_construct", "protein_solution", "protein_lyophilized"}
NUCLEIC_KINDS = {"plasmid", "plasmid_solution", "oligo", "oligo_stock"}
BACTERIA_KINDS = {"bacterial_strain", "bacterial_glycerol", "bacterial_pellet"}
CELL_KINDS = {"cell_line", "cell_vial", "cell_pellet", "cell_biosample"}
IMMUNO_KINDS = {"antibody", "antibody_lot"}
VIRAL_KINDS = {"virus", "virus_prep"}
BIOSAMPLE_KINDS = {"animal_biosample"}
LIBRARY_KINDS = {"book", "copy"}

#: The organism parts: the line entity, its living/frozen stocks and (mouse)
#: the cage box kind.  ``cage`` lives in ``mouse``, not in base.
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

#: The kinds each preset owns, before its include closure.
PART_OWN_KINDS = {
    "base": BASE_KINDS,
    "proteins": PROTEIN_KINDS,
    "nucleic_acids": NUCLEIC_KINDS,
    "bacteria": BACTERIA_KINDS,
    "cell_culture": CELL_KINDS,
    "immuno": IMMUNO_KINDS,
    "viral_vectors": VIRAL_KINDS,
    "biosamples": BIOSAMPLE_KINDS,
    "drosophila": DROSOPHILA_KINDS,
    "c_elegans": C_ELEGANS_KINDS,
    "zebrafish": ZEBRAFISH_KINDS,
    "mouse": MOUSE_KINDS,
}
BUNDLE_OWN_KINDS = {
    "molbio": set(),
    "library": LIBRARY_KINDS,
    "cellbio": set(),
    "angenet": set(),
}
PRESET_OWN_KINDS = {**PART_OWN_KINDS, **BUNDLE_OWN_KINDS}


def include_closure(names: str | list[str] | tuple[str, ...]) -> list[str]:
    """The presets a load visits, include-first and deduplicated.

    This is the loader's order: ``nucleic_acids`` comes after the ``proteins``
    it includes, and a bundle comes after every part in its closure.
    """
    if isinstance(names, str):
        names = [names]
    ordered: list[str] = []

    def visit(name: str) -> None:
        if name in ordered:
            return
        for parent in PRESET_INCLUDE.get(name, ()):
            visit(parent)
        ordered.append(name)

    for name in names:
        visit(name)
    return ordered


def kinds_for(name: str) -> set[str]:
    """The kind set a preset loads (its own kinds plus its include closure)."""
    kinds: set[str] = set()
    for preset in include_closure(name):
        kinds |= PRESET_OWN_KINDS[preset]
    return kinds


#: What every part loads (its own kinds plus the includes it reaches).
PART_KINDS = {part: kinds_for(part) for part in PARTS}

#: What every bundle loads (the union of its parts' kind sets).
BUNDLE_KINDS = {bundle: kinds_for(bundle) for bundle in BUNDLE_INCLUDE}

#: What every bundled preset loads: base alone, then the four bundles.
EXPECTED_KINDS = {"base": set(BASE_KINDS), **BUNDLE_KINDS}

MOLBIO_KINDS = EXPECTED_KINDS["molbio"]
CELLBIO_KINDS = EXPECTED_KINDS["cellbio"]
ANGENET_KINDS = EXPECTED_KINDS["angenet"]

#: The kinds ticket 28 introduced (immuno + viral_vectors + cell_biosample).
CELLBIO_NEW_KINDS = IMMUNO_KINDS | VIRAL_KINDS | {"cell_biosample"}

# ---------------------------------------------------------------------------
# Rules: one tuple per owner, closures computed from the include graph
# ---------------------------------------------------------------------------

#: The rules each preset owns, in file order (a bundle that adds none has ``()``).
PART_RULES = {
    "base": ("BASE01", "BASE02", "BASE03"),
    "nucleic_acids": ("MB01",),
    "bacteria": ("MB02",),
    "proteins": ("MB03", "MB04", "MB06", "MB07", "MB08"),
    "cell_culture": ("MB05",),
    "immuno": ("IMM01",),
    "viral_vectors": ("VIR01",),
    "biosamples": (),
    "drosophila": (),
    "c_elegans": (),
    "zebrafish": (),
    "mouse": (),
}
BUNDLE_RULES = {
    "molbio": (),
    "library": ("LIB01", "LIB02", "LIB03", "LIB04"),
    "cellbio": (),
    "angenet": (),
}
PRESET_OWN_RULES = {**PART_RULES, **BUNDLE_RULES}


def rules_for(name: str) -> tuple[str, ...]:
    """The rule ids a preset loads, in loader order."""
    return tuple(
        rule
        for preset in include_closure(name)
        for rule in PRESET_OWN_RULES[preset]
    )


#: The rule ids every preset loads (own + included), in loader order.
EXPECTED_RULES = {name: rules_for(name) for name in EXPECTED_VERSIONS}

#: ``preset_versions`` a ``--preset molbio`` ledger records (loader order).
MOLBIO_VERSIONS = {
    preset: PRESET_VERSIONS[preset] for preset in include_closure("molbio")
}

#: ``preset_versions`` a ``--preset cellbio`` ledger records (loader order).
CELLBIO_VERSIONS = {
    preset: PRESET_VERSIONS[preset] for preset in include_closure("cellbio")
}

#: ``preset_versions`` a ``--preset angenet`` ledger records (loader order).
ANGENET_VERSIONS = {
    preset: PRESET_VERSIONS[preset] for preset in include_closure("angenet")
}

#: Ticket rq9: the bundled sequence fields validate their IUPAC alphabet.
NUCLEOTIDE_PATTERN = "[ACGTURYKMSWBDHVN]+"
AMINO_ACID_PATTERN = "[ACDEFGHIKLMNPQRSTVWYXBZUO*]+"

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def repo_preset(name: str) -> Path:
    """The repository file for a preset name."""
    return REPO_PRESETS / f"{name}.yaml"


def preset_document(name: str) -> dict:
    """The raw YAML document of a repository preset."""
    return yaml.safe_load(repo_preset(name).read_text(encoding="utf-8"))


def load_repo_preset(name: str):
    """Load one repository preset (plus its include closure) as a schema."""
    return load_schema(
        LedgerConfig(name="preset_test", presets=[str(repo_preset(name))])
    )


def read_tree(root: Path) -> dict[str, bytes]:
    """Every file under ``root`` as ``relative path -> bytes``."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def commit_count(ledger) -> int:
    """Rows in ``dolt_log`` (one per commit)."""
    return int(ledger.driver.query("SELECT COUNT(*) AS n FROM dolt_log")[0]["n"])


def table_names(ledger) -> set[str]:
    """Every table in the ledger's database."""
    rows = ledger.driver.query(
        "SELECT table_name AS name FROM information_schema.tables "
        "WHERE table_schema = DATABASE()"
    )
    return {str(row["name"]) for row in rows}


def base_args(ledger) -> list[str]:
    """The ``--ledger`` argument prefix the CLI helpers below prepend."""
    return ["--ledger", str(ledger.path)]


def run(ledger, *args: str):
    """Invoke the real CLI against ``ledger``."""
    return CliRunner().invoke(app, [*base_args(ledger), *args])


def ok(ledger, *args: str):
    """Invoke the CLI and require exit code 0."""
    result = run(ledger, *args)
    assert result.exit_code == 0, result.output
    return result


def ok_json(ledger, *args: str):
    """Invoke the CLI with ``--json`` and decode its payload."""
    result = run(ledger, *args, "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def refused(result) -> str:
    """The message of a CLI call the app refused (non-zero, with an exception)."""
    assert result.exit_code != 0, result.output
    assert result.exception is not None, result.output
    return str(result.exception)
