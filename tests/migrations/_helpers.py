"""Shared constants and helpers for the ``migration/`` step tests.

The migration suite is split one module per step; every constant, ledger
inspection helper, historical-shape builder and downgrade helper the step
modules share lives here.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import (
    Any,
    Iterable,
)

import pytest
import yaml
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import (
    Ledger,
    build_id_strategies,
    open as open_ledger,
)
from tetramark.migrate import (
    SPEC4_ONLY_TESTS,
    SPEC9_ONLY_TESTS,
)
from tetramark.schema.ddl import (
    kind_statements,
    view_statements,
)
from tetramark.schema.tests_gen import (
    generate_tests,
    run_check,
)
from tetramark.schema.loader import (
    load_ledger_schema,
    load_schema,
)
import tetramark.schema.model as model

from conftest import PRESETS, REPO_PRESETS


ROOT = Path(__file__).resolve().parents[2]


MIGRATE_SCRIPT = ROOT / "migration" / "spec" / "1-to-2" / "migrate.py"


MOLBIO_STEP = ROOT / "migration" / "presets" / "molbio" / "1-to-2" / "migrate.py"


#: The frozen v2 preset content the historical steps install.  The repository's
#: ``presets/`` only holds the current version (base 4, molbio 3), so the
#: 1 -> 2 steps must ship what they upgrade to next to their ``migrate.py``.
BASE_V2 = ROOT / "migration" / "presets" / "base" / "1-to-2" / "base-2.yaml"


MOLBIO_V2 = ROOT / "migration" / "presets" / "molbio" / "1-to-2" / "molbio-2.yaml"


#: The current repository molbio copy (v3 is a bundle of parts) and the frozen
#: base v3 the wave-10 steps install: the repository copy is base 4 with the
#: ``grid96`` -> ``grid8x12`` rename since spec 5, so every step that upgrades
#: the closure to base 3 ships ``base-3.yaml`` next to its ``migrate.py``.
MOLBIO_V3 = REPO_PRESETS / "molbio.yaml"


BASE_V3 = ROOT / "migration" / "presets" / "base" / "3-to-4" / "base-3.yaml"


#: The last legacy base (v4: ``status_sets`` tube/cryo/animal and the per-kind
#: ``statuses:`` keys).  Tetramark-epn.4 made the repository copy the spec-6
#: fixed model, so the pre-spec-4 fixtures start from this frozen copy - the
#: content the repository shipped before that bump.
LEGACY_BASE_V4 = ROOT / "migration" / "presets" / "base" / "3-to-4" / "base-4.yaml"


#: Tetramark-500: base 6 drops the slotless ``capacity`` of shelf/freezer/drawer.
#: The baseline a base-5 ledger holds is frozen next to its manual step, and the
#: v6 target is frozen the same way so this historical step keeps working after
#: a later bump.
BASE_5 = ROOT / "migration" / "presets" / "base" / "4-to-5" / "base-5.yaml"


BASE_6 = ROOT / "migration" / "presets" / "base" / "5-to-6" / "base-6.yaml"


BASE_5_TO_6_README = ROOT / "migration" / "presets" / "base" / "5-to-6" / "README.md"


#: The frozen bacteria v1 and library v2 the old preset steps keep installing
#: after Tetramark-epn.4 bumped those parts (the repository copies are v2/v3).
FROZEN_BACTERIA_1 = (
    ROOT / "migration" / "presets" / "molbio" / "2-to-3" / "bacteria-1.yaml"
)


FROZEN_LIBRARY_2 = (
    ROOT / "migration" / "presets" / "library" / "1-to-2" / "library-2.yaml"
)


FROZEN_CELL_CULTURE_2 = (
    ROOT / "migration" / "presets" / "cell_culture" / "1-to-2" / "cell_culture-2.yaml"
)


PARTS_V3 = ("proteins", "nucleic_acids", "bacteria", "cell_culture")


def base_v2_schema():
    """The schema the frozen base v2 preset loads (for expected view counts)."""
    return load_schema(
        model.LedgerConfig(name="base-v2", presets=[str(BASE_V2)])
    )


def base_args(ledger: Ledger) -> list[str]:
    """CLI arguments selecting a standalone ledger (P3/P15: a path, no workspace)."""
    return ["--ledger", str(ledger.path)]


def run_python(
    script: Path, *args: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )


def head(ledger: Ledger) -> str:
    rows = ledger.driver.query("SELECT DOLT_HASHOF('HEAD') AS `hash`")
    assert rows and rows[0]["hash"]
    return str(rows[0]["hash"])


def commit_count(ledger: Ledger) -> int:
    rows = ledger.driver.query("SELECT COUNT(*) AS `n` FROM `dolt_log`")
    return int(rows[0]["n"])


def commit_message(ledger: Ledger, commit_hash: str) -> str:
    rows = ledger.driver.query(
        "SELECT `message` FROM `dolt_log` WHERE `commit_hash` = %s", (commit_hash,)
    )
    assert rows, commit_hash
    return str(rows[0]["message"]).strip()


def tags(ledger: Ledger) -> dict[str, str]:
    rows = ledger.driver.query("SELECT `tag_name`, `tag_hash` FROM `dolt_tags`")
    return {str(row["tag_name"]): str(row["tag_hash"]) for row in rows}


def column_names(ledger: Ledger, table: str) -> set[str]:
    rows = ledger.driver.query(
        "SELECT `column_name` AS `name` FROM `information_schema`.`columns` "
        "WHERE `table_schema` = DATABASE() AND `table_name` = %s",
        (table,),
    )
    return {str(row["name"]) for row in rows}


def table_names(ledger: Ledger) -> set[str]:
    rows = ledger.driver.query(
        "SELECT `table_name` AS `name` FROM `information_schema`.`tables` "
        "WHERE `table_schema` = DATABASE()"
    )
    return {str(row["name"]) for row in rows}


def row_count(ledger: Ledger, table: str) -> int:
    rows = ledger.driver.query(f"SELECT COUNT(*) AS `n` FROM `{table}`")
    return int(rows[0]["n"])


def columns_by_table(ledger: Ledger, tables: Iterable[str]) -> dict[str, set[str]]:
    """Column names for many tables from one batched read.

    A migration test checks many tables/views at once; asking Dolt once per
    table is one process per check, which dominates the test cost.
    """
    names = list(tables)
    results = ledger.driver.query_many(
        [
            (
                "SELECT `column_name` AS `name` FROM `information_schema`.`columns` "
                "WHERE `table_schema` = DATABASE() AND `table_name` = %s",
                (table,),
            )
            for table in names
        ]
    )
    return {
        table: {str(row["name"]) for row in rows}
        for table, rows in zip(names, results)
    }


def row_counts(ledger: Ledger, tables: Iterable[str]) -> dict[str, int]:
    """``COUNT(*)`` for many tables from one batched read."""
    names = list(tables)
    results = ledger.driver.query_many(
        [(f"SELECT COUNT(*) AS `n` FROM `{table}`", None) for table in names]
    )
    return {table: int(rows[0]["n"]) for table, rows in zip(names, results)}


def v1_view_sql(statement_sql: str) -> str:
    """The spec-1 definition of a generated view: spec 2 minus its alias column.

    The alias column is the final select item of every generated view (spec
    §3), so dropping it reproduces the old shape without a second DDL copy.
    """
    select, separator, tail = statement_sql.rpartition("\nFROM ")
    assert separator, statement_sql
    last_item = select.rstrip()
    assert last_item.endswith(("`alias_list`", "`occupant_alias_list`")), (
        last_item[-80:]
    )
    comma = last_item.rfind(",\n")
    assert comma > 0
    return last_item[:comma] + separator + tail


def spec1_fingerprint(ledger: Ledger) -> str:
    """The fingerprint a spec-1 tool would have written (SPEC_VERSION=1)."""
    saved = model.SPEC_VERSION
    model.SPEC_VERSION = 1
    try:
        return ledger.schema.fingerprint()
    finally:
        model.SPEC_VERSION = saved


def downgrade_to_spec1(ledger: Ledger) -> None:
    """Turn a fresh ledger into a genuine spec-1 one and commit the change."""
    statements: list[str | tuple[str, Any]] = []
    for statement in view_statements(ledger.schema):
        statements.append(f"DROP VIEW `{statement.name}`")
        statements.append(v1_view_sql(statement.sql))
    fingerprint = spec1_fingerprint(ledger)
    statements.extend(
        [
            "UPDATE `ledger_meta` SET `value` = '1' WHERE `key` = 'spec_version'",
            "UPDATE `ledger_meta` SET `value` = '0.1.1' "
            "WHERE `key` = 'tetramark_version'",
            (
                "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'fingerprint'",
                (fingerprint,),
            ),
        ]
    )
    # One dolt process for the whole downgrade instead of one per view DDL.
    ledger.driver.execute_many(statements)
    ledger.driver.commit("test: simulate a spec-1 ledger")
    ledger.read_meta()


def seed(ledger: Ledger) -> tuple[dict[str, Any], dict[str, Any]]:
    """One entity with two aliases and one stock with two aliquots."""
    entity = ledger.entities.add("item", name="alpha", values={"category": "control"})
    ledger.aliases.add("entity", entity["id"], "ZED-ALIAS")
    ledger.aliases.add("entity", entity["id"], "ALPHA-AC")
    stock = ledger.stocks.add(
        "lot",
        entity=entity["id"],
        values={"supplier": "acme"},
        aliquots=2,
        quantity=5,
        unit="ml",
    )
    return entity, stock


def tm_check(ledger: Ledger):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        return CliRunner().invoke(app, [*base_args(ledger), "check"])


def expected_installed_tests(ledger: Ledger) -> int:
    """How many generated tests a step may install at this ledger's spec.

    The runner omits the spec-4-only rules on a ledger that stays below spec 4
    (they read ``aliquot_event.forced``, which migration/spec/3-to-4 adds) and
    the spec-9-only rules below spec 9 (``aliquot_event.reverts_event_id``,
    migration/spec/8-to-9).
    """
    spec = int(str(ledger.meta.get("spec_version") or 0))
    tests = generate_tests(ledger.schema)
    if spec < 4:
        tests = [test for test in tests if test.name not in SPEC4_ONLY_TESTS]
    if spec < 9:
        tests = [test for test in tests if test.name not in SPEC9_ONLY_TESTS]
    return len(tests)


def assert_fingerprint_refreshed(ledger: Ledger) -> None:
    """A migration step writes the current fingerprint, nothing stale.

    The ledger may still be on an older *format* (a preset step keeps
    ``spec_version``), so the manual-upgrade hint is expected; no fingerprint
    warning is.
    """
    assert not any("fingerprint does not match" in text for text in ledger.warnings)
    spec = int(str(ledger.meta.get("spec_version") or 0))
    if spec < model.SPEC_VERSION:
        hint = f"ledger is spec {spec}, tm is spec {model.SPEC_VERSION}"
        assert any(hint in text for text in ledger.warnings), ledger.warnings


def tm_check_open(ledger: Ledger):
    """``tm check`` on an already-open ledger, without reopening it.

    A migrated-but-still-spec-3 ledger keeps the spec-4-removed ``statuses:``
    key in ``ledger.yaml`` until ``migration/spec/3-to-4``, so the spec-4 CLI
    refuses to reopen it.  Migration tests assert the generated tests on the
    open ledger instead, which is the same ``run_check`` the CLI calls.
    """
    report = run_check(ledger.driver, ledger.schema)
    lines = [
        f"{'FAIL' if result.failed else 'OK:'} {result.name}"
        for result in report.results
    ]
    return SimpleNamespace(
        exit_code=0 if report.passed else 1, output="\n".join(lines)
    )


def write_step(
    directory: Path,
    *,
    kind: str,
    from_version: int,
    statements: list[str],
    preset: str | None = None,
    hook_source: str = "",
    step_args: str = "",
) -> Path:
    """A throwaway ``migrate.py`` importing the shared runner.

    ``hook_source`` may define ``after(ledger, result)`` (and use ``MARKER``, a
    path in ``directory``) and ``step_args`` appends MigrationStep keywords.
    """
    script = directory / "step.py"
    script.write_text(
        "from pathlib import Path\n"
        "from tetramark.migrate import MigrationStep, main\n"
        "\n"
        f"MARKER = Path({str(directory / 'marker.txt')!r})\n"
        "\n"
        "def plan(ledger):\n"
        f"    return {statements!r}\n"
        "\n"
        f"{hook_source}"
        "\n"
        f"step = MigrationStep(kind={kind!r}, from_version={from_version!r}, "
        f"preset={preset!r}, plan=plan{step_args})\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    main(step)\n",
        encoding="utf-8",
    )
    return script


OLD_PRESET: dict[str, Any] = {
    "preset": "rn",
    "version": 1,
    "kinds": {
        "construct": {
            "object": "entity",
            "fields": {
                "name": {"type": "string"},
                "sequence": {"type": "sequence"},
            },
        },
        "bacterial": {
            "object": "stock",
            "entity_kinds": ["construct"],
            "fields": {"strain": {"type": "string"}},
        },
        "box96": {
            "object": "box",
            "geometry": {"type": "grid", "rows": "A-H", "cols": "1-12"},
        },
    },
}


NEW_KINDS: dict[str, Any] = {
    "protein_construct": {
        "object": "entity",
        "fields": {
            "name": {"type": "string"},
            "dna_sequence": {"type": "sequence"},
        },
    },
    "bacterial_glycerol": {
        "object": "stock",
        "entity_kinds": ["protein_construct"],
        "fields": {"strain_name": {"type": "string"}},
    },
    "box96": {
        "object": "box",
        "geometry": {"type": "grid", "rows": "A-H", "cols": "1-12"},
    },
}


RENAME_MAP = {
    "entity": {"construct": "protein_construct"},
    "stock": {"bacterial": "bacterial_glycerol"},
    "fields": {
        "entity.protein_construct": {"sequence": "dna_sequence"},
        "stock.bacterial_glycerol": {"strain": "strain_name"},
    },
}


#: The status set the throwaway ``rn`` presets use (spec 4).
PRESET_STATUS_SETS = {
    "tube": {
        "pending": {"in_stock": False, "to": ["stored", "missing", "consumed"]},
        "stored": {"in_stock": True, "to": ["missing", "consumed"]},
        "missing": {"in_stock": False, "to": ["stored", "consumed"]},
        "consumed": {"in_stock": False},
    }
}


def _with_status_sets(kinds: dict[str, Any]) -> dict[str, Any]:
    """Give every stock kind of a throwaway preset the ``tube`` set (spec 4)."""
    payload = json.loads(json.dumps(kinds))
    for kind in payload.values():
        if kind.get("object") == "stock" and "statuses" not in kind:
            kind["statuses"] = "tube"
    return payload


def write_preset(
    directory: Path,
    kinds: dict[str, Any],
    *,
    version: int,
    ledger: Ledger | None = None,
) -> Path:
    """Write a ``rn`` preset, and with ``ledger`` its own copy as well.

    Ticket 20: a ledger reads presets only from ``<ledger>/presets/``, so
    changing the source directory of an existing ledger has no effect. Tests
    that evolve a live ledger's schema must write the ledger's copy too.
    """
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "preset.yaml"
    text = yaml.safe_dump(
        {
            "preset": "rn",
            "version": version,
            "status_sets": PRESET_STATUS_SETS,
            "kinds": _with_status_sets(kinds),
        },
        sort_keys=False,
    )
    path.write_text(text, encoding="utf-8")
    if ledger is not None:
        copy = ledger.path / "presets" / "rn" / "preset.yaml"
        assert copy.is_file(), f"ledger has no own preset copy at {copy}"
        copy.write_text(text, encoding="utf-8")
    return path


def reload_schema(ledger: Ledger) -> None:
    """Re-read ledger.yaml + the preset, as a fresh ``open`` would."""
    config, schema = load_ledger_schema(
        ledger.path, allow_legacy_statuses=True
    )
    ledger.config = config
    ledger.schema = schema
    ledger.ids = build_id_strategies(config)
    ledger.read_meta()


def seed_rename_data(ledger: Ledger) -> None:
    """Rows in the old shape: entity+sequence, stock, aliquot, extension, alias."""
    ledger.driver.execute(
        "INSERT INTO `entity` (`id`, `kind`) VALUES ('E1', 'construct')"
    )
    ledger.driver.execute(
        "INSERT INTO `entity_construct` (`id`, `name`, `sequence`) "
        "VALUES ('E1', 'p1', 'ATGC')"
    )
    ledger.driver.execute(
        "INSERT INTO `stock` (`id`, `kind`, `entity_id`) VALUES ('S1', 'bacterial', 'E1')"
    )
    ledger.driver.execute(
        "INSERT INTO `stock_bacterial` (`id`, `kind`, `strain`) "
        "VALUES ('S1', 'bacterial', 'DH5a')"
    )
    ledger.driver.execute(
        "INSERT INTO `aliquot` (`id`, `stock_id`, `seq`, `status`) "
        "VALUES ('S1.1', 'S1', 1, 'stored')"
    )
    ledger.driver.execute(
        "INSERT INTO `alias` (`object_type`, `object_id`, `alias`) "
        "VALUES ('entity', 'E1', 'OLD-CONSTRUCT')"
    )
    ledger.driver.commit("test: seed old-shape rows")


def renamed_from_kinds() -> dict[str, Any]:
    kinds = json.loads(json.dumps(NEW_KINDS))
    kinds["protein_construct"]["renamed_from"] = "construct"
    kinds["protein_construct"]["fields"]["dna_sequence"]["renamed_from"] = "sequence"
    kinds["bacterial_glycerol"]["renamed_from"] = "bacterial"
    kinds["bacterial_glycerol"]["fields"]["strain_name"]["renamed_from"] = "strain"
    return kinds


#: The checked-in molbio-1 fixture, built by
#: ``tests/data/ledgers/build_fixtures.py`` from the wave-9 checkout
#: (``3ec57d5``, tetramark 0.1.2, the last tool that accepts the v1 preset):
#: a real Dolt database with the four v1 kind tables, the ``aliquot_bacterial``
#: extension table, ``spec_version=2`` and
#: ``preset_versions={"base": 1, "molbio": 1}``.  Its own v1 preset copy had the
#: removed ``aliquot_fields`` key stripped after the build, so the current
#: (spec 3) loader can open the ledger; the **database shape** is untouched.
MOLBIO_V1_FIXTURE = ROOT / "tests" / "data" / "ledgers" / "molbio-v1"


BUILD_FIXTURES = ROOT / "tests" / "data" / "ledgers" / "build_fixtures.py"


def copy_molbio_v1(destination: Path) -> Path:
    """Copy the checked-in molbio-1 ledger directory to ``destination``."""
    assert (MOLBIO_V1_FIXTURE / ".dolt").is_dir(), (
        f"the checked-in molbio-1 fixture is missing at {MOLBIO_V1_FIXTURE}; "
        f"rebuild it with: uv run python {BUILD_FIXTURES.relative_to(ROOT)}"
    )
    shutil.copytree(MOLBIO_V1_FIXTURE, destination)
    return destination


def open_copied_molbio_v1(
    path: Path, *, env: dict[str, str] | None = None
) -> Ledger:
    """Open a copied fixture directory, tolerating its documented legacy shape.

    A genuine v1 ledger records the fingerprint the spec-2 tool computed and
    still carries the spec-4-removed ``statuses:`` key in ``ledger.yaml``; the
    current loader computes a different fingerprint and warns, and the spec-4
    read path refuses the legacy key.  Migration steps are the supported reader
    of that shape (``allow_legacy_statuses``), so the helper opens it the same
    way instead of polluting the suite's warning summary.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        ledger = open_ledger(path, allow_legacy_statuses=True, env=env)
    assert ledger.warnings, "a genuine v1 ledger must warn about its stale fingerprint"
    assert any("fingerprint does not match" in text for text in ledger.warnings)
    return ledger


#: Every old molbio kind, a bacterial stock with two agreeing aliquots (S1), a
#: second bacterial stock with a different value (S2), and one row of each other
#: stock kind.  S1/S2 differ from each other on purpose: the value is per stock.
def seed_molbio_v1(ledger: Ledger) -> None:
    execute = ledger.driver.execute
    execute(
        "INSERT INTO `entity` (`id`, `kind`) VALUES "
        "('E1','construct'),('E2','plasmid'),('E3','strain')"
    )
    execute(
        "INSERT INTO `entity_construct` (`id`, `name`, `sequence`, `molecular_weight_da`) "
        "VALUES ('E1','c01','ATGC', 12345.67)"
    )
    execute(
        "INSERT INTO `entity_plasmid` (`id`, `name`, `sequence`, `construct`) "
        "VALUES ('E2','p01','ATGG','E1')"
    )
    execute(
        "INSERT INTO `entity_strain` (`id`, `name`, `genotype`) "
        "VALUES ('E3','DH5a','F- endA1')"
    )
    execute(
        "INSERT INTO `alias` (`object_type`, `object_id`, `alias`) "
        "VALUES ('entity','E1','OLD-C1')"
    )
    execute(
        "INSERT INTO `stock` (`id`, `kind`, `entity_id`) VALUES "
        "('S1','bacterial','E3'),('S2','bacterial','E2'),"
        "('S3','plasmid_prep','E2'),('S4','protein_prep','E1'),"
        "('S5','pellet','E2')"
    )
    execute(
        "INSERT INTO `stock_bacterial` (`id`, `strain`, `medium`) VALUES "
        "('S1','DH5a','LB'),('S2','BL21(DE3)','TB')"
    )
    execute(
        "INSERT INTO `stock_plasmid_prep` (`id`, `concentration_ng_ul`) "
        "VALUES ('S3', 120.5)"
    )
    execute(
        "INSERT INTO `stock_protein_prep` (`id`, `concentration_mg_ml`) "
        "VALUES ('S4', 1.5)"
    )
    execute(
        "INSERT INTO `stock_pellet` (`id`, `culture_volume_ml`, `od600`) "
        "VALUES ('S5', 500, 2.4)"
    )
    # Spec 5: an in-stock aliquot has a position, and this v1 fixture records
    # none; the tubes are unplaced, so they are seeded ``pending``.  Placement
    # is established later by migration/spec/4-to-5, not by molbio 1 -> 2.
    execute(
        "INSERT INTO `aliquot` (`id`, `stock_id`, `seq`, `status`, `quantity`, `unit`) "
        "VALUES ('S1.1','S1',1,'pending',500,'ul'),('S1.2','S1',2,'pending',500,'ul'),"
        "('S2.1','S2',1,'pending',500,'ul'),('S3.1','S3',1,'pending',50,'ul'),"
        "('S4.1','S4',1,'pending',100,'ul'),('S5.1','S5',1,'pending',250,'ml'),"
        "('S5.2','S5',2,'pending',250,'ml')"
    )
    execute(
        "INSERT INTO `aliquot_bacterial` (`id`, `glycerol_pct`) VALUES "
        "('S1.1',25),('S1.2',25),('S2.1',15)"
    )
    ledger.driver.commit("test: seed molbio v1 rows")
    ledger.read_meta()


def _write_widgets_preset(directory: Path) -> Path:
    """An unrelated preset with one entity kind (it does not include base)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "widgets-src.yaml"
    path.write_text(
        "preset: widgets\n"
        "version: 1\n"
        "description: unrelated entity kind for the multi-preset migration test\n"
        "kinds:\n"
        "  widget:\n"
        "    object: entity\n"
        "    fields:\n"
        "      size: {type: int}\n",
        encoding="utf-8",
    )
    return path


def _create_widgets_kind(ledger: Ledger) -> None:
    """Create the extra preset's table/view in the copied v1 ledger.

    The checked-in fixture predates the ``widgets`` preset, so after adding that
    preset to the ledger's config the live database needs its kind's DDL, which
    a fresh ``tm init`` would have created.  Only this kind's generated
    statements run; the v1 molbio tables stay exactly as the legacy tool built
    them.
    """
    statements = [
        statement
        for statement in kind_statements(ledger.schema)
        if "entity_widget" in {statement.name, statement.table}
    ]
    statements += [
        statement
        for statement in view_statements(ledger.schema)
        if statement.name == "v_entity_widget"
    ]
    assert statements, "the widgets preset produced no entity_widget DDL"
    ledger.driver.execute_many([statement.sql for statement in statements])
    ledger.driver.commit("test: create the widgets kind")


def _load_molbio_step():
    spec = importlib.util.spec_from_file_location("molbio_1_to_2_f1", MOLBIO_STEP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture_shape(dolt: str, ledger: Path) -> dict[str, Any]:
    """The logical shape of a ledger: fingerprint, table/view list, test count."""

    def rows(sql: str) -> list[dict[str, Any]]:
        result = subprocess.run(
            [dolt, "sql", "--result-format", "json", "-q", sql],
            cwd=str(ledger),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout).get("rows", [])

    meta = {
        str(row["key"]): str(row["value"])
        for row in rows("SELECT `key`, `value` FROM `ledger_meta`")
    }
    objects = rows(
        "SELECT `table_name` AS `name`, `table_type` AS `kind` "
        "FROM `information_schema`.`tables` WHERE `table_schema` = DATABASE()"
    )
    (generated,) = rows("SELECT COUNT(*) AS `n` FROM `dolt_tests`")
    return {
        "fingerprint": meta.get("fingerprint"),
        "tables": sorted(
            str(row["name"])
            for row in objects
            if str(row["kind"]).upper() == "BASE TABLE"
        ),
        "views": sorted(
            str(row["name"]) for row in objects if str(row["kind"]).upper() == "VIEW"
        ),
        "dolt_tests": int(generated["n"]),
    }


def _load_build_fixtures():
    spec = importlib.util.spec_from_file_location(
        "tetramark_build_fixtures", BUILD_FIXTURES
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_rebuilt_molbio_v1(out: Path) -> dict[str, Any]:
    """Build the molbio-1 fixture under ``out``; once per pytest session.

    The build needs ``git``, ``uv`` and ``dolt``, the legacy commit in this
    clone, and either network or a warm uv cache.  A machine that cannot
    materialise the legacy checkout skips the drift guard instead of failing.
    These checks run for every caller attempt, so a skip is never published
    and every worker skips with the same message.  The builder writes to a
    path that does not exist yet, as it always did.
    """
    builder = _load_build_fixtures()
    missing = [name for name in ("git", "uv", "dolt") if shutil.which(name) is None]
    if missing:
        pytest.skip(f"cannot rebuild the molbio-1 fixture without: {', '.join(missing)}")
    probe = subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "cat-file",
            "-e",
            f"{builder.LEGACY_COMMIT}^{{commit}}",
        ],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        pytest.skip(
            f"the legacy commit {builder.LEGACY_COMMIT[:12]} is not in this clone"
        )
    result = subprocess.run(
        [sys.executable, str(BUILD_FIXTURES), "--out", str(out / "molbio-v1")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        output = (result.stdout + result.stderr).strip()
        pytest.skip(f"cannot rebuild the molbio-1 fixture here:\n{output[-1200:]}")
    return {}


def _make_base_v1_ledger(factory) -> Ledger:
    """A base-preset ledger whose ``preset_versions`` says base 1."""
    ledger = factory([PRESETS / "base"])
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '{\"base\": 1}' "
        "WHERE `key` = 'preset_versions'"
    )
    ledger.driver.commit("test: preset version 1")
    ledger.read_meta()
    return ledger


SPEC_2_TO_3 = ROOT / "migration" / "spec" / "2-to-3" / "migrate.py"


#: A stock view in its spec-2 shape: cored row + kind fields + alias_list only
#: (no entity/aliquot/quantity/status columns).  The step must recreate it.
SPEC2_STOCK_VIEW = (
    "CREATE VIEW `v_stock_lot` AS\n"
    "SELECT c.`id` AS `id`, c.`kind` AS `kind`, c.`entity_id` AS `entity_id`, "
    "k.`supplier` AS `supplier`, "
    "(SELECT GROUP_CONCAT(`alias` ORDER BY `alias` SEPARATOR ';') FROM `alias` "
    "WHERE `object_type` = 'stock' AND `object_id` = c.`id`) AS `alias_list`\n"
    "FROM `stock_lot` k JOIN `stock` c ON c.`id` = k.`id`"
)


def spec2_ledger(factory, *, populated: bool):
    """A real ledger downgraded to the spec-2 shape, with one extension table.

    The extension feature is gone, so no preset can create ``aliquot_lot``: the
    fixture is a normal init followed by hand SQL, as the ticket allows.
    ``dolt_tests`` is emptied as well, so the step's regenerated tests are
    visibly restored.
    """
    ledger = factory([LEGACY_BASE_V4], name="spec2", id_prefix="77")
    item = ledger.entities.add("item", name="alpha")
    stock = ledger.stocks.add(
        "lot", entity=item["id"], values={"supplier": "acme"}, aliquots=2
    )
    ledger.driver.execute("DROP VIEW `v_stock_lot`")
    ledger.driver.execute(SPEC2_STOCK_VIEW)
    ledger.driver.execute(
        "CREATE TABLE `aliquot_lot` ("
        "`id` VARCHAR(64) NOT NULL, `volume_ul` DECIMAL(10,1), "
        "CONSTRAINT `pk_aliquot_lot` PRIMARY KEY (`id`), "
        "CONSTRAINT `fk_aliquot_lot_id` FOREIGN KEY (`id`) "
        "REFERENCES `aliquot` (`id`))"
    )
    if populated:
        ledger.driver.execute(
            "INSERT INTO `aliquot_lot` (`id`, `volume_ul`) VALUES (%s, 7.5)",
            (stock["aliquots"][0],),
        )
    ledger.driver.execute("DELETE FROM `dolt_tests`")
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '2' WHERE `key` = 'spec_version'"
    )
    ledger.driver.commit("test: simulate a spec-2 ledger")
    ledger.read_meta()
    return ledger, stock


SPEC_3_TO_4 = ROOT / "migration" / "spec" / "3-to-4" / "migrate.py"


BASE_1_TO_2 = ROOT / "migration" / "presets" / "base" / "1-to-2" / "migrate.py"


LIBRARY_1_TO_2 = ROOT / "migration" / "presets" / "library" / "1-to-2" / "migrate.py"


SPEC3_STATUSES = ["pending", "stored", "missing", "consumed"]


def spec3_ledger(factory, *, statuses: list[str] | None = None):
    """A real spec-4 ledger downgraded to the spec-3 generated shape.

    The presets stay loadable (they already carry ``status_sets``), so the
    fixture is a normal init followed by hand SQL plus the legacy ``statuses:``
    key in ``ledger.yaml`` and its ``ledger_meta`` copy, as the ticket allows.
    The old views are dropped (the step recreates every generated view) and the
    spec-3 status CHECK is put back so the step has something to drop.
    """
    ledger = factory([LEGACY_BASE_V4], name="spec3", id_prefix="77")
    item = ledger.entities.add("item", name="alpha")
    stock = ledger.stocks.add(
        "lot",
        entity=item["id"],
        values={"supplier": "acme"},
        aliquots=2,
        quantity=1,
        unit="ml",
    )
    for statement in view_statements(ledger.schema):
        ledger.driver.execute(f"DROP VIEW `{statement.name}`")
    ledger.driver.execute("ALTER TABLE `aliquot_event` DROP COLUMN `forced`")
    ledger.driver.execute(
        "ALTER TABLE `aliquot` ADD CONSTRAINT `ck_aliquot_status` "
        "CHECK (`status` IN ('pending', 'stored', 'missing', 'consumed'))"
    )
    config_path = ledger.path / "ledger.yaml"
    payload = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    payload["statuses"] = list(statuses or SPEC3_STATUSES)
    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    config_path.write_text(text, encoding="utf-8")
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'ledger_yaml'",
        (text,),
    )
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '3' WHERE `key` = 'spec_version'"
    )
    ledger.driver.commit("test: simulate a spec-3 ledger")
    ledger.read_meta()
    return ledger, stock


def config_payload(ledger: Ledger) -> dict[str, Any]:
    return yaml.safe_load((ledger.path / "ledger.yaml").read_text(encoding="utf-8"))


def write_library_v1_presets(directory: Path) -> Path:
    """Materialise a library-v1 closure on the frozen base v3.

    The repository's ``presets/base.yaml`` is v5 since Tetramark-epn.4 (spec 6),
    so a ledger that reproduces the wave-10 content must start from the frozen
    base v3 copy the preset steps install.  The library copy is the frozen v2
    the step's own counter stops at (the repository copy is v3).
    """
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(BASE_V3, directory / "base.yaml")
    shutil.copyfile(FROZEN_LIBRARY_2, directory / "library.yaml")
    return directory / "library.yaml"


MOLBIO_2_TO_3 = ROOT / "migration" / "presets" / "molbio" / "2-to-3" / "migrate.py"


MOLBIO_2_TO_3_DIR = MOLBIO_2_TO_3.parent


BASE_2_TO_3 = ROOT / "migration" / "presets" / "base" / "2-to-3" / "migrate.py"


CELL_CULTURE_1_TO_2 = (
    ROOT / "migration" / "presets" / "cell_culture" / "1-to-2" / "migrate.py"
)


CELL_CULTURE_1_TO_2_DIR = CELL_CULTURE_1_TO_2.parent


#: Ticket 28 froze the cell_culture v1 content in both step folders: molbio 2 -> 3
#: installs it (its counter stops at 1), cell_culture 1 -> 2 does not.
CELL_CULTURE_V1 = (
    ROOT / "migration" / "presets" / "cell_culture" / "1-to-2" / "cell_culture-1.yaml"
)


CELL_CULTURE_V2 = (
    ROOT / "migration" / "presets" / "cell_culture" / "1-to-2" / "cell_culture-2.yaml"
)


#: What a molbio-v2 ledger records before ticket 27's step.
MOLBIO_V2_VERSIONS = {"base": 2, "molbio": 2}


#: What the molbio 2 -> 3 step records: the bundle plus one key per part.
#: ``base`` stays at 2 (its own step bumps it), exactly like molbio 1 -> 2.
MOLBIO_V3_VERSIONS = {
    "bacteria": 1,
    "base": 2,
    "cell_culture": 1,
    "molbio": 3,
    "nucleic_acids": 1,
    "proteins": 1,
}


#: Every preset copy a molbio ledger needs after the step.  ``cell_culture`` is
#: the frozen v1 (ticket 28 bumped the repository copy to v2), ``bacteria`` the
#: frozen v1 (Tetramark-epn.4 bumped the repository copy to v2), ``proteins`` /
#: ``nucleic_acids`` are the frozen v1s (ticket rq9 bumped the repository copies
#: to v2) and ``base`` is the frozen v3 (the repository copy is v4 with the
#: ``grid96`` -> ``grid8x12`` rename since spec 5); all are compared separately
#: from repository content.
MOLBIO_V3_FILES = (
    "molbio.yaml",
    *[
        f"{part}.yaml"
        for part in PARTS_V3
        if part not in ("bacteria", "cell_culture", "proteins", "nucleic_acids")
    ],
)


def write_molbio_v2_presets(directory: Path) -> Path:
    """Materialise the frozen v2 pair under the flat names ``tm init`` copies."""
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(MOLBIO_V2, directory / "molbio.yaml")
    shutil.copyfile(BASE_V2, directory / "base.yaml")
    return directory / "molbio.yaml"


def molbio_v2_ledger(
    factory, directory: Path, *, name: str = "molbio-v2"
) -> Ledger:
    """A real molbio-v2 ledger, built from the frozen v2 presets.

    The repository's ``presets/`` holds v3, so this is the supported way to
    reproduce what a 0.2.0 ledger carries; the step under test is the only
    thing that may move it to v3.
    """
    ledger = factory([write_molbio_v2_presets(directory)], name=name, real_init=True)
    assert ledger.schema.preset_versions == MOLBIO_V2_VERSIONS
    assert json.loads(ledger.meta["preset_versions"]) == MOLBIO_V2_VERSIONS
    return ledger


def seed_molbio_v2(ledger: Ledger) -> dict[str, Any]:
    """One row per v2 entity kind and every stock kind, with aliquots."""
    construct = ledger.entities.add(
        "protein_construct",
        name="c01",
        values={"sequence": "ATGC", "molecular_weight_da": 12345.67},
    )
    plasmid = ledger.entities.add(
        "plasmid",
        name="p01",
        values={
            "sequence": "ATGG",
            "construct": construct["id"],
            "resistance": "amp",
        },
    )
    strain = ledger.entities.add(
        "bacterial_strain", name="DH5a", values={"genotype": "F- endA1"}
    )
    line = ledger.entities.add(
        "cell_line", name="HEK293T", values={"species": "Homo sapiens"}
    )
    # Spec 5: an in-stock aliquot has a box position, so the seed places its
    # tubes on one slotless shelf (the v2 schema has no per-box views either).
    ledger.boxes.add("shelf", "SEED-SHELF")
    glycerol = ledger.stocks.add(
        "bacterial_glycerol",
        entity=strain["id"],
        values={"strain": "DH5a", "medium": "LB", "glycerol_pct": 25},
        aliquots=2,
        box="SEED-SHELF",
        quantity=500,
        unit="ul",
    )
    prep = ledger.stocks.add(
        "plasmid_prep",
        entity=plasmid["id"],
        values={"concentration_ng_ul": 120.5, "prep_method": "miniprep"},
        aliquots=1,
        box="SEED-SHELF",
        quantity=50,
        unit="ul",
    )
    protein = ledger.stocks.add(
        "protein_prep",
        entity=construct["id"],
        values={"concentration_mg_ml": 1.5},
        aliquots=1,
        box="SEED-SHELF",
        quantity=100,
        unit="ul",
    )
    pellet = ledger.stocks.add(
        "bacterial_pellet",
        entity=plasmid["id"],
        values={"culture_volume_ml": 500, "od600": 2.4},
        aliquots=2,
        box="SEED-SHELF",
        quantity=250,
        unit="ml",
    )
    vial = ledger.stocks.add(
        "cell_vial",
        entity=line["id"],
        values={"passage": 7, "dmso_pct": 10},
        aliquots=1,
        box="SEED-SHELF",
        quantity=1,
        unit="vial",
    )
    cell_pellet = ledger.stocks.add(
        "cell_pellet",
        entity=line["id"],
        values={"cell_count": 1_000_000, "passage": 8},
        aliquots=1,
        box="SEED-SHELF",
        quantity=1,
        unit="tube",
    )
    ledger.aliases.add("stock", glycerol["id"], "OLD-GLY")
    return {
        "construct": construct,
        "plasmid": plasmid,
        "strain": strain,
        "line": line,
        "glycerol": glycerol,
        "prep": prep,
        "protein": protein,
        "pellet": pellet,
        "vial": vial,
        "cell_pellet": cell_pellet,
    }


#: Every table a molbio-v2 ledger has; the step must keep all of them.
MOLBIO_TABLES = (
    "entity",
    "stock",
    "aliquot",
    "alias",
    "entity_protein_construct",
    "entity_plasmid",
    "entity_bacterial_strain",
    "entity_cell_line",
    "stock_bacterial_glycerol",
    "stock_plasmid_prep",
    "stock_protein_prep",
    "stock_bacterial_pellet",
    "stock_cell_vial",
    "stock_cell_pellet",
)


def molbio_row_counts(ledger: Ledger) -> dict[str, int]:
    return row_counts(ledger, MOLBIO_TABLES)


def downgrade_to_spec3(ledger: Ledger) -> None:
    """Turn a spec-4 v2 ledger into the spec-3 shape the spec step upgrades.

    Same downgrade the spec/3-to-4 tests use: drop the generated views, remove
    ``aliquot_event.forced``, restore the global status CHECK, put the default
    ``statuses:`` list back into ``ledger.yaml`` (and its meta copy) and stamp
    ``spec_version = 3``.
    """
    driver = ledger.driver
    statements: list[str | tuple[str, Any]] = [
        f"DROP VIEW `{statement.name}`"
        for statement in view_statements(ledger.schema)
    ]
    statements.extend(
        [
            "ALTER TABLE `aliquot_event` DROP COLUMN `forced`",
            "ALTER TABLE `aliquot` ADD CONSTRAINT `ck_aliquot_status` "
            "CHECK (`status` IN ('pending', 'stored', 'missing', 'consumed'))",
        ]
    )
    config_path = ledger.path / "ledger.yaml"
    payload = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    payload["statuses"] = list(SPEC3_STATUSES)
    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    config_path.write_text(text, encoding="utf-8")
    statements.extend(
        [
            (
                "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'ledger_yaml'",
                (text,),
            ),
            "UPDATE `ledger_meta` SET `value` = '3' WHERE `key` = 'spec_version'",
        ]
    )
    driver.execute_many(statements)
    driver.commit("test: simulate a spec-3 molbio-v2 ledger")
    ledger.read_meta()


def write_cell_culture_v1_presets(directory: Path) -> Path:
    """Materialise a cell_culture-v1 closure from the frozen step copies.

    The repository's ``presets/`` holds cell_culture v2, so the step copy
    shipped next to ``migration/presets/cell_culture/1-to-2/migrate.py`` is the
    only copy of what a pre-ticket-28 ledger carries.  Its includes are the
    wave-10 content: the frozen base v3 (the repository copy is v4 since spec 5)
    plus nucleic_acids 1 and proteins 1 (ticket rq9 bumped the repository copies
    to v2, so their frozen v1 copies sit next to this step's ``migrate.py``),
    which is exactly what a molbio-v3 ledger has.
    """
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(BASE_V3, directory / "base.yaml")
    for part in ("nucleic_acids", "proteins"):
        shutil.copyfile(
            CELL_CULTURE_1_TO_2_DIR / f"{part}-1.yaml", directory / f"{part}.yaml"
        )
    shutil.copyfile(CELL_CULTURE_V1, directory / "cell_culture.yaml")
    return directory / "cell_culture.yaml"


def cell_culture_v1_ledger(
    factory, directory: Path, *, name: str = "cell-culture-v1"
) -> Ledger:
    """A real cell_culture-v1 ledger built from the frozen step copy."""
    ledger = factory(
        [write_cell_culture_v1_presets(directory)], name=name, real_init=True
    )
    assert ledger.schema.preset_versions == {
        "base": 3,
        "cell_culture": 1,
        "nucleic_acids": 1,
        "proteins": 1,
    }
    return ledger


PROTEINS_1_TO_2 = ROOT / "migration" / "presets" / "proteins" / "1-to-2" / "migrate.py"


PROTEINS1_TO_2_DIR = PROTEINS_1_TO_2.parent


PROTEINS_2 = PROTEINS1_TO_2_DIR / "proteins-2.yaml"


NUCLEIC_ACIDS_1_TO_2 = (
    ROOT / "migration" / "presets" / "nucleic_acids" / "1-to-2" / "migrate.py"
)


NUCLEIC_ACIDS_1_TO_2_DIR = NUCLEIC_ACIDS_1_TO_2.parent


NUCLEIC_ACIDS_2 = NUCLEIC_ACIDS_1_TO_2_DIR / "nucleic_acids-2.yaml"


#: The frozen v1 copies ticket rq9 retrofitted into the wave-10 steps: a molbio
#: ledger before the pattern steps carries these exact files.
FROZEN_PROTEINS_1 = (
    ROOT / "migration" / "presets" / "cell_culture" / "1-to-2" / "proteins-1.yaml"
)


FROZEN_NUCLEIC_ACIDS_1 = (
    ROOT
    / "migration"
    / "presets"
    / "cell_culture"
    / "1-to-2"
    / "nucleic_acids-1.yaml"
)


#: ``preset_versions`` of a molbio-v3 ledger before ticket rq9: base 4 (the
#: spec-5 rename ran), cell_culture 2, proteins/nucleic_acids still 1.
PATTERN_V1_VERSIONS = {
    "bacteria": 1,
    "base": 4,
    "cell_culture": 2,
    "molbio": 3,
    "nucleic_acids": 1,
    "proteins": 1,
}


def write_pattern_v1_presets(directory: Path) -> Path:
    """A molbio-v3 closure before ticket rq9 (proteins/nucleic_acids at v1).

    The repository ships proteins 3 / nucleic_acids 3 now, so the ledger's own
    copies come from the frozen v1 files the retrofit steps place; base is the
    frozen v4 (ticket 30's rename already ran), bacteria the frozen v1 and
    cell_culture the frozen v2, the versions the repository shipped before
    Tetramark-epn.4 bumped them.  ``molbio`` itself is unchanged.
    """
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(LEGACY_BASE_V4, directory / "base.yaml")
    shutil.copyfile(FROZEN_BACTERIA_1, directory / "bacteria.yaml")
    shutil.copyfile(FROZEN_CELL_CULTURE_2, directory / "cell_culture.yaml")
    shutil.copyfile(REPO_PRESETS / "molbio.yaml", directory / "molbio.yaml")
    shutil.copyfile(FROZEN_PROTEINS_1, directory / "proteins.yaml")
    shutil.copyfile(FROZEN_NUCLEIC_ACIDS_1, directory / "nucleic_acids.yaml")
    return directory / "molbio.yaml"


def pattern_v1_ledger(factory, directory: Path, *, name: str = "pattern-v1") -> Ledger:
    ledger = factory([write_pattern_v1_presets(directory)], name=name, real_init=True)
    assert ledger.schema.preset_versions == PATTERN_V1_VERSIONS
    assert json.loads(ledger.meta["preset_versions"]) == PATTERN_V1_VERSIONS
    return ledger


def seed_pattern_v1(ledger: Ledger) -> dict[str, Any]:
    """One row per patterned field, then the invalid values a v1 ledger allows.

    The v1 presets have no pattern, so a direct SQL update (committed, so the
    migration sees a clean working set) reproduces rows an old ledger may well
    hold: ``ACGTZ``/``ACGT1`` in nucleotide fields and ``MKW.`` in the protein
    sequence.
    """
    construct = ledger.entities.add(
        "protein_construct",
        name="c01",
        values={
            "sequence": "ACGTN",
            "mature_sequence": "MKWV*",
            "molecular_weight_da": 12345.67,
        },
    )
    plasmid = ledger.entities.add(
        "plasmid",
        name="p01",
        values={"sequence": "ATGG", "construct": construct["id"]},
    )
    oligo = ledger.entities.add("oligo", name="o01", values={"sequence": "ACGTN"})
    ledger.driver.execute(
        "UPDATE `entity_protein_construct` SET `sequence` = 'ACGTZ', "
        "`mature_sequence` = 'MKW.' WHERE `id` = %s",
        (construct["id"],),
    )
    ledger.driver.execute(
        "UPDATE `entity_plasmid` SET `sequence` = 'ACGT1' WHERE `id` = %s",
        (plasmid["id"],),
    )
    ledger.driver.execute(
        "UPDATE `entity_oligo` SET `sequence` = 'ACGTZ' WHERE `id` = %s",
        (oligo["id"],),
    )
    ledger.driver.commit("test: seed rows the v2 patterns reject")
    ledger.read_meta()
    return {"construct": construct, "plasmid": plasmid, "oligo": oligo}


def set_recorded_versions(ledger: Ledger, payload: dict[str, Any], note: str) -> None:
    """Rewrite ``ledger_meta.preset_versions`` to simulate another ledger era."""
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'preset_versions'",
        (json.dumps(payload, sort_keys=True),),
    )
    ledger.driver.commit(f"test: {note}")
    ledger.read_meta()


def load_step_module(script: Path):
    """Import a migration script so a precondition refusal runs in-process."""
    name = f"rq9_{script.parent.parent.name}_{script.parent.name}"
    spec = importlib.util.spec_from_file_location(name, script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


PROTEINS_3_TO_4 = (
    ROOT / "migration" / "presets" / "proteins" / "3-to-4" / "migrate.py"
)


PROTEINS_3_TO_4_DIR = PROTEINS_3_TO_4.parent


PROTEINS_4 = PROTEINS_3_TO_4_DIR / "proteins-4.yaml"


PROTEINS_3 = (
    ROOT / "migration" / "presets" / "proteins" / "2-to-3" / "proteins-3.yaml"
)


#: ``preset_versions`` of the spec-6 closure with proteins still at 3.
PROTEINS_V3_VERSIONS = {
    "bacteria": 2,
    "base": 6,
    "cell_culture": 3,
    "molbio": 3,
    "nucleic_acids": 3,
    "proteins": 3,
}


#: The amino-acid sequence a legacy construct carries in its ``sequence``.
CONSTRUCT_AA = "MGSSHHHHHHSSGMVNEVIDINEAVRAYIAQIEGLRAEIGRLDATIATLR"


def write_proteins_v3_presets(directory: Path) -> Path:
    """The spec-6 closure with proteins at v3, before Tetramark-3ht.

    The repository ships proteins 4 now, so the ledger's own copy comes from the
    frozen v3 file the manual ``proteins/2-to-3`` step installs; every other
    part is the current spec-6 copy.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("base", "bacteria", "cell_culture", "molbio"):
        shutil.copyfile(REPO_PRESETS / f"{name}.yaml", directory / f"{name}.yaml")
    shutil.copyfile(NUCLEIC_ACIDS_3, directory / "nucleic_acids.yaml")
    shutil.copyfile(PROTEINS_3, directory / "proteins.yaml")
    return directory / "molbio.yaml"


def proteins_v3_ledger(
    factory, directory: Path, *, name: str = "proteins-v3"
) -> Ledger:
    ledger = factory([write_proteins_v3_presets(directory)], name=name, real_init=True)
    assert ledger.schema.preset_versions == PROTEINS_V3_VERSIONS
    assert json.loads(ledger.meta["preset_versions"]) == PROTEINS_V3_VERSIONS
    return ledger


def seed_amino_acid_construct(ledger: Ledger) -> dict[str, Any]:
    """One construct holding the legacy amino-acid sequence in ``sequence``.

    The v3 preset still validates ``sequence`` as nucleotide, so the row is
    added with a valid value and corrected with SQL: exactly the row the legacy
    import produced and the v3 pattern never saw.
    """
    construct = ledger.entities.add(
        "protein_construct",
        name="gPFD",
        values={"sequence": "ACGTN", "molecular_weight_da": 12345.67},
    )
    ledger.driver.execute(
        "UPDATE `entity_protein_construct` SET `sequence` = %s WHERE `id` = %s",
        (CONSTRUCT_AA, construct["id"]),
    )
    ledger.driver.commit("test: seed the legacy amino-acid construct")
    ledger.read_meta()
    return construct


def write_proteins_v3_base_5_presets(directory: Path) -> Path:
    """A spec-6 closure with proteins 3 still on the **base-5** copy.

    Tetramark-500: the frozen ``proteins-4.yaml`` includes ``base``, so running
    proteins 3 -> 4 on a base-5 closure would pull the capacity change into that
    step's plan.  The step therefore pins ``BASE_VERSION = 6`` and must refuse
    this ledger, naming the manual base step.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("bacteria", "cell_culture", "molbio"):
        shutil.copyfile(REPO_PRESETS / f"{name}.yaml", directory / f"{name}.yaml")
    shutil.copyfile(BASE_5, directory / "base.yaml")
    shutil.copyfile(NUCLEIC_ACIDS_3, directory / "nucleic_acids.yaml")
    shutil.copyfile(PROTEINS_3, directory / "proteins.yaml")
    return directory / "molbio.yaml"


SPEC_4_TO_5 = ROOT / "migration" / "spec" / "4-to-5" / "migrate.py"


#: The base 3 -> 4 preset step and its frozen copies.  It runs on a copy of the
#: spec-4 fixture **after** ``spec/4-to-5``: the ledger formats at spec 5 while
#: its own base copy is still v3 (``grid96``), then the base step renames that
#: kind to ``grid8x12`` and bumps ``preset_versions.base``.
BASE_3_TO_4 = ROOT / "migration" / "presets" / "base" / "3-to-4" / "migrate.py"


BASE4_PRESET = ROOT / "migration" / "presets" / "base" / "3-to-4" / "base-4.yaml"


BASE3_PRESET = ROOT / "migration" / "presets" / "base" / "3-to-4" / "base-3.yaml"


BASE4_COMMIT = "migrate(ledger): base 3 -> 4"


BASE4_TAG = "pre-migrate-base-3"


#: The checked-in spec-4 fixture, built by
#: ``tests/data/ledgers/build_spec4_fixture.py`` from the 0.3.0 checkout
#: (``2aee18b``): ``spec_version=4``, base 3, ``grid96`` still a box kind, the
#: spec-4 per-box-kind views and a consumed tube that keeps its position.
SPEC4_FIXTURE = ROOT / "tests" / "data" / "ledgers" / "spec4-boxes"


BUILD_SPEC4_FIXTURE = ROOT / "tests" / "data" / "ledgers" / "build_spec4_fixture.py"


#: ``dolt_tests`` the 0.3.0 tool generated for base 3 (spec 4).
SPEC4_DOLT_TESTS = 14


#: The spec-5 script's description and the meta bump it makes.
SPEC4_COMMIT = "migrate(ledger): spec 4 -> 5"


SPEC4_TAG = "pre-migrate-spec-4"


CLEARED_NOTE = "spec 4-to-5"


def copy_spec4_fixture(destination: Path) -> Path:
    """Copy the checked-in spec-4 ledger directory to ``destination``."""
    assert (SPEC4_FIXTURE / ".dolt").is_dir(), (
        f"the checked-in spec-4 fixture is missing at {SPEC4_FIXTURE}; "
        f"rebuild it with: uv run python {BUILD_SPEC4_FIXTURE.relative_to(ROOT)}"
    )
    shutil.copytree(SPEC4_FIXTURE, destination)
    return destination


def open_spec4_fixture(
    tmp_path: Path,
    dolt_env: dict[str, str],
    *,
    name: str = "spec4",
) -> Ledger:
    """A fresh copy of the checked-in spec-4 fixture, opened embedded.

    A spec-4 ledger records the fingerprint the 0.3.0 tool computed, so the
    current loader warns about the stale fingerprint; migration steps are the
    supported reader of that shape, so the helper opens it the same way.
    """
    ledger_path = tmp_path / name
    copy_spec4_fixture(ledger_path)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        ledger = open_ledger(ledger_path, env=dolt_env)
    assert ledger.warnings, "a spec-4 ledger must warn about its stale fingerprint"
    assert any("fingerprint does not match" in text for text in ledger.warnings)
    return ledger


def spec4_placed_aliquots(ledger: Ledger) -> list[tuple[str, str | None, str]]:
    """``(box name, slot, aliquot id)`` for every placed aliquot, by id."""
    rows = ledger.driver.query(
        "SELECT a.`id` AS `id`, b.`name` AS `box`, a.`slot` AS `slot` "
        "FROM `aliquot` a JOIN `box` b ON b.`id` = a.`box_id` "
        "ORDER BY a.`id`"
    )
    return [
        (str(row["box"]), row.get("slot"), str(row["id"])) for row in rows
    ]


def spec4_view_names(ledger: Ledger) -> set[str]:
    """Every live view (Dolt stores view names in lowercase)."""
    rows = ledger.driver.query(
        "SELECT `table_name` AS `name` FROM `information_schema`.`tables` "
        "WHERE `table_schema` = DATABASE() AND `table_type` = 'VIEW'"
    )
    return {str(row["name"]) for row in rows}


def spec4_expected_view_names(ledger: Ledger, box_names: set[str]) -> set[str]:
    """The spec-5 view set: generated views + one ``v_box_<name>`` per box."""
    generated = {statement.name.lower() for statement in view_statements(ledger.schema)}
    return generated | {f"v_box_{name}".lower() for name in box_names}


def _assert_refused_without_writing(
    ledger: Ledger,
    script_env: dict[str, str],
    *,
    expected: list[str],
) -> None:
    """The step refuses on both ``--dry-run`` and apply and writes nothing."""
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    views_before = spec4_view_names(ledger)
    for flags in (["--dry-run"], []):
        result = run_python(
            SPEC_4_TO_5, "--ledger", str(ledger.path), *flags, env=script_env
        )
        assert result.returncode == 1, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "refusing to migrate spec 4 -> 5" in output, output
        for fragment in expected:
            assert fragment in output, output
        assert "Nothing was written" in output, output
        # Nothing was written: no commit, no tag, no DDL, counter unchanged.
        assert head(ledger) == head_before
        assert commit_count(ledger) == commits_before
        assert tags(ledger) == {}
        ledger.read_meta()
        assert ledger.meta["spec_version"] == "4"
        assert spec4_view_names(ledger) == views_before


def open_spec5_fixture(
    tmp_path: Path,
    dolt_env: dict[str, str],
    script_env: dict[str, str],
    *,
    name: str = "base-3-to-4",
) -> Ledger:
    """A copy of the spec-4 fixture after ``migration/spec/4-to-5``.

    The base 3 -> 4 step requires spec 5 and a ledger whose own base copy is
    still v3 (``grid96``); that is exactly the state ``spec/4-to-5`` leaves.
    """
    ledger_path = tmp_path / name
    copy_spec4_fixture(ledger_path)
    applied = run_python(SPEC_4_TO_5, "--ledger", str(ledger_path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        ledger = open_ledger(ledger_path, env=dolt_env)
    return ledger


def spec4_fixture_data(dolt: str, ledger: Path) -> dict[str, Any]:
    """The logical data shape of a spec-4 fixture (ids are random UUIDs)."""

    def rows(sql: str) -> list[dict[str, Any]]:
        result = subprocess.run(
            [dolt, "sql", "--result-format", "json", "-q", sql],
            cwd=str(ledger),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout).get("rows", [])

    meta = {
        str(row["key"]): str(row["value"])
        for row in rows("SELECT `key`, `value` FROM `ledger_meta`")
    }
    boxes = [
        (
            str(row["name"]),
            str(row["kind"]),
            # the parent is compared by name: box ids are random UUIDs
            row.get("parent"),
            row.get("parent_slot"),
        )
        for row in rows(
            "SELECT c.`name` AS `name`, c.`kind` AS `kind`, "
            "p.`name` AS `parent`, c.`parent_slot` AS `parent_slot` "
            "FROM `box` c LEFT JOIN `box` p ON p.`id` = c.`parent_box_id` "
            "ORDER BY c.`name`"
        )
    ]
    aliquots = [
        (str(row["box"]), row.get("slot"), str(row["status"]))
        for row in rows(
            "SELECT b.`name` AS `box`, a.`slot` AS `slot`, a.`status` AS `status` "
            "FROM `aliquot` a LEFT JOIN `box` b ON b.`id` = a.`box_id` "
            "ORDER BY b.`name`, a.`slot`, a.`seq`"
        )
    ]
    slots = {
        str(row["box"]): int(row["n"])
        for row in rows(
            "SELECT b.`name` AS `box`, COUNT(s.`label`) AS `n` "
            "FROM `box` b LEFT JOIN `slot` s ON s.`box_id` = b.`id` "
            "GROUP BY b.`name` ORDER BY b.`name`"
        )
    }
    return {
        "meta": {
            key: meta.get(key)
            for key in ("spec_version", "preset_versions", "tetramark_version")
        },
        "boxes": boxes,
        "aliquots": aliquots,
        "slots": slots,
    }


def _load_build_spec4_fixture():
    spec = importlib.util.spec_from_file_location(
        "tetramark_build_spec4_fixture", BUILD_SPEC4_FIXTURE
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_rebuilt_spec4_boxes(out: Path) -> dict[str, Any]:
    """Build the spec-4 fixture under ``out``; once per pytest session.

    The build needs ``git``, ``uv`` and ``dolt``, the legacy commit in this
    clone, and either network or a warm uv cache.  A machine that cannot
    materialise the legacy checkout skips the drift guard instead of failing;
    the migration tests still run from the checked-in copy.  These checks run
    for every caller attempt, so a skip is never published and every worker
    skips with the same message.  The builder writes to a path that does not
    exist yet, as it always did.
    """
    builder = _load_build_spec4_fixture()
    missing = [name for name in ("git", "uv", "dolt") if shutil.which(name) is None]
    if missing:
        pytest.skip(f"cannot rebuild the spec-4 fixture without: {', '.join(missing)}")
    probe = subprocess.run(
        [
            "git",
            "-C",
            str(ROOT),
            "cat-file",
            "-e",
            f"{builder.LEGACY_COMMIT}^{{commit}}",
        ],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        pytest.skip(
            f"the legacy commit {builder.LEGACY_COMMIT[:12]} is not in this clone"
        )
    result = subprocess.run(
        [sys.executable, str(BUILD_SPEC4_FIXTURE), "--out", str(out / "spec4-boxes")],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        output = (result.stdout + result.stderr).strip()
        pytest.skip(f"cannot rebuild the spec-4 fixture here:\n{output[-1200:]}")
    return {}


#: The step folders of one counter: ``migration/spec/`` or
#: ``migration/presets/<name>/``.
STEP_ROOT = ROOT / "migration"


def step_folders(root: Path) -> dict[str, Path]:
    """The ``<n>-to-<n+1>`` folders under ``root``, by name."""
    folders: dict[str, Path] = {}
    if not root.is_dir():
        return folders
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        parts = entry.name.split("-to-")
        if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        folders[entry.name] = entry
    return folders


def preset_version(path: Path) -> int:
    """The ``version:`` a preset file declares."""
    document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return int(document.get("version") or 1)


SPEC_6_TO_7 = ROOT / "migration" / "spec" / "6-to-7" / "migrate.py"


#: The spec-7 ``aliquot_event`` column order the step must produce.
SPEC7_EVENT_COLUMNS = (
    "id",
    "aliquot_id",
    "event",
    "amount",
    "unit",
    "from_box_id",
    "from_slot",
    "to_box_id",
    "to_slot",
    "old_status",
    "new_status",
    "forced",
    "actor",
    "message",
    "at",
)


def spec6_fingerprint(ledger: Ledger) -> str:
    """The fingerprint a spec-6 tool would have written (SPEC_VERSION=6)."""
    saved = model.SPEC_VERSION
    model.SPEC_VERSION = 6
    try:
        return ledger.schema.fingerprint()
    finally:
        model.SPEC_VERSION = saved


def downgrade_to_spec6(
    ledger: Ledger,
    *,
    note: bool = True,
    message: bool = False,
    purpose: bool = True,
    name: str = "spec6",
) -> None:
    """Turn a fresh spec-7 ledger into a spec-6 (or hand-patched) event shape.

    ``note``/``message``/``purpose`` say which event-text columns the ledger
    ends up with: the normal spec-6 shape is ``note + purpose``; the matrix
    tests pick the ambiguous (both) and damaged (neither) shapes from the same
    helper.  The counter and fingerprint are the spec-6 ones, so the ledger
    looks exactly like one written by 0.8.7.

    The spec-9 reversal shape is stripped first: a spec-6 ledger predates it,
    so it never carried ``reverts_event_id`` or its three constraints (the
    second step then re-stamps the counter and fingerprint at spec 6).
    """
    downgrade_to_spec8(ledger, name=name)
    statements: list[Any] = []
    if note and message:
        # The ambiguous hand-patched shape: both text columns exist.
        statements.append(
            "ALTER TABLE `aliquot_event` ADD COLUMN `note` MEDIUMTEXT"
        )
    elif note:
        statements.append(
            "ALTER TABLE `aliquot_event` RENAME COLUMN `message` TO `note`"
        )
    elif not message:
        statements.append("ALTER TABLE `aliquot_event` DROP COLUMN `message`")
    if purpose:
        statements.append(
            "ALTER TABLE `aliquot_event` ADD COLUMN `purpose` MEDIUMTEXT "
            "AFTER `actor`"
        )
    statements.extend(
        [
            "UPDATE `ledger_meta` SET `value` = '6' WHERE `key` = 'spec_version'",
            "UPDATE `ledger_meta` SET `value` = '0.8.7' "
            "WHERE `key` = 'tetramark_version'",
            (
                "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'fingerprint'",
                (spec6_fingerprint(ledger),),
            ),
        ]
    )
    ledger.driver.execute_many(statements)
    ledger.driver.commit(f"test: simulate the spec-6 shape ({name})")
    ledger.read_meta()


def spec6_ledger(factory, *, name: str = "spec6", **shape: bool):
    """A ledger with one stock, one placed tube, and a spec-6 event table."""
    ledger = factory([PRESETS / "base"], name=name, id_prefix="77")
    item = ledger.entities.add("item", name="alpha")
    shelf = ledger.boxes.add("shelf", "SHELF")
    stock = ledger.stocks.add(
        "lot", entity=item["id"], aliquots=1, box="SHELF", quantity=10, unit="ul"
    )
    downgrade_to_spec6(ledger, name=name, **shape)
    return ledger, stock["aliquots"][0]


def add_spec6_event(
    ledger: Ledger,
    alq: str,
    *,
    purpose: str | None,
    note: str | None,
    text_column: str = "note",
) -> None:
    """One hand-written event row with the spec-6 text columns.

    ``text_column`` is ``note`` for the normal spec-6 shape and ``message`` for
    the hand-patched ``message + purpose`` matrix row.
    """
    ledger.driver.execute(
        f"INSERT INTO `aliquot_event` (`aliquot_id`, `event`, `purpose`, "
        f"`{text_column}`) VALUES (%s, 'edit', %s, %s)",
        (alq, purpose, note),
    )


def event_columns_in_order(ledger: Ledger) -> list[str]:
    rows = ledger.driver.query(
        "SELECT `column_name` AS `name` FROM `information_schema`.`columns` "
        "WHERE `table_schema` = DATABASE() AND `table_name` = 'aliquot_event' "
        "ORDER BY `ordinal_position`"
    )
    return [str(row["name"]) for row in rows]


def spec6_guard_message(ledger: Ledger) -> str:
    """The exact LedgerError text the three event paths must raise for spec 6."""
    return (
        "ledger is spec 6, tm is spec "
        f"{model.SPEC_VERSION}: aliquot_event still has the spec-6 "
        "columns (note, purpose). Upgrade it with:\n"
        f"uv run migration/spec/6-to-7/migrate.py --ledger {ledger.path} --apply\n"
        "(dry run without --apply; see migration/spec/6-to-7/README.md)"
    )


SPEC_8_TO_9 = ROOT / "migration" / "spec" / "8-to-9" / "migrate.py"


#: The spec-9 ``aliquot_event`` column order the step must produce.
SPEC9_EVENT_COLUMNS = (
    "id",
    "aliquot_id",
    "event",
    "reverts_event_id",
    "amount",
    "unit",
    "from_box_id",
    "from_slot",
    "to_box_id",
    "to_slot",
    "old_status",
    "new_status",
    "forced",
    "actor",
    "message",
    "at",
)


#: The pre-spec-9 ENUM values, in their original order.
SPEC8_EVENT_VALUES = ("create", "use", "move", "status", "edit")


def spec8_fingerprint(ledger: Ledger) -> str:
    """The fingerprint a spec-8 tool would have written (SPEC_VERSION=8)."""
    saved = model.SPEC_VERSION
    model.SPEC_VERSION = 8
    try:
        return ledger.schema.fingerprint()
    finally:
        model.SPEC_VERSION = saved


def downgrade_to_spec8(
    ledger: Ledger,
    *,
    column: bool = True,
    enum: bool = True,
    constraints: bool = True,
    name: str = "spec8",
) -> None:
    """Turn a fresh spec-9 ledger into the spec-8 event shape.

    ``column``/``enum``/``constraints`` say which pieces of the spec-9 shape the
    fixture drops; the half-patched test keeps one of them to check that the
    step only adds what is missing.  The counter and the fingerprint are the
    spec-8 ones, so the ledger looks exactly like one written by 0.8.52.
    """
    statements: list[Any] = []
    if constraints:
        statements.extend(
            [
                "ALTER TABLE `aliquot_event` DROP FOREIGN KEY "
                "`fk_aliquot_event_reverts_event_id`",
                "ALTER TABLE `aliquot_event` DROP CONSTRAINT "
                "`ck_aliquot_event_reverts_event_id`",
                "ALTER TABLE `aliquot_event` DROP INDEX "
                "`uq_aliquot_event_reverts_event_id`",
            ]
        )
    if enum:
        values = ", ".join(f"'{value}'" for value in SPEC8_EVENT_VALUES)
        statements.append(
            "ALTER TABLE `aliquot_event` MODIFY COLUMN `event` "
            f"ENUM({values}) NOT NULL"
        )
    if column:
        statements.append("ALTER TABLE `aliquot_event` DROP COLUMN `reverts_event_id`")
    statements.extend(
        [
            # A spec-8 ledger never had the two generated reversal rules.
            (
                "DELETE FROM `dolt_tests` WHERE `test_name` IN "
                "('core_revert_event_allowed', 'core_revert_event_unique')",
                None,
            ),
            ("UPDATE `ledger_meta` SET `value` = '8' WHERE `key` = 'spec_version'", None),
            (
                "UPDATE `ledger_meta` SET `value` = '0.8.52' "
                "WHERE `key` = 'tetramark_version'",
                None,
            ),
            (
                "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'fingerprint'",
                (spec8_fingerprint(ledger),),
            ),
        ]
    )
    ledger.driver.execute_many(statements)
    ledger.driver.commit(f"test: simulate the spec-8 shape ({name})")
    ledger.read_meta()


def spec8_ledger(factory, *, name: str = "spec8", **shape: bool):
    """A ledger with one stock, two tubes, and a spec-8 event table."""
    ledger = factory([PRESETS / "base"], name=name, id_prefix="77")
    item = ledger.entities.add("item", name="alpha")
    stock = ledger.stocks.add(
        "lot", entity=item["id"], aliquots=2, quantity=10, unit="ul"
    )
    first, second = stock["aliquots"][:2]
    downgrade_to_spec8(ledger, name=name, **shape)
    return ledger, first, second


def add_spec8_use(ledger: Ledger, alq: str, *, amount: int = 1) -> int:
    """One hand-written ``use`` row in the spec-8 shape; returns its id."""
    ledger.driver.execute(
        "INSERT INTO `aliquot_event` (`aliquot_id`, `event`, `amount`, `unit`) "
        "VALUES (%s, 'use', %s, 'ul')",
        (alq, amount),
    )
    rows = ledger.driver.query(
        "SELECT MAX(`id`) AS `id` FROM `aliquot_event` WHERE `aliquot_id` = %s",
        (alq,),
    )
    return int(rows[0]["id"])


def event_rows(ledger: Ledger) -> list[dict[str, Any]]:
    """Every event row, in id order, without the spec-9 column."""
    return ledger.driver.query(
        "SELECT `id`, `aliquot_id`, `event`, `amount`, `unit`, `from_box_id`, "
        "`from_slot`, `to_box_id`, `to_slot`, `old_status`, `new_status`, "
        "`forced`, `actor`, `message`, `at` FROM `aliquot_event` ORDER BY `id`"
    )


def constraint_names(ledger: Ledger, table: str) -> set[str]:
    rows = ledger.driver.query(
        "SELECT `constraint_name` AS `name` FROM "
        "`information_schema`.`table_constraints` "
        "WHERE `constraint_schema` = DATABASE() AND `table_name` = %s",
        (table,),
    )
    return {str(row["name"]) for row in rows}


def event_column_type(ledger: Ledger) -> str:
    rows = ledger.driver.query(
        "SELECT `column_type` AS `type` FROM `information_schema`.`columns` "
        "WHERE `table_schema` = DATABASE() AND `table_name` = 'aliquot_event' "
        "AND `column_name` = 'event'"
    )
    return str(rows[0]["type"])


def spec9_guard_message(ledger: Ledger) -> str:
    """The exact LedgerError text the reversal path must raise for spec 8."""
    return (
        "ledger is spec 8, tm is spec "
        f"{model.SPEC_VERSION}: aliquot_event has no reversals "
        "(reverts_event_id, revert_use). Upgrade it with:\n"
        f"uv run migration/spec/8-to-9/migrate.py --ledger {ledger.path}\n"
        "(add --dry-run to preview; see migration/spec/8-to-9/README.md)"
    )


PROTEINS_4_TO_5 = (
    ROOT / "migration" / "presets" / "proteins" / "4-to-5" / "migrate.py"
)


PROTEINS_5 = PROTEINS_4_TO_5.parent / "proteins-5.yaml"


PROTEINS_5_TO_6 = (
    ROOT / "migration" / "presets" / "proteins" / "5-to-6" / "migrate.py"
)


PROTEINS_6 = PROTEINS_5_TO_6.parent / "proteins-6.yaml"


NUCLEIC_ACIDS_3_TO_4 = (
    ROOT / "migration" / "presets" / "nucleic_acids" / "3-to-4" / "migrate.py"
)


NUCLEIC_ACIDS_3 = NUCLEIC_ACIDS_3_TO_4.parent / "nucleic_acids-3.yaml"


NUCLEIC_ACIDS_4 = NUCLEIC_ACIDS_3_TO_4.parent / "nucleic_acids-4.yaml"


PROTEINS_V4_VERSIONS = {
    "bacteria": 2,
    "base": 6,
    "cell_culture": 3,
    "molbio": 3,
    "nucleic_acids": 3,
    "proteins": 4,
}


PROTEINS_V5_VERSIONS = {
    "bacteria": 2,
    "base": 6,
    "cell_culture": 3,
    "molbio": 3,
    "nucleic_acids": 3,
    "proteins": 5,
}


NUCLEIC_ACIDS_V3_VERSIONS = {
    "bacteria": 2,
    "base": 6,
    "cell_culture": 3,
    "molbio": 3,
    "nucleic_acids": 3,
    "proteins": 6,
}


def write_proteins_v4_presets(directory: Path) -> Path:
    """The spec-6+ closure with proteins pinned at v4 and nucleic_acids at v3."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("base", "bacteria", "cell_culture", "molbio"):
        shutil.copyfile(REPO_PRESETS / f"{name}.yaml", directory / f"{name}.yaml")
    shutil.copyfile(NUCLEIC_ACIDS_3, directory / "nucleic_acids.yaml")
    shutil.copyfile(PROTEINS_4, directory / "proteins.yaml")
    return directory / "molbio.yaml"


def write_proteins_v5_presets(directory: Path) -> Path:
    """The spec-6+ closure with proteins pinned at v5 and nucleic_acids at v3."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("base", "bacteria", "cell_culture", "molbio"):
        shutil.copyfile(REPO_PRESETS / f"{name}.yaml", directory / f"{name}.yaml")
    shutil.copyfile(NUCLEIC_ACIDS_3, directory / "nucleic_acids.yaml")
    shutil.copyfile(PROTEINS_5, directory / "proteins.yaml")
    return directory / "molbio.yaml"


def write_nucleic_acids_v3_presets(directory: Path) -> Path:
    """The current closure with nucleic_acids pinned at v3 (frozen nucleic_acids-3.yaml)."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("base", "bacteria", "cell_culture", "proteins", "molbio"):
        shutil.copyfile(REPO_PRESETS / f"{name}.yaml", directory / f"{name}.yaml")
    shutil.copyfile(NUCLEIC_ACIDS_3, directory / "nucleic_acids.yaml")
    return directory / "molbio.yaml"
