"""migration/spec/2-to-3: drop extension tables, recreate views, regenerate tests.
"""

from __future__ import annotations

from tetramark import __version__
from tetramark.schema.ddl import (
    STOCK_VIEW_COLUMNS,
    view_statements,
)

from ._helpers import (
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
    SPEC_2_TO_3,
    spec2_ledger,
)


def test_spec_2_to_3_drops_the_empty_extension_and_recreates_the_views(
    ledger_factory, script_env: dict[str, str]
) -> None:
    """Verify bullet 3: drop all-NULL extension, spec-3 views, one commit, tag."""
    ledger, _stock = spec2_ledger(ledger_factory, populated=False)
    assert "aliquot_lot" in table_names(ledger)
    assert "aliquots_in_stock" not in column_names(ledger, "v_stock_lot")
    assert row_count(ledger, "dolt_tests") == 0

    head_before = head(ledger)
    commits_before = commit_count(ledger)
    view_count = len(view_statements(ledger.schema))

    applied = run_python(SPEC_2_TO_3, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "migration: spec 2 -> 3" in applied.stdout
    assert "CALL DOLT_TAG('pre-migrate-spec-2'" in applied.stdout
    assert "DROP TABLE IF EXISTS `aliquot_lot`" in applied.stdout
    assert applied.stdout.count("CREATE VIEW") == view_count
    assert "dolt tests: replace with" in applied.stdout
    assert "migrate(ledger): spec 2 -> 3" in applied.stdout

    ledger.read_meta()
    # The extension table is gone; the stock view has the spec-3 columns.
    assert "aliquot_lot" not in table_names(ledger)
    columns = column_names(ledger, "v_stock_lot")
    assert set(STOCK_VIEW_COLUMNS) <= columns
    row = ledger.driver.query(
        "SELECT aliquots_in_stock, aliquots_total, status FROM `v_stock_lot`"
    )[0]
    # They were created without a box, so they are pending, not in stock.
    assert row["aliquots_in_stock"] == 0
    assert row["aliquots_total"] == 2
    assert row["status"] == "depleted"

    # Counter, fingerprint and the regenerated derived tests, in one commit.
    assert ledger.meta["spec_version"] == "3"
    assert ledger.meta["tetramark_version"] == __version__
    assert ledger.meta["fingerprint"] == ledger.schema.fingerprint()
    assert row_count(ledger, "dolt_tests") == expected_installed_tests(ledger)
    assert row_count(ledger, "dolt_tests") > 0
    stale = ledger.driver.query(
        "SELECT COUNT(*) AS `n` FROM `dolt_tests` "
        "WHERE `test_query` LIKE '%aliquot_lot%'"
    )
    assert stale == [{"n": 0}]

    assert commit_count(ledger) == commits_before + 1
    head_after = head(ledger)
    assert commit_message(ledger, head_after) == "migrate(ledger): spec 2 -> 3"
    assert tags(ledger) == {"pre-migrate-spec-2": head_before}

    checked = tm_check(ledger)
    assert checked.exit_code == 0, checked.output
    assert "FAIL" not in checked.output
    assert "OK:" in checked.output

    # A second run refuses: the counter is 3, not 2.
    again = run_python(SPEC_2_TO_3, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "refusing to run migration spec 2 -> 3" in again.stdout + again.stderr
    assert "spec_version 3, expected 2" in again.stdout + again.stderr
    assert head(ledger) == head_after


def test_spec_2_to_3_dry_run_writes_nothing(
    embedded_ledger_factory, script_env: dict[str, str]
) -> None:
    """Verify bullet 3: ``--dry-run`` prints the plan and writes nothing."""
    ledger, _stock = spec2_ledger(embedded_ledger_factory, populated=False)
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    view_count = len(view_statements(ledger.schema))

    result = run_python(
        SPEC_2_TO_3, "--ledger", str(ledger.path), "--dry-run", env=script_env
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "dry run:" in result.stdout
    assert "DROP TABLE IF EXISTS `aliquot_lot`" in result.stdout
    assert result.stdout.count("CREATE VIEW") == view_count
    assert result.stdout.count("DROP VIEW IF EXISTS") == view_count
    assert "'spec_version', '3'" in result.stdout

    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {}
    ledger.read_meta()
    assert ledger.meta["spec_version"] == "2"
    assert "aliquot_lot" in table_names(ledger)
    assert "aliquots_in_stock" not in column_names(ledger, "v_stock_lot")


def test_spec_2_to_3_refuses_a_populated_extension_and_writes_nothing(
    embedded_ledger_factory, script_env: dict[str, str]
) -> None:
    """Verify bullet 3: a populated extension table is listed, nothing is written."""
    ledger, _stock = spec2_ledger(embedded_ledger_factory, populated=True)
    head_before = head(ledger)
    commits_before = commit_count(ledger)

    for flags in (["--dry-run"], []):
        result = run_python(
            SPEC_2_TO_3, "--ledger", str(ledger.path), *flags, env=script_env
        )
        assert result.returncode == 1, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "refusing to migrate spec 2 -> 3" in output
        # The offending table and column are named, with the value it holds.
        assert "aliquot_lot.volume_ul" in output
        assert "7.5" in output
        assert "Move those properties to the stock kind first" in output
        # Nothing was written: no commit, no tag, no DDL, counter unchanged.
        assert head(ledger) == head_before
        assert commit_count(ledger) == commits_before
        assert tags(ledger) == {}
        ledger.read_meta()
        assert ledger.meta["spec_version"] == "2"
        assert "aliquot_lot" in table_names(ledger)
        assert row_count(ledger, "aliquot_lot") == 1
        assert "aliquots_in_stock" not in column_names(ledger, "v_stock_lot")
