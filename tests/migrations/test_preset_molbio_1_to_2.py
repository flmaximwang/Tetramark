"""migration/presets/molbio/1-to-2: renames, glycerol move and vendored preset.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from tetramark.core.ledger import open as open_ledger
from tetramark.schema.diff import plan

from ._helpers import (
    ROOT,
    MOLBIO_STEP,
    BASE_V2,
    MOLBIO_V2,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    column_names,
    table_names,
    row_count,
    assert_fingerprint_refreshed,
    tm_check_open,
    reload_schema,
    MOLBIO_V1_FIXTURE,
    BUILD_FIXTURES,
    copy_molbio_v1,
    open_copied_molbio_v1,
    seed_molbio_v1,
    _write_widgets_preset,
    _create_widgets_kind,
    _load_molbio_step,
    fixture_shape,
)


def test_molbio_1_to_2_migrates_renames_moves_glycerol_and_vendors_the_preset(
    molbio_v1_ledger, script_env: dict[str, str]
) -> None:
    """Verify bullet 2, both drivers: renames, data move, metadata, files, check."""
    ledger = molbio_v1_ledger
    seed_molbio_v1(ledger)
    preset_copy = ledger.path / "presets" / "molbio.yaml"
    preset_before = preset_copy.read_bytes()
    assert yaml.safe_load(preset_before)["version"] == 1
    assert ledger.schema.preset_versions == {"base": 1, "molbio": 1}
    assert ledger.meta["tetramark_version"] == "0.1.2"  # built by the legacy tool
    assert ledger.meta["spec_version"] == "2"
    assert "aliquot_bacterial" in table_names(ledger)

    head_before = head(ledger)
    commits_before = commit_count(ledger)

    # -- dry run: full plan, the data move spliced at its safe point, no writes
    dry = run_python(
        MOLBIO_STEP, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    out = dry.stdout
    assert "migration: molbio 1 -> 2" in out
    assert "CALL DOLT_TAG('pre-migrate-molbio-1'" in out
    assert "dolt tests: replace with" in out
    assert "after commit:" in out
    add_at = out.index("ADD COLUMN `glycerol_pct`")
    copy_at = out.index("UPDATE `stock_bacterial_glycerol`")
    drop_at = out.index("DROP TABLE IF EXISTS `aliquot_bacterial`")
    assert add_at < copy_at < drop_at, out
    # The extension rows are keyed by aliquot id: the join goes through aliquot.
    assert "JOIN `aliquot` AS `a` ON `a`.`stock_id` = `s`.`id`" in out
    assert "JOIN `aliquot_bacterial` AS `e` ON `e`.`id` = `a`.`id`" in out
    assert "SET `s`.`glycerol_pct` = `e`.`glycerol_pct`" in out

    # Nothing was written: DDL, tag, meta and the ledger's preset copy.
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    assert preset_copy.read_bytes() == preset_before
    ledger.read_meta()
    assert json.loads(ledger.meta["preset_versions"]) == {"base": 1, "molbio": 1}
    assert "aliquot_bacterial" in table_names(ledger)

    # -- apply -------------------------------------------------------------
    applied = run_python(MOLBIO_STEP, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "committed" in applied.stdout
    assert "migrate(ledger): molbio 1 -> 2" in applied.stdout
    assert "post-commit: replaced molbio.yaml" in applied.stdout

    # The ledger is still spec 3 (its ledger.yaml keeps statuses: until
    # migration/spec/3-to-4), so reopen it through the migration path.
    reopened = open_ledger(
        ledger.path, allow_legacy_statuses=True
    )
    try:
        # The vendored v2 copy reopens without a fingerprint warning.
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        assert reopened.schema.preset_versions == {"base": 2, "molbio": 2}
        assert reopened.meta["fingerprint"] == reopened.schema.fingerprint()
        # The step bumps only its own preset: base's counter is bumped by
        # migration/presets/base/1-to-2, which is a separate (idempotent) step.
        assert json.loads(reopened.meta["preset_versions"]) == {
            "base": 1,
            "molbio": 2,
        }

        # Renamed tables exist, old ones and the extension table are gone.
        tables = table_names(reopened)
        for renamed in (
            "entity_protein_construct",
            "entity_bacterial_strain",
            "entity_cell_line",
            "stock_bacterial_glycerol",
            "stock_bacterial_pellet",
            "stock_cell_vial",
            "stock_cell_pellet",
        ):
            assert renamed in tables, renamed
            assert f"v_{renamed}" in tables, f"v_{renamed}"
        for gone in (
            "entity_construct",
            "entity_strain",
            "stock_bacterial",
            "stock_pellet",
            "aliquot_bacterial",
        ):
            assert gone not in tables, gone
        # No per-stock extension table is left; aliquot/_event are core.
        assert {name for name in tables if name.startswith("aliquot_")} == {
            "aliquot_event"
        }

        # Every row is kept, under its new name.
        assert row_count(reopened, "entity") == 3
        assert row_count(reopened, "stock") == 5
        assert row_count(reopened, "aliquot") == 7
        assert reopened.driver.query(
            "SELECT `id`, `kind` FROM `entity` ORDER BY `id`"
        ) == [
            {"id": "E1", "kind": "protein_construct"},
            {"id": "E2", "kind": "plasmid"},
            {"id": "E3", "kind": "bacterial_strain"},
        ]
        assert {
            row["id"]: row["kind"]
            for row in reopened.driver.query("SELECT `id`, `kind` FROM `stock`")
        } == {
            "S1": "bacterial_glycerol",
            "S2": "bacterial_glycerol",
            "S3": "plasmid_prep",
            "S4": "protein_prep",
            "S5": "bacterial_pellet",
        }
        # glycerol_pct now lives on the stock, per stock (not per tube).
        assert {
            row["id"]: str(row["glycerol_pct"])
            for row in reopened.driver.query(
                "SELECT `id`, `glycerol_pct` FROM `stock_bacterial_glycerol` "
                "ORDER BY `id`"
            )
        } == {"S1": "25.00", "S2": "15.00"}
        assert reopened.driver.query(
            "SELECT `strain`, `medium` FROM `stock_bacterial_glycerol` "
            "WHERE `id` = 'S2'"
        ) == [{"strain": "BL21(DE3)", "medium": "TB"}]
        # Aliases and the renamed entity fields survive.
        assert reopened.driver.query("SELECT `alias` FROM `alias`") == [
            {"alias": "OLD-C1"}
        ]
        assert reopened.driver.query(
            "SELECT `name`, `sequence` FROM `entity_protein_construct`"
        ) == [{"name": "c01", "sequence": "ATGC"}]

        # The generated dolt_tests were regenerated from v2 in the same commit:
        # none still references a table/kind that the commit renamed or dropped.
        stale = reopened.driver.query(
            "SELECT COUNT(*) AS `n` FROM `dolt_tests` WHERE "
            "`test_query` LIKE '%entity_construct%' "
            "OR `test_query` LIKE '%stock_bacterial`%' "
            "OR `test_query` LIKE '%aliquot_bacterial%'"
        )
        assert stale == [{"n": 0}]
        assert row_count(reopened, "dolt_tests") == len(
            reopened.check().results
        )

        # One commit, contract message, tag on the pre-migration commit.
        assert commit_count(reopened) == commits_before + 1
        head_after = head(reopened)
        assert head_after != head_before
        assert commit_message(reopened, head_after) == "migrate(ledger): molbio 1 -> 2"
        assert tags(reopened) == {"pre-migrate-molbio-1": head_before}

        # Ticket 20: the ledger's own copy is the repository v2 preset, byte
        # for byte, and base.yaml is unchanged.
        assert (reopened.path / "presets" / "molbio.yaml").read_bytes() == (
            MOLBIO_V2.read_bytes()
        )
        assert yaml.safe_load(
            (reopened.path / "presets" / "molbio.yaml").read_text(encoding="utf-8")
        )["version"] == 2
        # base is frozen v2 here: the repository copy is v3 nowadays, and this
        # step must still install the version its counter reaches.
        assert (reopened.path / "presets" / "base.yaml").read_bytes() == (
            BASE_V2.read_bytes()
        )

        # tm check runs the regenerated tests: no FAIL, no stale-table error.
        checked = tm_check_open(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        assert "OK:" in checked.output
    finally:
        reopened.close()

    # -- a second run refuses (the counter is 2, not 1) --------------------
    again = run_python(MOLBIO_STEP, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "refusing to run migration molbio 1 -> 2" in again.stdout + again.stderr
    assert "preset_versions[molbio] 2, expected 1" in again.stdout + again.stderr
    assert head(ledger) == head_after


def test_molbio_1_to_2_refuses_conflicting_glycerol_and_writes_nothing(
    molbio_v1_ledger, script_env: dict[str, str]
) -> None:
    """Verify bullet 3: per-stock disagreement refuses, listing the stock."""
    ledger = molbio_v1_ledger
    seed_molbio_v1(ledger)
    ledger.driver.execute(
        "UPDATE `aliquot_bacterial` SET `glycerol_pct` = 30 WHERE `id` = 'S1.2'"
    )
    ledger.driver.commit("test: aliquots of S1 disagree on glycerol_pct")
    ledger.read_meta()

    preset_before = (ledger.path / "presets" / "molbio.yaml").read_bytes()
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    for flags in (["--dry-run"], []):
        result = run_python(
            MOLBIO_STEP, "--ledger", str(ledger.path), *flags, env=script_env
        )
        assert result.returncode == 1, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "refusing to migrate molbio 1 -> 2" in output
        assert "disagree on glycerol_pct" in output
        # The offending stock is listed with both values.
        assert "S1" in output
        assert "25.00" in output and "30.00" in output
        # Nothing was written: no commit, no tag, no DDL, no file change.
        assert head(ledger) == head_before
        assert commit_count(ledger) == commits_before
        assert tags(ledger) == {}
        assert (ledger.path / "presets" / "molbio.yaml").read_bytes() == preset_before
        ledger.read_meta()
        assert json.loads(ledger.meta["preset_versions"]) == {"base": 1, "molbio": 1}
        assert "entity_construct" in table_names(ledger)
        assert "aliquot_bacterial" in table_names(ledger)


def test_molbio_1_to_2_refuses_a_destructive_plan_and_writes_nothing(
    molbio_v1_ledger, script_env: dict[str, str]
) -> None:
    """F1a: a plan with a destructive step is refused, never executed.

    ``tm schema apply`` refuses this same plan without ``--allow-destructive``;
    the step must not execute it silently.  A hand-added column that the v2
    schema does not know is planned as ``[destructive] drop_column``.
    """
    ledger = molbio_v1_ledger
    seed_molbio_v1(ledger)
    ledger.driver.execute(
        "ALTER TABLE `entity_construct` ADD COLUMN `legacy_note` VARCHAR(64)"
    )
    ledger.driver.execute(
        "UPDATE `entity_construct` SET `legacy_note` = 'keep me' WHERE `id` = 'E1'"
    )
    ledger.driver.commit("test: hand-added column on a v1 kind table")
    ledger.read_meta()

    preset_before = (ledger.path / "presets" / "molbio.yaml").read_bytes()
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    for flags in (["--dry-run"], []):
        result = run_python(
            MOLBIO_STEP, "--ledger", str(ledger.path), *flags, env=script_env
        )
        assert result.returncode == 1, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "refusing to migrate molbio 1 -> 2" in output
        assert "destructive step(s)" in output
        assert "drop_column" in output
        assert "legacy_note" in output
        assert "DROP COLUMN `legacy_note`" in output
        assert "tm schema apply --allow-destructive" in output
        # Refused before writing: no commit, no tag, no DDL, no file change.
        assert head(ledger) == head_before
        assert commit_count(ledger) == commits_before
        assert tags(ledger) == {}
        assert (ledger.path / "presets" / "molbio.yaml").read_bytes() == preset_before
        ledger.read_meta()
        assert json.loads(ledger.meta["preset_versions"]) == {"base": 1, "molbio": 1}
        assert "legacy_note" in column_names(ledger, "entity_construct")
        assert ledger.driver.query(
            "SELECT `legacy_note` FROM `entity_construct` WHERE `id` = 'E1'"
        ) == [{"legacy_note": "keep me"}]


def test_molbio_1_to_2_refuses_a_directory_preset_copy(
    molbio_v1_ledger, script_env: dict[str, str]
) -> None:
    """Vendoring writes ``presets/<name>.yaml``; a directory copy would win on
    reopen (``<name>/`` is the first candidate), so the step refuses first."""
    ledger = molbio_v1_ledger
    copies = ledger.path / "presets"
    document = (copies / "molbio.yaml").read_bytes()
    (copies / "molbio.yaml").unlink()
    (copies / "molbio").mkdir()
    (copies / "molbio" / "preset.yaml").write_bytes(document)
    reopenable = open_copied_molbio_v1(ledger.path)
    reopenable.close()

    head_before = head(ledger)
    result = run_python(
        MOLBIO_STEP, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "refusing to migrate molbio 1 -> 2" in output
    assert "is a directory" in output
    assert "molbio" in output
    assert head(ledger) == head_before
    assert tags(ledger) == {}


def test_molbio_1_to_2_keeps_other_presets_in_the_target_schema_and_ledger(
    molbio_v1_ledger, script_env: dict[str, str], tmp_path: Path
) -> None:
    """F1b: a ledger loading another preset keeps its kind table and version.

    ``target_schema`` builds its preset list from the ledger's own list: molbio
    and base come from the repository v2/v1 files, the ``widgets`` preset (and
    its include closure) from ``<ledger>/presets/``.  The plan is additive, the
    ``entity_widget`` table (and its row) survives, and ``preset_versions``
    still records ``widgets``.
    """
    extra = _write_widgets_preset(tmp_path / "presets-src")
    ledger = molbio_v1_ledger
    # Give the copied fixture a second preset the way `tm init -p molbio -p
    # widgets` would have: its own copy under presets/ plus a ledger.yaml entry.
    widgets_copy = ledger.path / "presets" / "widgets.yaml"
    widgets_copy.write_bytes(extra.read_bytes())
    config_path = ledger.path / "ledger.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["presets"] = [*config["presets"], "widgets"]
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    reload_schema(ledger)
    _create_widgets_kind(ledger)
    # The legacy build recorded only its original presets; record the extra
    # preset's version so the ledger describes the presets it actually loads.
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'preset_versions'",
        (json.dumps({"base": 1, "molbio": 1, "widgets": 1}),),
    )
    ledger.driver.commit("test: record the widgets preset version")
    ledger.read_meta()
    seed_molbio_v1(ledger)
    widget = ledger.entities.add("widget", name="W1", values={"size": 3})
    widgets_before = widgets_copy.read_bytes()
    assert widgets_before == extra.read_bytes()

    module = _load_molbio_step()
    target = module.target_schema(ledger)
    assert target.preset_versions == {"base": 2, "molbio": 2, "widgets": 1}
    assert "widget" in target.kinds
    schema_plan = plan(ledger, target, renames=module.RENAMES)
    assert schema_plan.destructive == []
    assert ("drop_table", "entity_widget") not in {
        (step.action, step.name) for step in schema_plan.steps
    }

    dry = run_python(
        MOLBIO_STEP, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "DROP TABLE `entity_widget`" not in dry.stdout
    assert "entity_widget" not in dry.stdout  # not even as a planned rename

    head_before = head(ledger)
    applied = run_python(MOLBIO_STEP, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): molbio 1 -> 2" in applied.stdout
    assert head(ledger) != head_before
    # The step vendors molbio/base only; the other preset copy is untouched.
    assert widgets_copy.read_bytes() == widgets_before

    reopened = open_ledger(
        ledger.path, allow_legacy_statuses=True
    )
    try:
        assert "widget" in reopened.schema.kinds
        assert reopened.schema.preset_versions == {
            "base": 2,
            "molbio": 2,
            "widgets": 1,
        }
        # Only molbio's counter is bumped by this step.
        assert json.loads(reopened.meta["preset_versions"]) == {
            "base": 1,
            "molbio": 2,
            "widgets": 1,
        }
        assert "entity_widget" in table_names(reopened)
        assert reopened.driver.query(
            "SELECT `id`, `kind` FROM `entity` WHERE `kind` = 'widget'"
        ) == [{"id": widget["id"], "kind": "widget"}]
        assert reopened.driver.query("SELECT `size` FROM `entity_widget`") == [
            {"size": 3}
        ]
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        checked = tm_check_open(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
    finally:
        reopened.close()


def test_molbio_v1_fixture_matches_its_builder(
    rebuilt_molbio_v1: Path, dolt_binary: str, tmp_path: Path
) -> None:
    """The checked-in ledger still has the shape the builder produces.

    Compares the **logical** shape — schema fingerprint, table/view list and
    ``dolt_tests`` count — plus the checked-in preset files, never the ``.dolt``
    bytes (Dolt timestamps commit hashes).  The checked-in copy is queried from
    a temporary copy so the repository's fixture directory is never written to.
    """
    checked_in = copy_molbio_v1(tmp_path / "checked-in")
    checked = fixture_shape(dolt_binary, checked_in)
    fresh = fixture_shape(dolt_binary, rebuilt_molbio_v1)

    differences = [
        f"{key}: checked-in={checked[key]!r}, builder={fresh[key]!r}"
        for key in ("fingerprint", "tables", "views", "dolt_tests")
        if checked[key] != fresh[key]
    ]
    for name in ("ledger.yaml", "presets/base.yaml", "presets/molbio.yaml"):
        checked_file = MOLBIO_V1_FIXTURE / name
        if not checked_file.is_file():
            differences.append(f"{name}: missing from the checked-in fixture")
        elif checked_file.read_bytes() != (rebuilt_molbio_v1 / name).read_bytes():
            differences.append(f"{name}: differs from the builder's file byte for byte")

    assert not differences, (
        "the checked-in molbio-1 fixture no longer matches what "
        f"{BUILD_FIXTURES.relative_to(ROOT)} produces from the legacy checkout:\n"
        "  - "
        + "\n  - ".join(differences)
        + f"\nRebuild it with: uv run python "
        f"{BUILD_FIXTURES.relative_to(ROOT)} --force"
    )
    # ... and it is still the v1 shape the step needs, not an empty shell.
    assert checked["fingerprint"]
    assert {
        "entity_construct",
        "entity_strain",
        "stock_bacterial",
        "stock_pellet",
        "aliquot_bacterial",
    } <= set(checked["tables"])
    assert checked["dolt_tests"] > 0
