"""migration/presets/proteins/3-to-4: a construct sequence is amino acids.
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
    base_args,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    column_names,
    row_count,
    tm_check,
    assert_fingerprint_refreshed,
    load_step_module,
    PROTEINS_3_TO_4,
    PROTEINS_4,
    PROTEINS_V3_VERSIONS,
    CONSTRUCT_AA,
    proteins_v3_ledger,
    seed_amino_acid_construct,
    write_proteins_v3_base_5_presets,
)


def test_proteins_3_to_4_renames_the_construct_length(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Tetramark-3ht: one real spec-6 ledger, dry run then one commit.

    The v3 nucleotide pattern reports the legacy construct; the step places the
    frozen v4 copy, renames ``length_bp`` to ``length_aa`` in place and
    regenerates the tests, so ``tm check`` is green again with the same row.
    """
    ledger = proteins_v3_ledger(
        embedded_ledger_factory, tmp_path / "proteins-v3-presets"
    )
    seeded = seed_amino_acid_construct(ledger)
    report = run_check(ledger.driver, ledger.schema)
    assert not report.passed
    assert "schema_protein_construct_pattern_sequence" in {
        result.name for result in report.blocking_failures
    }
    copies_before = {
        name: (ledger.path / "presets" / f"{name}.yaml").read_bytes()
        for name in PROTEINS_V3_VERSIONS
    }

    # -- a spec-5 ledger refuses: the v4 preset belongs to spec 6 ----------
    commits_pre = commit_count(ledger)
    step = load_step_module(PROTEINS_3_TO_4).step
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '5' WHERE `key` = 'spec_version'"
    )
    ledger.driver.commit("test: pretend a spec-5 ledger")
    ledger.read_meta()
    head_pretend = head(ledger)
    with pytest.raises(LedgerError, match="migration/spec/5-to-6"):
        step.plan(ledger)
    # The refusal wrote nothing: only the test's own commit is new.
    assert head(ledger) == head_pretend
    assert commit_count(ledger) == commits_pre + 1
    assert tags(ledger) == {}
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '6' WHERE `key` = 'spec_version'"
    )
    ledger.driver.commit("test: back to spec 6")
    ledger.read_meta()

    head_before = head(ledger)
    commits_before = commit_count(ledger)

    # -- dry run writes nothing -------------------------------------------
    dry = run_python(
        PROTEINS_3_TO_4, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "migration: proteins 3 -> 4" in dry.stdout
    assert "CALL DOLT_TAG('pre-migrate-proteins-3'" in dry.stdout
    assert "RENAME COLUMN `length_bp` TO `length_aa`" in dry.stdout
    assert '"proteins": 4' in dry.stdout
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    for name, data in copies_before.items():
        assert (ledger.path / "presets" / f"{name}.yaml").read_bytes() == data, name

    # -- apply: exactly one commit ----------------------------------------
    applied = run_python(PROTEINS_3_TO_4, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migrate(ledger): proteins 3 -> 4" in applied.stdout

    reopened = open_ledger(ledger.path)
    try:
        assert_fingerprint_refreshed(reopened)
        assert reopened.check_fingerprint(warn=False) is True
        assert json.loads(reopened.meta["preset_versions"]) == {
            **PROTEINS_V3_VERSIONS,
            "proteins": 4,
        }
        assert (reopened.path / "presets" / "proteins.yaml").read_bytes() == (
            PROTEINS_4.read_bytes()
        )
        assert commit_count(reopened) == commits_before + 1
        assert tags(reopened) == {"pre-migrate-proteins-3": head_before}
        assert commit_message(reopened, head(reopened)) == (
            "migrate(ledger): proteins 3 -> 4"
        )

        columns = column_names(reopened, "entity_protein_construct")
        assert "length_aa" in columns
        assert "length_bp" not in columns
        # The value moved in place: same sequence, same length, no data change.
        rows = reopened.driver.query(
            "SELECT `sequence`, `length_aa` FROM `entity_protein_construct` "
            "WHERE `id` = %s",
            (seeded["id"],),
        )
        assert rows == [
            {"sequence": CONSTRUCT_AA, "length_aa": len(CONSTRUCT_AA)}
        ]
        assert row_count(reopened, "entity_protein_construct") == 1

        # The amino-acid pattern now matches the row: the check is green.
        checked = tm_check(reopened)
        assert checked.exit_code == 0, checked.output
        assert "FAIL" not in checked.output
        planned = CliRunner().invoke(app, [*base_args(reopened), "schema", "plan"])
        assert planned.exit_code == 0, planned.output
        assert "up to date" in planned.output
    finally:
        reopened.close()

    # -- a second run refuses the counter ---------------------------------
    again = run_python(PROTEINS_3_TO_4, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[proteins] 4, expected 3" in (
        again.stdout + again.stderr
    )


def test_proteins_3_to_4_refuses_a_base_5_closure(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Tetramark-500: a base-5 closure must run base/5-to-6 first.

    The refusal is actionable, writes nothing (no commit, no tag) and leaves the
    ledger's proteins copy exactly as it found it.
    """
    ledger = embedded_ledger_factory(
        [write_proteins_v3_base_5_presets(tmp_path / "proteins-v3-base-5-presets")],
        name="proteins-v3-base-5-ledger",
        real_init=True,
    )
    versions = {**PROTEINS_V3_VERSIONS, "base": 5}
    assert ledger.schema.preset_versions == versions
    assert json.loads(ledger.meta["preset_versions"]) == versions
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    proteins_copy = (ledger.path / "presets" / "proteins.yaml").read_bytes()

    result = run_python(PROTEINS_3_TO_4, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "the loaded base copy is version 5, expected 6" in output
    assert "migration/presets/base/5-to-6/README.md" in output
    # Nothing was written: no tag, no commit, and the placed v4 copy was restored.
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    assert (ledger.path / "presets" / "proteins.yaml").read_bytes() == proteins_copy
