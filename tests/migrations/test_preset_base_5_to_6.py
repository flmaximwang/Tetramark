"""migration/presets/base/5-to-6: the manual step and its frozen presets.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import open as open_ledger
from tetramark.errors import LedgerError
from tetramark.migrate import MigrationStep

from conftest import REPO_PRESETS

from ._helpers import (
    ROOT,
    BASE_5,
    BASE_6,
    BASE_5_TO_6_README,
    base_args,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    table_names,
    row_counts,
    tm_check,
    SPEC_4_TO_5,
    BASE_3_TO_4,
)


@pytest.mark.fast
def test_base_5_and_base_6_frozen_copies_keep_versions_and_capacities() -> None:
    """T2: the historical copies cannot drift with the shipped base preset.

    ``4-to-5`` installs the frozen v5 content (a bound on the slotless kinds),
    ``5-to-6`` installs the frozen v6 content (no bound), and the shipped base
    is the v6 file.  The mouse ``cage`` keeps its own capacity 5: a cage's
    occupant limit is a property of the kind, unlike a shelf/freezer/drawer.
    """
    base_5 = yaml.safe_load(BASE_5.read_text(encoding="utf-8"))
    assert base_5["version"] == 5
    for kind, capacity in (("shelf", 12), ("freezer", 6), ("drawer", 1)):
        assert base_5["kinds"][kind]["geometry"] == {
            "type": "slotless",
            "capacity": capacity,
        }, kind
        # The historical descriptions still promise the bound.
        assert "holds" in base_5["kinds"][kind]["description"], kind

    base_6 = yaml.safe_load(BASE_6.read_text(encoding="utf-8"))
    assert base_6["version"] == 6
    for kind in ("shelf", "freezer", "drawer", "incubator"):
        assert base_6["kinds"][kind]["geometry"] == {"type": "slotless"}, kind

    shipped = REPO_PRESETS / "base.yaml"
    assert BASE_6.read_bytes() == shipped.read_bytes()
    assert yaml.safe_load(shipped.read_text(encoding="utf-8"))["version"] == 6

    mouse = yaml.safe_load(
        (REPO_PRESETS / "mouse.yaml").read_text(encoding="utf-8")
    )
    assert mouse["kinds"]["cage"]["geometry"] == {
        "type": "slotless",
        "capacity": 5,
    }


@pytest.mark.fast
def test_manual_base_step_readmes_copy_their_frozen_preset_files() -> None:
    """T3: both manual base steps copy their frozen file, never the checkout's."""
    readme_4_to_5 = (
        ROOT / "migration" / "presets" / "base" / "4-to-5" / "README.md"
    ).read_text(encoding="utf-8")
    assert (
        'cp migration/presets/base/4-to-5/base-5.yaml "$LEDGER/presets/base.yaml"'
        in readme_4_to_5
    )
    assert "cp presets/base.yaml" not in readme_4_to_5
    assert not (BASE_5.parent / "migrate.py").exists()

    readme_5_to_6 = BASE_5_TO_6_README.read_text(encoding="utf-8")
    assert (
        'cp migration/presets/base/5-to-6/base-6.yaml "$LEDGER/presets/base.yaml"'
        in readme_5_to_6
    )
    assert "schema is up to date" in readme_5_to_6
    assert "ledger_meta is stale" in readme_5_to_6
    assert "schema apply" in readme_5_to_6
    assert "apply(schema): refresh ledger_meta" in readme_5_to_6
    # The step is README-only: no runner, no dummy migrate.py.
    assert not (BASE_6.parent / "migrate.py").exists()


def test_base_5_to_6_manual_step_lifts_the_slotless_capacity(
    embedded_ledger_factory, tmp_path: Path
) -> None:
    """T1: a real base-5 ledger refuses the second drawer box until it upgrades.

    Follows ``migration/presets/base/5-to-6/README.md``: copy the frozen v6
    file, plan (up to date + stale meta), apply (one metadata-only commit), then
    the previously refused write succeeds and ``tm check`` still has no FAIL.
    """
    ledger = embedded_ledger_factory(
        [BASE_5], name="base-5-capacity", real_init=True
    )
    assert ledger.schema.preset_versions == {"base": 5}
    ledger.boxes.add("drawer", "DRAWER")
    ledger.boxes.add("rack", "RACK-1", parent="DRAWER")
    with pytest.raises(LedgerError, match=r"box 'DRAWER' is full \(capacity 1"):
        ledger.boxes.add("rack", "RACK-2", parent="DRAWER")

    tables_before = table_names(ledger)
    counts_before = row_counts(ledger, tables_before)
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    # The README's step 1: replace the ledger's copy with the frozen v6 file.
    shutil.copyfile(BASE_6, ledger.path / "presets" / "base.yaml")
    ledger.close()
    reopened = open_ledger(ledger.path)
    try:
        assert reopened.schema.preset_versions == {"base": 6}
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "schema is up to date" in planned.output
        assert "ledger_meta is stale" in planned.output
        applied = CliRunner().invoke(
            app, [*base_args(reopened), "schema", "apply"]
        )
        assert applied.exit_code == 0, applied.output
        assert "Applied" in applied.output
    finally:
        reopened.close()

    migrated = open_ledger(ledger.path)
    try:
        # The counter, fingerprint and ledger.yaml copy moved in one commit.
        assert migrated.schema.preset_versions == {"base": 6}
        assert json.loads(migrated.meta["preset_versions"]) == {"base": 6}
        assert migrated.check_fingerprint(warn=False) is True
        assert commit_count(migrated) == commits_before + 1
        assert commit_message(migrated, head(migrated)) == (
            "apply(schema): refresh ledger_meta"
        )
        assert tags(migrated) == {}
        # No DDL and no row moves: the table set and every row count are intact.
        assert table_names(migrated) == tables_before
        assert row_counts(migrated, tables_before) == counts_before
        assert "capacity" not in (
            migrated.path / "presets" / "base.yaml"
        ).read_text(encoding="utf-8")

        # The write the old bound refused now succeeds.
        migrated.boxes.add("rack", "RACK-2", parent="DRAWER")
        checked = tm_check(migrated)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        planned = CliRunner().invoke(app, [*base_args(migrated), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        migrated.close()


@pytest.mark.fast
def test_manual_step_readme_points_at_the_next_manual_step() -> None:
    """A step behind its ledger names the next (manual) step's README."""
    from tetramark.migrate import manual_step_readme

    def step(kind: str, from_version: int, preset: str | None = None):
        return MigrationStep(
            kind=kind, from_version=from_version, plan=lambda ledger: [], preset=preset
        )

    # spec 4 -> 5 on a spec-5 ledger: the next step is the manual 5 -> 6.
    assert manual_step_readme(step("spec", 4)) == "migration/spec/5-to-6/README.md"
    # A preset step: the next step's README, in the preset's own folder.
    assert (
        manual_step_readme(step("preset", 3, preset="base"))
        == "migration/presets/base/4-to-5/README.md"
    )
    # T5 (Tetramark-500): base 5 -> 6 is the next manual step after 4 -> 5.
    assert (
        manual_step_readme(step("preset", 4, preset="base"))
        == "migration/presets/base/5-to-6/README.md"
    )
    # A scripted next step keeps the plain counter message: there the
    # migrate.py is the thing to run, not a README to follow.
    assert manual_step_readme(step("spec", 3)) is None
    assert manual_step_readme(step("preset", 2, preset="base")) is None


@pytest.mark.fast
def test_the_manual_spec_step_readme_quotes_the_check_and_the_remap() -> None:
    """The README must quote the SQL the spec-6 contract states."""
    from test_fixed_status_model import MIGRATION_CHECK

    readme = (
        ROOT / "migration" / "spec" / "5-to-6" / "README.md"
    ).read_text(encoding="utf-8")

    # The very statement the tool's contract adds, character for character.
    assert MIGRATION_CHECK in readme

    # Every old word of the per-kind vocabularies is remapped, and the README
    # says which fixed name it becomes.
    remap = {
        "planned": "pending",
        "alive": "stored",
        "crossed": "stored",
        "growing": "stored",
        "starved": "stored",
        "lost": "missing",
        "thawed": "consumed",
        "euthanized": "consumed",
        "found_dead": "consumed",
        "transferred": "consumed",
        "cancelled": "consumed",
        "discarded": "consumed",
        "contaminated": "consumed",
    }
    for old, new in remap.items():
        assert f"'{old}'" in readme, old
        assert f"'{new}'" in readme, new

    # One migrated event per remapped aliquot, with the old word in the note.
    assert "migrated: " in readme
    assert "`old_status`" in readme
    assert "`new_status`" in readme
    # The past is never rewritten, and no property is backfilled.
    assert "never rewritten" in readme
    assert "not backfilled" in readme


def test_a_step_behind_its_ledger_points_at_the_manual_readme(
    embedded_ledger_factory, script_env: dict[str, str]
) -> None:
    """A scripted step on a newer ledger refuses and names the next README."""
    ledger = embedded_ledger_factory(
        [REPO_PRESETS / "base.yaml"], name="behind-the-ledger", id_prefix="77"
    )
    # A spec-5 ledger: the spec 4 -> 5 step is behind it.
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '5' WHERE `key` = 'spec_version'"
    )
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = %s WHERE `key` = 'preset_versions'",
        (json.dumps({"base": 4}),),
    )
    ledger.driver.commit("test: pretend a spec-5 ledger at base 4")
    ledger.read_meta()
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    result = run_python(SPEC_4_TO_5, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "refusing to run migration spec 4 -> 5" in output
    assert "migration/spec/5-to-6/README.md" in output
    # Nothing was written: no tag, no commit, no DDL.
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert "pre-migrate-spec-4" not in tags(ledger)

    # The same for a preset step: base 3 -> 4 on a base-4 ledger.
    result = run_python(BASE_3_TO_4, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "refusing to run migration base 3 -> 4" in output
    assert "migration/presets/base/4-to-5/README.md" in output
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
