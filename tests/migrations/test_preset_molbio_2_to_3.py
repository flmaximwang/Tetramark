"""migration/presets/molbio/2-to-3: the oligo tables and the parts bundle.
"""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import open as open_ledger

from conftest import REPO_PRESETS

from ._helpers import (
    ROOT,
    BASE_V3,
    base_args,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    table_names,
    tm_check,
    assert_fingerprint_refreshed,
    MOLBIO_2_TO_3,
    MOLBIO_2_TO_3_DIR,
    CELL_CULTURE_V1,
    MOLBIO_V3_VERSIONS,
    MOLBIO_V3_FILES,
    molbio_v2_ledger,
    seed_molbio_v2,
    molbio_row_counts,
    downgrade_to_spec3,
)


def test_molbio_2_to_3_adds_the_oligo_tables_and_keeps_every_row(
    ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Verify bullet 3, both drivers: dry run, one commit, rows kept, check."""
    ledger = molbio_v2_ledger(ledger_factory, tmp_path / "molbio-v2-presets")
    seeded = seed_molbio_v2(ledger)
    counts_before = molbio_row_counts(ledger)
    assert counts_before["aliquot"] == 8
    copies_before = {
        name: (ledger.path / "presets" / name).read_bytes()
        for name in ("molbio.yaml", "base.yaml")
    }
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    # -- dry run: the oligo DDL, the tag, the part counters; no writes -----
    dry = run_python(
        MOLBIO_2_TO_3, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    out = dry.stdout
    assert "migration: molbio 2 -> 3" in out
    assert "CALL DOLT_TAG('pre-migrate-molbio-2'" in out
    assert "CREATE TABLE `entity_oligo`" in out
    assert "CREATE TABLE `stock_oligo_stock`" in out
    assert "CREATE TABLE `box_incubator`" in out
    assert "\"bacteria\": 1" in out and "\"nucleic_acids\": 1" in out
    assert "\"molbio\": 3" in out
    assert "dolt tests: replace with" in out

    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    assert "entity_oligo" not in table_names(ledger)
    for name, data in copies_before.items():
        assert (ledger.path / "presets" / name).read_bytes() == data, name

    # -- apply: one commit, every counter, every row -----------------------
    applied = run_python(MOLBIO_2_TO_3, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "committed" in applied.stdout
    assert "migrate(ledger): molbio 2 -> 3" in applied.stdout

    reopened = open_ledger(ledger.path, allow_legacy_statuses=True)
    try:
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        assert json.loads(reopened.meta["preset_versions"]) == MOLBIO_V3_VERSIONS
        assert reopened.schema.preset_versions == {
            **MOLBIO_V3_VERSIONS,
            "base": 3,  # the placed copy is base v3; its counter is the base step's
        }

        tables = table_names(reopened)
        for table in (
            "entity_oligo",
            "stock_oligo_stock",
            "v_entity_oligo",
            "v_stock_oligo_stock",
            "box_incubator",
        ):
            assert table in tables, table
        # Spec 5: box kinds have a table but no v_box_<kind> view.
        assert "v_box_incubator" not in tables
        assert molbio_row_counts(reopened) == counts_before
        assert reopened.driver.query(
            "SELECT `alias` FROM `alias` WHERE `object_type` = 'stock' "
            "AND `object_id` = %s",
            (seeded["glycerol"]["id"],),
        ) == [{"alias": "OLD-GLY"}]

        # The ledger's copy is this checkout's v3 content, byte for byte -
        # except cell_culture and base, which the step froze at the versions
        # whose era it belongs to (ticket 28's bump is
        # migration/presets/cell_culture/1-to-2; spec 5's base v4 rename is
        # base/3-to-4).
        for name in MOLBIO_V3_FILES:
            assert (reopened.path / "presets" / name).read_bytes() == (
                REPO_PRESETS / name
            ).read_bytes(), name
        assert (reopened.path / "presets" / "base.yaml").read_bytes() == (
            BASE_V3.read_bytes()
        )
        assert (reopened.path / "presets" / "cell_culture.yaml").read_bytes() == (
            ROOT / "migration" / "presets" / "molbio" / "2-to-3"
            / "cell_culture-1.yaml"
        ).read_bytes()
        assert (reopened.path / "presets" / "cell_culture.yaml").read_bytes() == (
            CELL_CULTURE_V1.read_bytes()
        )
        # Tetramark-epn.4 bumps the repository bacteria copy to v2; this step
        # records bacteria 1, so it ships the frozen v1.
        assert (reopened.path / "presets" / "bacteria.yaml").read_bytes() == (
            MOLBIO_2_TO_3_DIR / "bacteria-1.yaml"
        ).read_bytes()
        # Ticket rq9's parts stay at v1: the step ships their frozen copies.
        assert (reopened.path / "presets" / "proteins.yaml").read_bytes() == (
            MOLBIO_2_TO_3_DIR / "proteins-1.yaml"
        ).read_bytes()
        assert (reopened.path / "presets" / "nucleic_acids.yaml").read_bytes() == (
            MOLBIO_2_TO_3_DIR / "nucleic_acids-1.yaml"
        ).read_bytes()

        # One commit with the contract message, tagged at the pre-step commit.
        assert commit_count(reopened) == commits_before + 1
        head_after = head(reopened)
        assert head_after != head_before
        assert commit_message(reopened, head_after) == "migrate(ledger): molbio 2 -> 3"
        assert tags(reopened) == {"pre-migrate-molbio-2": head_before}

        # tm check runs the regenerated v3 tests; the schema plan is empty.
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        assert "OK:" in checked.output
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()

    # -- a second run refuses (molbio is already 3) ------------------------
    again = run_python(MOLBIO_2_TO_3, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    output = again.stdout + again.stderr
    assert "refusing to run migration molbio 2 -> 3" in output
    assert "preset_versions[molbio] 3, expected 2" in output
    assert head(ledger) == head_after


def test_molbio_2_to_3_refuses_a_spec3_ledger_and_writes_nothing(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """The bundle copy needs spec 5; a legacy ledger runs the spec steps first."""
    ledger = molbio_v2_ledger(
        embedded_ledger_factory, tmp_path / "molbio-v2-presets", name="legacy"
    )
    seed_molbio_v2(ledger)
    downgrade_to_spec3(ledger)
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    copies_before = {
        name: (ledger.path / "presets" / name).read_bytes()
        for name in ("molbio.yaml", "base.yaml")
    }

    for flags in (["--dry-run"], []):
        result = run_python(
            MOLBIO_2_TO_3, "--ledger", str(ledger.path), *flags, env=script_env
        )
        assert result.returncode == 1, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "refusing to migrate molbio 2 -> 3" in output
        assert "migration/spec/4-to-5" in output
        assert "nothing was written" in output
        # No commit, no tag, no DDL, and the placed copies were restored.
        assert head(ledger) == head_before
        assert commit_count(ledger) == commits_before
        assert tags(ledger) == {}
        assert "entity_oligo" not in table_names(ledger)
        for name, data in copies_before.items():
            assert (ledger.path / "presets" / name).read_bytes() == data, name
