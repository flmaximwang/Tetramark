"""Fixtures shared by every module in ``tests/migrations``: the migrate.py
subprocess environment and the checked-in historical ledgers.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest

from tetramark.core.ledger import Ledger

from conftest import SharedBuilds

from ._helpers import (
    copy_molbio_v1,
    open_copied_molbio_v1,
    _build_rebuilt_molbio_v1,
    open_spec4_fixture,
    _build_rebuilt_spec4_boxes,
)


@pytest.fixture
def script_env(dolt_env: dict[str, str]) -> dict[str, str]:
    """The environment a ``migration/…/migrate.py`` subprocess runs with."""
    return {**os.environ, **dolt_env}


@pytest.fixture
def molbio_v1_ledger(
    tmp_path: Path, dolt_env: dict[str, str]
) -> Iterator[Ledger]:
    """A fresh copy of the checked-in molbio-1 fixture (embedded driver)."""
    ledger_path = tmp_path / "molbio-v1"
    copy_molbio_v1(ledger_path)
    ledger = open_copied_molbio_v1(ledger_path, env=dolt_env)
    try:
        yield ledger
    finally:
        ledger.close()


@pytest.fixture(scope="module")
def rebuilt_molbio_v1(
    shared_builds: SharedBuilds, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """Rebuild the molbio-1 fixture once per session; skip when impossible.

    The pinned legacy build executes inside the session clock the first time
    any worker needs it, then is published closed and copied for this worker.
    """
    destination = tmp_path_factory.mktemp("molbio-v1-rebuilt") / "copy"
    rebuilt, _metadata = shared_builds.build(
        "rebuilt-molbio-v1", _build_rebuilt_molbio_v1, destination
    )
    return rebuilt / "molbio-v1"


@pytest.fixture
def spec4_ledger(tmp_path: Path, dolt_env: dict[str, str]) -> Iterator[Ledger]:
    """A fresh copy of the checked-in spec-4 fixture (embedded driver)."""
    ledger = open_spec4_fixture(tmp_path, dolt_env)
    try:
        yield ledger
    finally:
        ledger.close()


@pytest.fixture(scope="module")
def rebuilt_spec4_boxes(
    shared_builds: SharedBuilds, tmp_path_factory: pytest.TempPathFactory
) -> Path:
    """Rebuild the spec-4 fixture once per session; skip when impossible.

    The pinned legacy build executes inside the session clock the first time
    any worker needs it, then is published closed and copied for this worker.
    """
    destination = tmp_path_factory.mktemp("spec4-boxes-rebuilt") / "copy"
    rebuilt, _metadata = shared_builds.build(
        "rebuilt-spec4-boxes", _build_rebuilt_spec4_boxes, destination
    )
    return rebuilt / "spec4-boxes"
