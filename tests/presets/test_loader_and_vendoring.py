"""Preset loading, init vendoring/copying and the path-escape guards.

``tm init`` copies a preset and its whole include closure into the ledger,
byte for byte, so the ledger reopens without the source directory; this module
covers that contract (closure copies, directory presets, validation of preset
and include names, rollback on a failed reload) plus the ``resolve_preset``
helpers.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from tetramark.core.ledger import init_ledger, open as open_ledger
from tetramark.errors import LedgerError, UsageError
from tetramark.schema.loader import (
    PresetFile,
    expand_presets,
    load_ledger_schema,
    preset_copy_files,
    resolve_preset_spec,
)
from tetramark.schema.model import SchemaError

from conftest import FACTORY_AUTHOR, PRESETS, REPO_PRESETS

from ._catalogue import (
    CELLBIO_VERSIONS,
    EXPECTED_KINDS,
    EXPECTED_VERSIONS,
    MOLBIO_VERSIONS,
    include_closure,
)


def preset_env(dolt_env: dict[str, str], directory: Path) -> dict[str, str]:
    """The isolated env with bare preset names resolving from ``directory`` (P8)."""
    return {**dolt_env, "TETRAMARK_PRESETS_DIR": str(directory)}


def write_preset(path: Path, payload: dict[str, object]) -> Path:
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def test_init_name_copies_the_closure_byte_identical_and_reopens_without_source(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """``tm init --preset molbio`` copies the bundle + every part, byte for byte."""
    source = tmp_path / "presets-src"
    shutil.copytree(REPO_PRESETS, source)
    ledger_path = tmp_path / "data" / "copied"

    ledger = init_ledger(
        ledger_path,
        None,
        ["molbio"],
        author=FACTORY_AUTHOR,
        env=preset_env(dolt_env, source),
    )
    copies = ledger.path / "presets"
    for name in MOLBIO_VERSIONS:
        assert (copies / f"{name}.yaml").read_bytes() == (
            source / f"{name}.yaml"
        ).read_bytes(), name
    fingerprint = ledger.fingerprint
    assert ledger.schema.preset_versions == MOLBIO_VERSIONS
    assert yaml.safe_load((ledger.path / "ledger.yaml").read_text())["presets"] == [
        "molbio"
    ]
    ledger.close()

    # The ledger is self-contained: deleting the source directory changes nothing.
    shutil.rmtree(source)
    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert reopened.fingerprint == fingerprint
        assert {"plasmid", "oligo", "item"} <= set(reopened.schema.kinds)
        assert reopened.schema.preset_versions == MOLBIO_VERSIONS
    finally:
        reopened.close()


def test_molbio_and_cellbio_share_parts_once(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """Ticket 28 verify bullet: ``presets: [molbio, cellbio]`` loads.

    Two bundles listing the same part must load it once: no duplicate kind and
    no duplicate status-set error, one flat copy per part in the ledger, and
    the union of both bundles' kinds (cellbio adds immuno and viral_vectors;
    molbio adds bacteria).
    """
    source = tmp_path / "presets-src"
    shutil.copytree(REPO_PRESETS, source)
    ledger_path = tmp_path / "data" / "shared"

    ledger = init_ledger(
        ledger_path,
        None,
        ["molbio", "cellbio"],
        author=FACTORY_AUTHOR,
        env=preset_env(dolt_env, source),
    )
    try:
        # The shared parts appear once: the kind set is the union, not a
        # duplicate-kind error.
        assert set(ledger.schema.kinds) == (
            EXPECTED_KINDS["molbio"] | EXPECTED_KINDS["cellbio"]
        )
        assert ledger.schema.preset_versions == {
            **MOLBIO_VERSIONS,
            **CELLBIO_VERSIONS,
        }
        copies = ledger.path / "presets"
        assert sorted(item.name for item in copies.iterdir()) == [
            "bacteria.yaml",
            "base.yaml",
            "cell_culture.yaml",
            "cellbio.yaml",
            "immuno.yaml",
            "molbio.yaml",
            "nucleic_acids.yaml",
            "proteins.yaml",
            "viral_vectors.yaml",
        ]
        assert ledger.check().passed
        fingerprint = ledger.fingerprint
    finally:
        ledger.close()

    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert reopened.fingerprint == fingerprint
        assert set(reopened.schema.kinds) == (
            EXPECTED_KINDS["molbio"] | EXPECTED_KINDS["cellbio"]
        )
    finally:
        reopened.close()


def test_init_path_needs_no_presets_dir_and_copies_its_includes(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """A custom preset path works without a preset directory; includes are copied."""
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    shutil.copyfile(REPO_PRESETS / "base.yaml", custom_dir / "base.yaml")
    (custom_dir / "custom.yaml").write_text(
        """preset: custom
version: 1
description: A custom test preset.
include: [base]
kinds:
  widget:
    object: entity
    fields:
      size: {type: int}
""",
        encoding="utf-8",
    )
    ledger_path = tmp_path / "data" / "customled"

    ledger = init_ledger(
        ledger_path,
        None,
        [custom_dir / "custom.yaml"],
        author=FACTORY_AUTHOR,
        env=dolt_env,
    )
    try:
        copies = ledger.path / "presets"
        assert (copies / "custom.yaml").read_bytes() == (
            custom_dir / "custom.yaml"
        ).read_bytes()
        assert (copies / "base.yaml").read_bytes() == (
            custom_dir / "base.yaml"
        ).read_bytes()
        assert yaml.safe_load((ledger.path / "ledger.yaml").read_text())["presets"] == [
            "custom"
        ]
        assert "widget" in ledger.schema.kinds and "item" in ledger.schema.kinds
        fingerprint = ledger.fingerprint
    finally:
        ledger.close()

    shutil.rmtree(custom_dir)
    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert reopened.fingerprint == fingerprint
        assert reopened.schema.preset_versions == {
            "base": EXPECTED_VERSIONS["base"],
            "custom": 1,
        }
    finally:
        reopened.close()


def test_init_copies_a_directory_preset_with_its_kinds_and_rules(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    ledger_path = tmp_path / "data" / "dirled"
    ledger = init_ledger(
        ledger_path,
        None,
        [PRESETS / "extras"],
        author=FACTORY_AUTHOR,
        env=dolt_env,
    )
    try:
        copies = ledger.path / "presets"
        assert (copies / "extras" / "preset.yaml").read_bytes() == (
            PRESETS / "extras" / "preset.yaml"
        ).read_bytes()
        assert (copies / "extras" / "kinds" / "more.yaml").is_file()
        assert (copies / "extras" / "rules" / "more.yaml").is_file()
        # The included directory preset is copied too.
        assert (copies / "base" / "preset.yaml").is_file()
        assert {"local_entity", "extra_box", "item"} <= set(ledger.schema.kinds)
        fingerprint = ledger.fingerprint
        # ``extras`` includes the tests/data base fixture, still version 2
        # (not the repository ``base``, whose version is in the catalogue).
        assert ledger.schema.preset_versions == {"base": 2, "extras": 1}
    finally:
        ledger.close()

    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert reopened.fingerprint == fingerprint
        assert {"local_entity", "extra_box"} <= set(reopened.schema.kinds)
    finally:
        reopened.close()


def test_open_names_the_expected_file_when_the_ledger_copy_is_missing(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    ledger_path = tmp_path / "data" / "deleted"
    ledger = init_ledger(
        ledger_path, None, ["molbio"], author=FACTORY_AUTHOR, env=dolt_env
    )
    ledger.close()

    (ledger.path / "presets" / "molbio.yaml").unlink()
    with pytest.raises(SchemaError) as caught:
        open_ledger(ledger_path, env=dolt_env)
    message = str(caught.value)
    assert "presets/molbio.yaml" in message
    assert "migration/" in message
    assert "manual copy" in message
    # The env dir / bundled presets are not a fallback.
    assert "never from a search path" in message


def test_changing_the_source_preset_after_init_does_not_change_the_ledger(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    source = tmp_path / "presets-src"
    shutil.copytree(REPO_PRESETS, source)
    ledger_path = tmp_path / "data" / "frozen"
    ledger = init_ledger(
        ledger_path,
        None,
        ["molbio"],
        author=FACTORY_AUTHOR,
        env=preset_env(dolt_env, source),
    )
    fingerprint = ledger.fingerprint
    ledger.close()

    # Changing the source part after init must not change the ledger's copy.
    part = source / "nucleic_acids.yaml"
    document = yaml.safe_load(part.read_text(encoding="utf-8"))
    document["kinds"]["late_entity"] = {"object": "entity"}
    part.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    reopened = open_ledger(ledger_path, env=dolt_env)
    try:
        assert "late_entity" not in reopened.schema.kinds
        assert reopened.fingerprint == fingerprint
        assert reopened.check_fingerprint(warn=False)
    finally:
        reopened.close()


def test_init_bare_name_without_any_preset_directory_is_a_usage_error(
    tmp_path: Path, dolt_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """P8: no env dir and no bundled presets is one clear usage error."""
    monkeypatch.setattr(
        "tetramark.core.ledger.default_presets_dir",
        lambda *, env=None: None,
    )
    target = tmp_path / "data" / "nokey"
    with pytest.raises(UsageError, match="TETRAMARK_PRESETS_DIR"):
        init_ledger(target, None, ["molbio"], author=FACTORY_AUTHOR, env=dolt_env)
    assert not target.exists()


def test_init_path_must_exist(tmp_path: Path, dolt_env: dict[str, str]) -> None:
    target = tmp_path / "data" / "nofile"
    with pytest.raises((SchemaError, LedgerError), match="not found"):
        init_ledger(
            target,
            None,
            [tmp_path / "missing.yaml"],
            author=FACTORY_AUTHOR,
            env=dolt_env,
        )
    assert not target.exists()


def test_preset_helpers_resolve_names_and_paths(tmp_path: Path) -> None:
    spec = resolve_preset_spec("molbio", presets_dir=REPO_PRESETS)
    assert spec == PresetFile(
        name="molbio", path=(REPO_PRESETS / "molbio.yaml").resolve(), is_file=True
    )
    closure = expand_presets([spec.path])
    # Include-first order: base, then proteins (nucleic_acids pulls it in), ...
    assert [preset.name for preset in closure] == include_closure("molbio")
    assert [copy.destination for preset in closure for copy in preset_copy_files(preset)] == [
        Path(f"{name}.yaml") for name in include_closure("molbio")
    ]

    custom = tmp_path / "custom.yaml"
    custom.write_text("preset: custom\nversion: 1\n", encoding="utf-8")
    path_spec = resolve_preset_spec(str(custom), presets_dir=None)
    assert path_spec.name == "custom" and path_spec.path == custom.resolve()


# ---------------------------------------------------------------------------
# Ticket-20 review fixes: preset names, self-contained includes, copy reload
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "evil_name",
    ["../../lab1/presets/molbio", "/tmp/abs/presets/molbio", "..", "a/b", "1nope"],
)
def test_init_rejects_an_invalid_preset_name_and_writes_nothing_outside(
    tmp_path: Path, dolt_env: dict[str, str], evil_name: str
) -> None:
    """F1: a path-like ``preset:`` must not escape ``<ledger>/presets/``."""
    data = tmp_path / "data"
    victim = data / "lab1" / "presets"
    victim.mkdir(parents=True)
    (victim / "molbio.yaml").write_bytes(b"victim preset\n")
    evil = write_preset(
        tmp_path / "evil.yaml",
        {"preset": evil_name, "version": 1, "kinds": {"evil": {"object": "entity"}}},
    )

    with pytest.raises(UsageError, match="invalid preset name"):
        init_ledger(
            data / "labC", None, [evil], author=FACTORY_AUTHOR, env=dolt_env
        )

    assert not (data / "labC").exists()
    # Nothing outside the failed ledger was written or overwritten.
    assert (victim / "molbio.yaml").read_bytes() == b"victim preset\n"
    assert sorted(item.name for item in victim.iterdir()) == ["molbio.yaml"]


@pytest.mark.parametrize("bad_name", ["../evil", "..", "/tmp/abs/evil", "a/b"])
def test_preset_copy_destinations_cannot_escape_the_presets_dir(
    tmp_path: Path, bad_name: str
) -> None:
    """F1 defence in depth: the copy destination itself is checked too."""
    source = write_preset(tmp_path / "p.yaml", {"preset": "p", "version": 1})
    preset = PresetFile(name=bad_name, path=source, is_file=True)
    with pytest.raises(
        UsageError, match="outside <ledger>/presets/|invalid preset name"
    ):
        preset_copy_files(preset)


def test_init_rejects_an_include_given_by_path(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """F2: a path include cannot be reproduced by the flattened copy."""
    shared = tmp_path / "shared"
    shared.mkdir()
    shutil.copyfile(REPO_PRESETS / "base.yaml", shared / "base.yaml")
    preset = write_preset(
        tmp_path / "custom.yaml",
        {
            "preset": "custom",
            "version": 1,
            "include": ["./shared/base.yaml"],
            "kinds": {"widget": {"object": "entity"}},
        },
    )
    target = tmp_path / "data" / "pathinclude"

    with pytest.raises(SchemaError, match="is a path") as caught:
        init_ledger(
            target, None, [preset], author=FACTORY_AUTHOR, env=dolt_env
        )

    message = str(caught.value)
    assert "bare preset names" in message
    assert "own 'preset:' field" in message
    assert caught.value.path == "include"
    assert not target.exists()


def test_init_rejects_an_include_name_not_matching_the_preset_name(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """F2: including ``mybase`` while the target calls itself ``base`` would not reopen."""
    (tmp_path / "mybase.yaml").write_text(
        (REPO_PRESETS / "base.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    preset = write_preset(
        tmp_path / "custom.yaml",
        {
            "preset": "custom",
            "version": 1,
            "include": ["mybase"],
            "kinds": {"widget": {"object": "entity"}},
        },
    )
    target = tmp_path / "data" / "nameinclude"

    with pytest.raises(SchemaError, match="own name is 'base'") as caught:
        init_ledger(
            target, None, [preset], author=FACTORY_AUTHOR, env=dolt_env
        )

    assert "bare preset names" in str(caught.value)
    assert not target.exists()


def test_init_verifies_the_copy_reloads_and_rolls_back_when_it_cannot(
    tmp_path: Path, dolt_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2: init reloads the ledger from its own copy before doing any DB work."""
    target = tmp_path / "data" / "unverifiable"

    def boom(path: object) -> None:
        raise SchemaError("injected copy verification failure")

    monkeypatch.setattr("tetramark.core.ledger.load_ledger_schema", boom)
    with pytest.raises(LedgerError, match="do not reopen from the ledger itself") as caught:
        init_ledger(
            target, None, ["molbio"], author=FACTORY_AUTHOR, env=dolt_env
        )

    assert "injected copy verification failure" in str(caught.value)
    assert "self-contained" in str(caught.value)
    # The failed init left nothing behind (no half-initialised ledger).
    assert not target.exists()


def test_a_missing_include_copy_keeps_the_documented_hint(
    tmp_path: Path, dolt_env: dict[str, str]
) -> None:
    """F7: deleting ``presets/base.yaml`` still points at migration/ + manual copy."""
    ledger_path = tmp_path / "data" / "falling_apart"
    ledger = init_ledger(
        ledger_path, None, ["molbio"], author=FACTORY_AUTHOR, env=dolt_env
    )
    fingerprint = ledger.fingerprint
    ledger.close()

    # The supported copy reloads exactly (this is what init now verifies).
    _config, reloaded = load_ledger_schema(ledger.path)
    assert reloaded.fingerprint() == fingerprint

    (ledger.path / "presets" / "base.yaml").unlink()
    with pytest.raises(SchemaError) as caught:
        open_ledger(ledger_path, env=dolt_env)
    message = str(caught.value)
    assert "presets/base.yaml" in message
    assert "migration/" in message
    assert "manual copy" in message
    assert caught.value.path == "include"


pytestmark = pytest.mark.embedded
