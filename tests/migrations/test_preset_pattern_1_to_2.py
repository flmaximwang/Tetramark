"""migration/presets/proteins+nucleic_acids/1-to-2: the IUPAC pattern chain.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tetramark.cli.app import app
from tetramark.core.ledger import open as open_ledger
from tetramark.errors import LedgerError
from tetramark.schema.tests_gen import run_check

from ._helpers import (
    LEGACY_BASE_V4,
    base_args,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    row_count,
    assert_fingerprint_refreshed,
    PROTEINS_1_TO_2,
    PROTEINS_2,
    NUCLEIC_ACIDS_1_TO_2,
    NUCLEIC_ACIDS_2,
    FROZEN_NUCLEIC_ACIDS_1,
    PATTERN_V1_VERSIONS,
    pattern_v1_ledger,
    seed_pattern_v1,
    set_recorded_versions,
    load_step_module,
)


def test_pattern_presets_1_to_2_migration_chain(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Ticket rq9: proteins then nucleic_acids, one real ledger end to end.

    One real init keeps this bounded: the refusals (order, spec 5, base 4), the
    dry-run/apply contract (one commit, the restore tag, frozen copies,
    counters), ``tm check`` reporting the rows outside the new patterns with
    their ids, a corrected row passing, and the second-run refusals.
    """
    ledger = pattern_v1_ledger(embedded_ledger_factory, tmp_path / "pattern-v1-presets")
    seeded = seed_pattern_v1(ledger)
    # The v1 content has no pattern tests: these rows pass every check.
    assert ledger.check().passed
    copies_before = {
        name: (ledger.path / "presets" / name).read_bytes()
        for name in ("base.yaml", "proteins.yaml", "nucleic_acids.yaml", "molbio.yaml")
    }

    # -- the order matters: nucleic_acids needs proteins 2 first -------------
    refused = run_python(
        NUCLEIC_ACIDS_1_TO_2, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert refused.returncode == 1, refused.stdout + refused.stderr
    output = refused.stdout + refused.stderr
    assert "refusing to migrate nucleic_acids 1 -> 2" in output
    assert "migration/presets/proteins/1-to-2" in output
    assert "nothing was written" in output

    # -- proteins refusals: spec 5 first, then base 4 ----------------------
    # The same ``plan`` the script runs, in-process (no second real init).
    proteins_step = load_step_module(PROTEINS_1_TO_2).step
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '4' WHERE `key` = 'spec_version'"
    )
    ledger.driver.commit("test: pretend a spec-4 ledger")
    ledger.read_meta()
    head_before_refusals = head(ledger)
    commits_before_refusals = commit_count(ledger)
    with pytest.raises(LedgerError, match="migration/spec/4-to-5"):
        proteins_step.plan(ledger)
    assert head(ledger) == head_before_refusals
    assert commit_count(ledger) == commits_before_refusals

    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '5' WHERE `key` = 'spec_version'"
    )
    ledger.driver.commit("test: back to spec 5")
    ledger.read_meta()
    set_recorded_versions(
        ledger, {**PATTERN_V1_VERSIONS, "base": 3}, "pretend a base-3 ledger"
    )
    with pytest.raises(LedgerError, match="migration/presets/base/3-to-4"):
        proteins_step.plan(ledger)
    set_recorded_versions(ledger, PATTERN_V1_VERSIONS, "restore the base-4 counters")
    for name, data in copies_before.items():
        assert (ledger.path / "presets" / name).read_bytes() == data, name

    head_before = head(ledger)
    commits_before = commit_count(ledger)

    # -- proteins 1 -> 2: dry run, then one commit -------------------------
    dry = run_python(
        PROTEINS_1_TO_2, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "migration: proteins 1 -> 2" in dry.stdout
    assert "CALL DOLT_TAG('pre-migrate-proteins-1'" in dry.stdout
    assert '"proteins": 2' in dry.stdout
    assert "dolt tests: replace with" in dry.stdout
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    for name, data in copies_before.items():
        assert (ledger.path / "presets" / name).read_bytes() == data, name

    applied = run_python(PROTEINS_1_TO_2, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "committed" in applied.stdout
    assert "migrate(ledger): proteins 1 -> 2" in applied.stdout

    proteins_era = open_ledger(ledger.path, allow_legacy_statuses=True)
    try:
        assert_fingerprint_refreshed(proteins_era)
        assert proteins_era.check_fingerprint(warn=False) is True
        expected_versions = {**PATTERN_V1_VERSIONS, "proteins": 2}
        assert json.loads(proteins_era.meta["preset_versions"]) == expected_versions
        assert proteins_era.schema.preset_versions == expected_versions
        # The step places the frozen v2 target; nucleic_acids stays at v1.
        assert (proteins_era.path / "presets" / "proteins.yaml").read_bytes() == (
            PROTEINS_2.read_bytes()
        )
        assert (
            proteins_era.path / "presets" / "nucleic_acids.yaml"
        ).read_bytes() == FROZEN_NUCLEIC_ACIDS_1.read_bytes()
        # The step places the frozen base v4 it reads (spec 6 made the
        # repository base the fixed model, so the era copy is the frozen one).
        assert (proteins_era.path / "presets" / "base.yaml").read_bytes() == (
            LEGACY_BASE_V4.read_bytes()
        )
        # One commit with the contract message, tagged at the pre-step commit.
        assert commit_count(proteins_era) == commits_before + 1
        head_after = head(proteins_era)
        assert head_after != head_before
        assert commit_message(proteins_era, head_after) == (
            "migrate(ledger): proteins 1 -> 2"
        )
        assert tags(proteins_era) == {"pre-migrate-proteins-1": head_before}
        # Every pre-step row survived.
        assert row_count(proteins_era, "entity_protein_construct") == 1
        assert row_count(proteins_era, "entity_plasmid") == 1
        assert row_count(proteins_era, "entity_oligo") == 1

        # ``tm check`` now FAILs on the new pattern tests, naming the rows
        # (the same run_check the CLI calls, with ``-v`` detail queries).
        report = run_check(proteins_era.driver, proteins_era.schema, verbose=True)
        assert not report.passed
        failed = {result.name for result in report.blocking_failures}
        assert {
            "schema_protein_construct_pattern_sequence",
            "schema_protein_construct_pattern_mature_sequence",
            "schema_plasmid_pattern_sequence",
        } <= failed
        detail = {
            (result.name, row["id"], row["value"])
            for result in report.blocking_failures
            for row in result.detail_rows
        }
        assert (
            "schema_protein_construct_pattern_sequence",
            seeded["construct"]["id"],
            "ACGTZ",
        ) in detail
        assert (
            "schema_protein_construct_pattern_mature_sequence",
            seeded["construct"]["id"],
            "MKW.",
        ) in detail
        assert (
            "schema_plasmid_pattern_sequence",
            seeded["plasmid"]["id"],
            "ACGT1",
        ) in detail

        # A corrected row passes again.
        proteins_era.driver.execute(
            "UPDATE `entity_protein_construct` SET `sequence` = 'ACGTN', "
            "`mature_sequence` = 'MKWV*' WHERE `id` = %s",
            (seeded["construct"]["id"],),
        )
        proteins_era.driver.execute(
            "UPDATE `entity_plasmid` SET `sequence` = 'ATGG' WHERE `id` = %s",
            (seeded["plasmid"]["id"],),
        )
        proteins_era.driver.commit("test: correct the sequences")
        proteins_era.read_meta()
        assert proteins_era.check().passed

        # -- nucleic_acids 1 -> 2: dry run, then one commit ----------------
        head_before = head(proteins_era)
        commits_before = commit_count(proteins_era)
        proteins_tag = tags(proteins_era)
        assert set(proteins_tag) == {"pre-migrate-proteins-1"}
        assert proteins_tag["pre-migrate-proteins-1"] != head_before
        dry = run_python(
            NUCLEIC_ACIDS_1_TO_2,
            "--ledger",
            str(ledger.path),
            "--dry-run",
            env=script_env,
        )
        assert dry.returncode == 0, dry.stdout + dry.stderr
        assert "migration: nucleic_acids 1 -> 2" in dry.stdout
        assert "CALL DOLT_TAG('pre-migrate-nucleic_acids-1'" in dry.stdout
        assert '"nucleic_acids": 2' in dry.stdout
        assert "dolt tests: replace with" in dry.stdout
        # The dry run wrote nothing and restored the copies it placed.
        assert head(proteins_era) == head_before
        assert commit_count(proteins_era) == commits_before
        assert tags(proteins_era) == proteins_tag
        assert (proteins_era.path / "presets" / "nucleic_acids.yaml").read_bytes() == (
            FROZEN_NUCLEIC_ACIDS_1.read_bytes()
        )
    finally:
        proteins_era.close()

    applied = run_python(
        NUCLEIC_ACIDS_1_TO_2, "--ledger", str(ledger.path), env=script_env
    )
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): nucleic_acids 1 -> 2" in applied.stdout

    reopened = open_ledger(ledger.path, allow_legacy_statuses=True)
    try:
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        expected_versions = {
            **PATTERN_V1_VERSIONS,
            "proteins": 2,
            "nucleic_acids": 2,
        }
        assert json.loads(reopened.meta["preset_versions"]) == expected_versions
        assert reopened.schema.preset_versions == expected_versions
        assert (reopened.path / "presets" / "nucleic_acids.yaml").read_bytes() == (
            NUCLEIC_ACIDS_2.read_bytes()
        )
        assert (reopened.path / "presets" / "proteins.yaml").read_bytes() == (
            PROTEINS_2.read_bytes()
        )
        assert commit_count(reopened) == commits_before + 1
        head_after = head(reopened)
        assert commit_message(reopened, head_after) == (
            "migrate(ledger): nucleic_acids 1 -> 2"
        )
        assert tags(reopened) == {
            "pre-migrate-proteins-1": proteins_tag["pre-migrate-proteins-1"],
            "pre-migrate-nucleic_acids-1": head_before,
        }

        report = run_check(reopened.driver, reopened.schema, verbose=True)
        assert not report.passed
        assert "schema_oligo_pattern_sequence" in {
            result.name for result in report.blocking_failures
        }
        assert (
            "schema_oligo_pattern_sequence",
            seeded["oligo"]["id"],
            "ACGTZ",
        ) in {
            (result.name, row["id"], row["value"])
            for result in report.blocking_failures
            for row in result.detail_rows
        }
        reopened.driver.execute(
            "UPDATE `entity_oligo` SET `sequence` = 'ACGTN' WHERE `id` = %s",
            (seeded["oligo"]["id"],),
        )
        reopened.driver.commit("test: correct the oligo")
        reopened.read_meta()
        assert reopened.check().passed
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()

    # -- a second run refuses each counter --------------------------------
    again = run_python(PROTEINS_1_TO_2, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[proteins] 2, expected 1" in (
        again.stdout + again.stderr
    )
    again = run_python(
        NUCLEIC_ACIDS_1_TO_2, "--ledger", str(ledger.path), env=script_env
    )
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[nucleic_acids] 2, expected 1" in (
        again.stdout + again.stderr
    )
