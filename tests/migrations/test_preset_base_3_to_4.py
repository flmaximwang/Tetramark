"""migration/presets/base/3-to-4: the grid96 -> grid8x12 rename.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml
from typer.testing import CliRunner

from tetramark.cli.app import app

from ._helpers import (
    base_args,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    column_names,
    table_names,
    row_count,
    tm_check,
    expected_installed_tests,
    reload_schema,
    BASE_3_TO_4,
    BASE4_PRESET,
    BASE3_PRESET,
    BASE4_COMMIT,
    BASE4_TAG,
    SPEC4_TAG,
    open_spec4_fixture,
    spec4_view_names,
    open_spec5_fixture,
)


def test_base_3_to_4_renames_the_grid_kind_on_a_spec5_ledger(
    tmp_path: Path,
    dolt_env: dict[str, str],
    script_env: dict[str, str],
) -> None:
    """Spec 5 + base 3 -> the box kind, counter, views, check and empty plan."""
    ledger = open_spec5_fixture(tmp_path, dolt_env, script_env)
    try:
        # -- the input state: spec 5, base copy still v3, kind table grid96 ----
        assert ledger.meta["spec_version"] == "5"
        assert ledger.schema.preset_versions == {"base": 3}
        assert (ledger.path / "presets" / "base.yaml").read_bytes() == (
            BASE3_PRESET.read_bytes()
        )
        assert "box_grid96" in table_names(ledger)
        assert "box_grid8x12" not in table_names(ledger)
        views_before = spec4_view_names(ledger)
        boxes_before = {
            str(row["name"]): str(row["kind"])
            for row in ledger.driver.query("SELECT `name`, `kind` FROM `box`")
        }

        head_before = head(ledger)
        commits_before = commit_count(ledger)
        tags_before = tags(ledger)
        assert set(tags_before) == {SPEC4_TAG}

        # -- dry run: the rename plan, the tag, the counter; no writes ---------
        dry = run_python(
            BASE_3_TO_4, "--ledger", str(ledger.path), "--dry-run", env=script_env
        )
        assert dry.returncode == 0, dry.stdout + dry.stderr
        out = dry.stdout
        assert "migration: base 3 -> 4" in out
        assert f"CALL DOLT_TAG('{BASE4_TAG}'" in out
        assert "ALTER TABLE `box_grid96` RENAME TO `box_grid8x12`" in out
        assert "UPDATE `box` SET `kind` = 'grid8x12' WHERE `kind` = 'grid96'" in out
        assert '"base": 4' in out
        assert "dolt tests: replace with" in out
        assert head(ledger) == head_before
        assert commit_count(ledger) == commits_before
        # Only the spec step's restore tag exists; the base step wrote none.
        assert tags(ledger) == tags_before
        # A dry run restores the preset copies it placed: still base v3.
        assert (ledger.path / "presets" / "base.yaml").read_bytes() == (
            BASE3_PRESET.read_bytes()
        )
        assert "box_grid96" in table_names(ledger)

        # -- apply: one commit, the renamed kind, the frozen v4 copy ------------
        applied = run_python(
            BASE_3_TO_4, "--ledger", str(ledger.path), env=script_env
        )
        assert applied.returncode == 0, applied.stdout + applied.stderr
        assert BASE4_COMMIT in applied.stdout
        assert "is now at preset_versions[base] 4" in applied.stdout

        reload_schema(ledger)
        assert json.loads(ledger.meta["preset_versions"]) == {"base": 4}
        assert ledger.schema.preset_versions == {"base": 4}
        assert ledger.meta["fingerprint"] == ledger.schema.fingerprint()
        assert ledger.check_fingerprint(warn=False) is True

        tables = table_names(ledger)
        assert "box_grid8x12" in tables
        assert "box_grid96" not in tables
        assert ledger.driver.query(
            "SELECT DISTINCT `kind` FROM `box` ORDER BY `kind`"
        ) == [
            {"kind": "freezer"},
            {"kind": "grid8x12"},
            {"kind": "grid9x9"},
            {"kind": "rack"},
            {"kind": "shelf"},
        ]
        assert ledger.driver.query(
            "SELECT COUNT(*) AS `n` FROM `box` WHERE `kind` = 'grid96'"
        ) == [{"n": 0}]
        # The per-box views the spec step created are still there and unchanged
        # in shape: the rename changes the kind table, not the box views.
        assert spec4_view_names(ledger) == views_before
        assert column_names(ledger, "v_box_H") == {"row"} | {
            str(number) for number in range(1, 13)
        }
        assert len(ledger.driver.query("SELECT * FROM `v_box_H`")) == 8
        assert len(ledger.driver.query("SELECT * FROM `v_box_G`")) == 9
        assert len(ledger.driver.query("SELECT * FROM `v_box_R`")) == 10
        assert len(ledger.driver.query("SELECT * FROM `v_box_S`")) == 2
        assert ledger.driver.query("SELECT * FROM `v_box_F`") == []
        # The box names are untouched; only the grid96 rows' kind changed.
        assert {
            str(row["name"]): str(row["kind"])
            for row in ledger.driver.query("SELECT `name`, `kind` FROM `box`")
        } == {
            name: ("grid8x12" if kind == "grid96" else kind)
            for name, kind in boxes_before.items()
        }
        # The ledger now carries the frozen base v4 copy it installed.
        assert (ledger.path / "presets" / "base.yaml").read_bytes() == (
            BASE4_PRESET.read_bytes()
        )
        copy = yaml.safe_load(
            (ledger.path / "presets" / "base.yaml").read_text(encoding="utf-8")
        )
        assert copy["version"] == 4 and "grid8x12" in copy["kinds"]

        # One commit with the contract message, tagged at the pre-step commit.
        assert commit_count(ledger) == commits_before + 1
        head_after = head(ledger)
        assert head_after != head_before
        assert commit_message(ledger, head_after) == BASE4_COMMIT
        assert tags(ledger) == {**tags_before, BASE4_TAG: head_before}
        assert row_count(ledger, "dolt_tests") == expected_installed_tests(ledger)

        # -- validation and reconciliation -------------------------------------
        checked = tm_check(ledger)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        assert "OK:" in checked.output
        planned = CliRunner().invoke(app, [*base_args(ledger), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output

        # A second run refuses: the counter is 4, not 3.
        again = run_python(BASE_3_TO_4, "--ledger", str(ledger.path), env=script_env)
        assert again.returncode == 1, again.stdout + again.stderr
        assert "preset_versions[base] 4, expected 3" in (
            again.stdout + again.stderr
        )
        assert head(ledger) == head_after
    finally:
        ledger.close()


def test_base_3_to_4_refuses_a_spec4_ledger(
    tmp_path: Path,
    dolt_env: dict[str, str],
    script_env: dict[str, str],
) -> None:
    """The base step runs after spec/4-to-5; a spec-4 ledger is refused."""
    ledger = open_spec4_fixture(tmp_path, dolt_env, name="base-before-spec5")
    try:
        head_before = head(ledger)
        commits_before = commit_count(ledger)
        copy_before = (ledger.path / "presets" / "base.yaml").read_bytes()
        for flags in (["--dry-run"], []):
            result = run_python(
                BASE_3_TO_4, "--ledger", str(ledger.path), *flags, env=script_env
            )
            assert result.returncode == 1, result.stdout + result.stderr
            output = result.stdout + result.stderr
            assert "refusing to migrate base 3 -> 4" in output
            assert "migration/spec/4-to-5" in output
            assert "nothing was written" in output
            # No commit, no tag, no DDL; the preset copies were restored.
            assert head(ledger) == head_before
            assert commit_count(ledger) == commits_before
            assert tags(ledger) == {}
            assert "box_grid96" in table_names(ledger)
            assert "box_grid8x12" not in table_names(ledger)
            assert (ledger.path / "presets" / "base.yaml").read_bytes() == copy_before
    finally:
        ledger.close()
