"""The migration runner: rename map, target guard, dirty worktree, counter,
hooks and post-commit verification.
"""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tetramark import __version__
from tetramark.core.ledger import open as open_ledger
from tetramark.errors import (
    LedgerError,
    UsageError,
)
from tetramark.migrate import (
    MigrationStep,
    counter,
    load_renames,
    open_target,
    run,
)
from tetramark.schema.ddl import table_name
from tetramark.schema.diff import (
    RenameMap,
    apply,
    plan,
)
import tetramark.schema.model as model

from conftest import PRESETS, REPO_PRESETS

from ._helpers import (
    ROOT,
    MIGRATE_SCRIPT,
    MOLBIO_STEP,
    run_python,
    head,
    commit_count,
    commit_message,
    tags,
    column_names,
    table_names,
    row_count,
    downgrade_to_spec1,
    write_step,
    OLD_PRESET,
    NEW_KINDS,
    RENAME_MAP,
    write_preset,
    reload_schema,
    seed_rename_data,
    renamed_from_kinds,
    _make_base_v1_ledger,
    STEP_ROOT,
    step_folders,
    preset_version,
)


def test_failed_step_prints_last_good_commit_and_restore_command(
    ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """Verify contract 5: DDL is not transactional, no commit, report printed."""
    ledger = ledger_factory([PRESETS / "base"])
    downgrade_to_spec1(ledger)
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    script = write_step(
        tmp_path,
        kind="spec",
        from_version=1,
        statements=[
            "CREATE TABLE t21_partial (i INT)",
            "THIS IS NOT SQL",
        ],
    )

    result = run_python(script, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "failed" in output
    assert f"last good commit: {head_before}" in output
    assert f"dolt reset --hard {head_before}" in output
    assert "restore-point tag (unchanged): pre-migrate-spec-1" in output

    # No commit was made, the tag is the restore point, but the first DDL
    # statement did run (Dolt cannot roll DDL back).
    assert head(ledger) == head_before
    assert commit_count(ledger) == commits_before
    assert tags(ledger) == {"pre-migrate-spec-1": head_before}
    ledger.read_meta()
    assert ledger.meta["spec_version"] == "1"
    assert "t21_partial" in table_names(ledger)


def test_preset_step_bumps_preset_versions_counter(
    ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """The helper's preset branch (ticket 22 will use it): counter + message."""
    ledger = ledger_factory([PRESETS / "base"])
    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '{\"base\": 1}' "
        "WHERE `key` = 'preset_versions'"
    )
    ledger.driver.commit("test: preset version 1")
    ledger.read_meta()
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    script = write_step(
        tmp_path,
        kind="preset",
        preset="base",
        from_version=1,
        statements=["UPDATE `alias` SET `alias` = `alias` WHERE 1 = 0"],
    )

    result = run_python(script, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "migrate(ledger): base 1 -> 2" in result.stdout

    ledger.read_meta()
    assert json.loads(ledger.meta["preset_versions"]) == {"base": 2}
    assert ledger.meta["tetramark_version"] == __version__
    assert commit_count(ledger) == commits_before + 1
    head_after = head(ledger)
    assert commit_message(ledger, head_after) == "migrate(ledger): base 1 -> 2"
    assert tags(ledger) == {"pre-migrate-base-1": head_before}

    again = run_python(script, "--ledger", str(ledger.path), env=script_env)
    assert again.returncode == 1, again.stdout + again.stderr
    assert "preset_versions[base] 2, expected 1" in again.stdout + again.stderr


def test_migration_can_run_on_a_branch(
    ledger_factory, script_env: dict[str, str]
) -> None:
    """``--branch``: the commit lands on the branch, the checkout stays put."""
    ledger = ledger_factory([PRESETS / "base"])
    downgrade_to_spec1(ledger)
    ledger.driver.execute("CALL DOLT_BRANCH(%s)", ("upgrade",))
    main_head = head(ledger)

    result = run_python(
        MIGRATE_SCRIPT,
        "--ledger",
        str(ledger.path),
        "--branch",
        "upgrade",
        env=script_env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "branch 'upgrade'" in result.stdout

    # The checked-out branch (`main`) did not move.
    assert head(ledger) == main_head
    ledger.read_meta()
    assert ledger.meta["spec_version"] == "1"

    branch = open_ledger(ledger.path, branch="upgrade")
    try:
        branch.read_meta()
        assert branch.meta["spec_version"] == "2"
        branch_head = head(branch)
        assert branch_head != main_head
        assert commit_message(branch, branch_head) == "migrate(ledger): spec 1 -> 2"
        assert tags(branch) == {"pre-migrate-spec-1": main_head}
    finally:
        branch.close()


def test_rename_map_renames_kind_tables_and_kind_values_without_data_loss(
    ledger_factory, tmp_path: Path
) -> None:
    """Verify bullet 2: map-driven rename == ``renamed_from``, rows preserved."""
    preset_map = tmp_path / "preset_map"
    preset_rf = tmp_path / "preset_renamed_from"
    write_preset(preset_map, OLD_PRESET["kinds"], version=1)
    write_preset(preset_rf, OLD_PRESET["kinds"], version=1)
    ledger_map = ledger_factory([preset_map], name="rename-map")
    ledger_rf = ledger_factory([preset_rf], name="rename-renamed-from")
    for ledger in (ledger_map, ledger_rf):
        seed_rename_data(ledger)

    write_preset(preset_map, NEW_KINDS, version=2, ledger=ledger_map)
    write_preset(preset_rf, renamed_from_kinds(), version=2, ledger=ledger_rf)
    reload_schema(ledger_map)
    reload_schema(ledger_rf)

    plan_map = plan(ledger_map, renames=RenameMap.from_dict(RENAME_MAP))
    plan_rf = plan(ledger_rf)
    assert plan_map.to_dict()["steps"] == plan_rf.to_dict()["steps"]
    assert plan_map.destructive == []

    actions = {(step.action, step.name) for step in plan_map.steps}
    for expected in (
        ("rename_table", "entity_protein_construct"),
        ("rename_table", "stock_bacterial_glycerol"),
        ("rename_column", "entity_protein_construct.dna_sequence"),
        ("rename_column", "stock_bacterial_glycerol.strain_name"),
        ("update_data", "entity"),
        ("update_data", "stock"),
    ):
        assert expected in actions, expected
    # The map reuses the planner: no hand-written SQL for the renames.
    for step in plan_map.steps:
        if step.action == "rename_table":
            assert step.sql.startswith("ALTER TABLE `")
            assert "RENAME TO" in step.sql

    applied = apply(ledger_map, schema_plan=plan_map)
    assert applied.applied is True
    applied_rf = apply(ledger_rf, schema_plan=plan_rf)
    assert applied_rf.applied is True

    for ledger in (ledger_map, ledger_rf):
        tables = table_names(ledger)
        assert "entity_protein_construct" in tables
        assert "stock_bacterial_glycerol" in tables
        for gone in (
            "entity_construct",
            "stock_bacterial",
        ):
            assert gone not in tables

        # No data loss: every row is still there, under its new kind.
        assert row_count(ledger, "entity") == 1
        assert row_count(ledger, "stock") == 1
        assert row_count(ledger, "aliquot") == 1
        assert ledger.driver.query(
            "SELECT `id`, `kind` FROM `entity`"
        ) == [{"id": "E1", "kind": "protein_construct"}]
        assert ledger.driver.query(
            "SELECT `id`, `kind` FROM `stock`"
        ) == [{"id": "S1", "kind": "bacterial_glycerol"}]
        assert ledger.driver.query(
            "SELECT `id`, `kind`, `strain_name` FROM `stock_bacterial_glycerol`"
        ) == [
            {"id": "S1", "kind": "bacterial_glycerol", "strain_name": "DH5a"}
        ]
        # The renamed sequence column keeps its value and its generated hash.
        assert ledger.driver.query(
            "SELECT `id`, `dna_sequence`, `dna_sequence_sha256` IS NOT NULL AS `hashed` "
            "FROM `entity_protein_construct`"
        ) == [{"id": "E1", "dna_sequence": "ATGC", "hashed": 1}]
        # Aliases (and with them the old handles) survive the rename.
        assert ledger.driver.query("SELECT `alias` FROM `alias`") == [
            {"alias": "OLD-CONSTRUCT"}
        ]
        assert "v_entity_protein_construct" in table_names(ledger)
        assert "alias_list" in column_names(ledger, "v_entity_protein_construct")


def test_rename_map_validation() -> None:
    """A malformed map fails loudly instead of renaming nothing."""
    with pytest.raises(UsageError):
        RenameMap.from_dict({"kinds": {"construct": "protein_construct"}})
    with pytest.raises(UsageError):
        RenameMap.from_dict({"entity": {"Construct": "protein_construct"}})
    with pytest.raises(UsageError):
        RenameMap.from_dict({"entity": {"construct": "construct"}})
    with pytest.raises(UsageError):
        RenameMap.from_dict({"fields": {"construct": {"a": "b"}}})
    with pytest.raises(UsageError):
        RenameMap.from_dict({"fields": {"stock.bacterial": {"Bad": "worse"}}})

    parsed = RenameMap.from_dict(RENAME_MAP)
    assert parsed.entity == {"construct": "protein_construct"}
    assert parsed.stock == {"bacterial": "bacterial_glycerol"}
    assert parsed.fields["stock.bacterial_glycerol"] == {"strain": "strain_name"}


def test_load_renames_reads_the_step_file(tmp_path: Path) -> None:
    path = tmp_path / "renames.yaml"
    path.write_text(
        "entity: {construct: protein_construct}\n"
        "stock:  {bacterial: bacterial_glycerol}\n"
        "fields: {stock.bacterial_glycerol: {strain: strain_name}}\n",
        encoding="utf-8",
    )
    renames = load_renames(path)
    assert isinstance(renames, RenameMap)
    assert renames.entity == {"construct": "protein_construct"}
    assert renames.fields["stock.bacterial_glycerol"] == {"strain": "strain_name"}

    with pytest.raises(UsageError):
        load_renames(tmp_path / "missing.yaml")
    broken = tmp_path / "broken.yaml"
    broken.write_text("entity: [not: a mapping\n", encoding="utf-8")
    with pytest.raises(UsageError):
        load_renames(broken)


def test_open_target_rejects_a_workspace_directory(tmp_path: Path) -> None:
    """A 0.4 workspace directory is not a ledger: the path is opened directly."""
    workspace = tmp_path / "Dolt"
    workspace.mkdir()
    (workspace / "workspace.yaml").write_text("name: Dolt\n", encoding="utf-8")
    with pytest.raises(UsageError, match="not a Tetramark ledger"):
        open_target(workspace)


def test_open_target_ignores_a_parent_workspace_yaml(
    ledger_factory,
) -> None:
    """No parent/``workspace.yaml`` guessing: the ledger path is enough (P7)."""
    ledger = ledger_factory([PRESETS / "base"])
    (ledger.path.parent / "workspace.yaml").write_text(
        "name: Dolt\n", encoding="utf-8"
    )
    reopened = open_target(ledger.path)
    try:
        assert reopened.path == ledger.path
        assert reopened.name == ledger.name
    finally:
        reopened.close()


def test_run_refuses_a_dirty_working_set(
    ledger_factory, script_env: dict[str, str]
) -> None:
    """A migration commit must be the only change in its commit."""
    ledger = ledger_factory([PRESETS / "base"])
    downgrade_to_spec1(ledger)
    head_before = head(ledger)
    ledger.driver.execute("CREATE TABLE t21_dirty (i INT)")
    try:
        result = run_python(
            MIGRATE_SCRIPT, "--ledger", str(ledger.path), env=script_env
        )
        assert result.returncode == 1, result.stdout + result.stderr
        output = result.stdout + result.stderr
        assert "working set has uncommitted changes" in output
        assert "t21_dirty" in output
        assert head(ledger) == head_before
        assert tags(ledger) == {}
    finally:
        ledger.driver.execute("DROP TABLE `t21_dirty`")


def test_counter_reads_spec_and_preset_counters(
    ledger_factory,
) -> None:
    ledger = ledger_factory([PRESETS / "base"])
    spec_step = MigrationStep(
        kind="spec", from_version=1, plan=lambda opened: ["SELECT 1"]
    )
    preset_step = MigrationStep(
        kind="preset", preset="base", from_version=1, plan=lambda opened: ["SELECT 1"]
    )
    assert counter(spec_step, ledger) == model.SPEC_VERSION
    assert counter(preset_step, ledger) == 2

    ledger.driver.execute(
        "UPDATE `ledger_meta` SET `value` = '{\"base\": 1}' "
        "WHERE `key` = 'preset_versions'"
    )
    ledger.read_meta()
    assert counter(preset_step, ledger) == 1

    # ``run`` returns the report (the API ticket 24 may call).
    ledger.driver.commit("test: preset version 1")
    sink = io.StringIO()
    result = run(preset_step, ledger_path=ledger.path, out=sink)
    assert result.applied is True
    assert result.tag_created is True
    assert result.commit_hash
    ledger.read_meta()
    assert json.loads(ledger.meta["preset_versions"]) == {"base": 2}


def test_after_commit_hook_runs_only_on_a_real_apply(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """A preset-file hook is never part of a dry run, and reports its note."""
    ledger = _make_base_v1_ledger(embedded_ledger_factory)
    head_before = head(ledger)
    script = write_step(
        tmp_path,
        kind="preset",
        preset="base",
        from_version=1,
        statements=["UPDATE `alias` SET `alias` = `alias` WHERE 1 = 0"],
        hook_source=(
            "def after(ledger, result):\n"
            "    MARKER.write_text(str(result.commit_hash))\n"
            "    return 'wrote the marker file'\n"
        ),
        step_args=", after_commit=after, after_commit_note='write the marker file'",
    )

    dry = run_python(script, "--ledger", str(ledger.path), "--dry-run", env=script_env)
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "after commit: write the marker file" in dry.stdout
    assert not (tmp_path / "marker.txt").exists()
    assert head(ledger) == head_before

    applied = run_python(script, "--ledger", str(ledger.path), env=script_env)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "post-commit: wrote the marker file" in applied.stdout
    assert (tmp_path / "marker.txt").read_text(encoding="utf-8") == head(ledger)


def test_failed_after_commit_hook_reports_that_the_commit_exists(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """The commit cannot be undone by a file error, so the report must say so."""
    ledger = _make_base_v1_ledger(embedded_ledger_factory)
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    script = write_step(
        tmp_path,
        kind="preset",
        preset="base",
        from_version=1,
        statements=["UPDATE `alias` SET `alias` = `alias` WHERE 1 = 0"],
        hook_source=(
            "def after(ledger, result):\n"
            "    raise RuntimeError('boom in the file step')\n"
        ),
        step_args=", after_commit=after",
    )

    result = run_python(script, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 1, result.stdout + result.stderr
    output = result.stdout + result.stderr
    head_after = head(ledger)
    assert head_after != head_before
    assert commit_count(ledger) == commits_before + 1
    assert (
        f"commit {head_after} was made but the post-commit preset copy "
        "update failed" in output
    )
    assert "boom in the file step" in output
    assert "post-commit" in output
    # The Dolt side of the commit is complete: the counter was bumped.
    ledger.read_meta()
    assert json.loads(ledger.meta["preset_versions"]) == {"base": 2}


def test_post_commit_verification_failure_is_reported_on_stderr(
    embedded_ledger_factory, script_env: dict[str, str], tmp_path: Path
) -> None:
    """F5: a failure after the commit must name itself, not exit 1 silently.

    ``reopened_schema`` re-reads the ledger from its own preset copy; here the
    post-commit hook deliberately corrupts that copy, so the fingerprint the
    commit recorded no longer matches what the ledger opens with.
    """
    ledger = _make_base_v1_ledger(embedded_ledger_factory)
    head_before = head(ledger)
    commits_before = commit_count(ledger)
    script = write_step(
        tmp_path,
        kind="preset",
        preset="base",
        from_version=1,
        statements=["UPDATE `alias` SET `alias` = `alias` WHERE 1 = 0"],
        hook_source=(
            "from tetramark.schema.loader import load_ledger_schema, load_schema\n"
            "\n"
            "def reopened(ledger):\n"
            "    return load_ledger_schema(ledger.path)[1]\n"
            "\n"
            "def after(ledger, result):\n"
            "    kinds = ledger.path / 'presets' / 'base' / 'kinds'\n"
            "    kinds.mkdir(parents=True, exist_ok=True)\n"
            "    (kinds / 'late.yaml').write_text(\n"
            "        'kinds:\\n  late_entity:\\n    object: entity\\n'\n"
            "    )\n"
            "    return 'corrupted the preset copy on purpose'\n"
        ),
        step_args=", after_commit=after, reopened_schema=reopened",
    )

    result = run_python(script, "--ledger", str(ledger.path), env=script_env)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "committed" in result.stdout
    assert "post-commit: corrupted the preset copy on purpose" in result.stdout
    assert (
        "error: migration base 1 -> 2: the commit was made, but the ledger now "
        "opens with fingerprint" in result.stderr
    ), result.stderr
    # The commit exists (the report must not pretend otherwise).
    assert head(ledger) != head_before
    assert commit_count(ledger) == commits_before + 1
    ledger.read_meta()
    assert json.loads(ledger.meta["preset_versions"]) == {"base": 2}


def test_molbio_step_refuses_a_rename_map_that_names_a_missing_old_table(
    embedded_ledger_factory,
) -> None:
    """A typo in ``renames.yaml`` fails loudly before the planner runs.

    The step pre-checks every old kind table its rename map names (derived from
    the map, so a typo is what is checked), instead of letting the planner skip
    a rename whose old table does not exist.
    """
    ledger = embedded_ledger_factory([PRESETS / "base"])
    spec = importlib.util.spec_from_file_location("molbio_1_to_2", MOLBIO_STEP)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # "constructs" is the typo: the live table is entity_construct.
    module.RENAMES = RenameMap.from_dict(
        {
            "entity": {
                "constructs": "protein_construct",
                "strain": "bacterial_strain",
            },
            "stock": {
                "bacterial": "bacterial_glycerol",
                "pellet": "bacterial_pellet",
            },
        }
    )
    assert "entity_constructs" in {
        table_name(object_name, old_kind)
        for object_name, mapping in module.RENAMES.kind_maps()
        for old_kind in mapping
    }
    with pytest.raises(LedgerError, match="entity_constructs"):
        module.plan(ledger)


def test_commit_meta_read_error_propagates(monkeypatch) -> None:
    """A failed dolt_log read is the error, not a bogus version mismatch."""
    from types import SimpleNamespace

    from tetramark.migrate import _read_commit_and_meta

    class BrokenDriver:
        def query_many(self, statements):
            raise LedgerError("dolt_log unreadable: simulated")

    ledger = SimpleNamespace(driver=BrokenDriver(), meta={"version": "4"})

    with pytest.raises(LedgerError, match="dolt_log unreadable"):
        _read_commit_and_meta(ledger, "deadbeef")
    assert ledger.meta == {"version": "4"}


@pytest.mark.fast
def test_every_counter_step_has_one_folder_with_a_readme() -> None:
    """One folder per counter bump, and a README in it (scripted or manual).

    The maintenance rule in ``migration/README.md``: whoever bumps
    ``SPEC_VERSION`` or a preset's ``version:`` adds exactly one folder for
    that step.  Every step folder holds a ``README.md``; it may also hold a
    ``migrate.py`` (a scripted step) or be **README-only** (a manual step) —
    the spec 5 -> 6 upgrade is manual, so a ``migrate.py`` must *not* be
    required and no dummy script may be invented for it.
    """
    # -- the spec counter --------------------------------------------------
    spec_folders = step_folders(STEP_ROOT / "spec")
    spec_steps = sorted(int(name.split("-to-")[0]) for name in spec_folders)
    assert spec_steps == list(range(1, len(spec_steps) + 1)), (
        "the spec steps must be contiguous from 1 to 2: "
        f"{sorted(spec_folders)}"
    )
    assert len(spec_steps) >= model.SPEC_VERSION - 1, (
        f"spec {model.SPEC_VERSION} needs a folder for every step up to "
        f"{model.SPEC_VERSION - 1} -> {model.SPEC_VERSION}: {sorted(spec_folders)}"
    )

    # -- every preset ------------------------------------------------------
    for preset_path in sorted(REPO_PRESETS.glob("*.yaml")):
        name = preset_path.stem
        version = preset_version(preset_path)
        folders = step_folders(STEP_ROOT / "presets" / name)
        steps = sorted(int(folder.split("-to-")[0]) for folder in folders)
        assert steps == list(range(1, len(steps) + 1)), (
            f"the {name} steps must be contiguous from 1 to 2: {sorted(folders)}"
        )
        assert len(steps) >= version - 1, (
            f"preset {name} is at version {version}: every step up to "
            f"{version - 1} -> {version} needs a folder: {sorted(folders)}"
        )

    # -- every step folder has a README, and is scripted or README-only ----
    for root in [STEP_ROOT / "spec", *sorted((STEP_ROOT / "presets").iterdir())]:
        for name, folder in step_folders(root).items():
            readme = folder / "README.md"
            assert readme.is_file(), f"{folder.relative_to(ROOT)} has no README.md"
            files = {entry.name for entry in folder.iterdir() if entry.is_file()}
            if "migrate.py" not in files:
                # A README-only (manual) step holds no script — not even a
                # dummy one.  A frozen preset copy next to the README is fine.
                stray = {
                    entry
                    for entry in files
                    if not entry.endswith((".md", ".yaml", ".yml"))
                }
                assert not stray, (
                    f"{folder.relative_to(ROOT)} is a README-only step and must "
                    f"not hold {sorted(stray)}"
                )
